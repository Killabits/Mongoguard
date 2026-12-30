#!/usr/bin/env python3
"""Append-only YouTube importer for MongoGuard's Neon PostgreSQL archive."""
from __future__ import annotations

import glob
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from datetime import datetime, timezone

import emoji
import psycopg
from psycopg.rows import dict_row

START_DATE = "20240101"
BATCH = max(1, int(os.getenv("MONGOGUARD_RESCAN_BATCH", "20")))
CHANNELS = {
    "ANJO1": "https://www.youtube.com/@ANJO1",
    "MotVikten": "https://www.youtube.com/@MotVikten",
    "CarlFredrikAlexanderRask": "https://www.youtube.com/@CarlFredrikAlexanderRask",
}
SHORTCODE = re.compile(r":[a-z0-9_+-]{2,}:", re.I)


def clean_message(value):
    value = SHORTCODE.sub("", str(value or ""))
    value = emoji.replace_emoji(value, replace="")
    return "\n".join(line.strip() for line in value.splitlines() if line.strip()).strip()


def run(args, timeout=60):
    try:
        return subprocess.run(args, capture_output=True, text=True, check=False, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        stderr = exc.stderr or ""
        if isinstance(stderr, bytes):
            stderr = stderr.decode("utf-8", errors="replace")
        return subprocess.CompletedProcess(args, 124, "", f"Timed out after {timeout}s. {stderr}")


def discover(channel_url, cookies_path=None):
    ids = []
    for tab in ("videos", "streams", "shorts"):
        args = ["yt-dlp", "--flat-playlist", "--no-warnings", "--print", "%(id)s"]
        if cookies_path:
            args += ["--cookies", cookies_path]
        args.append(f"{channel_url}/{tab}")
        p = run(args, timeout=30)
        if p.returncode != 0:
            # Fail closed: yt-dlp can return 1 for blocked/failed playlist
            # extraction. Treating that as an empty list would silently skip
            # newly published videos while marking the run successful.
            raise RuntimeError(f"Playlist discovery failed for {tab}: {p.stderr[-400:]}")
        ids.extend(x.strip() for x in p.stdout.splitlines()
                   if re.fullmatch(r"[A-Za-z0-9_-]{11}", x.strip()))
    return list(dict.fromkeys(ids))


def text_runs(runs):
    return "".join(str(x.get("text", "")) for x in runs or [] if isinstance(x, dict))


def parse_chat(path):
    out = []
    def add_renderer(renderer, source_id=None, offset=None):
        message = clean_message(text_runs((renderer.get("message") or {}).get("runs")))
        if not message:
            return
        out.append({
            "source_id": renderer.get("id") or source_id,
            "author": (renderer.get("authorName") or {}).get("simpleText", ""),
            "author_channel_id": renderer.get("authorExternalChannelId"),
            "message": message,
            "offset_ms": int(offset) if str(offset or "").isdigit() else None,
            "like_count": 0,
        })

    with open(path, encoding="utf-8") as f:
        raw = f.read()
    # yt-dlp's json3 subtitle export is a single object with an events array.
    try:
        document = json.loads(raw)
    except json.JSONDecodeError:
        document = None
    if isinstance(document, dict) and isinstance(document.get("events"), list):
        for index, event in enumerate(document["events"]):
            message = clean_message("".join(
                str(seg.get("utf8", "")) for seg in event.get("segs", [])
                if isinstance(seg, dict)
            ))
            if message:
                offset = event.get("tStartMs")
                identity = f"json3:{index}:{offset}:{hashlib.sha256(message.encode()).hexdigest()}"
                out.append({
                    "source_id": identity, "author": "", "author_channel_id": None,
                    "message": message,
                    "offset_ms": int(offset) if str(offset or "").isdigit() else None,
                    "like_count": 0,
                })
        return out

    # YouTube live-chat replay JSON is newline-delimited replayChatItemAction data.
    for line in raw.splitlines():
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        replay = obj.get("replayChatItemAction") or {}
        actions = replay.get("actions", []) if replay else obj.get("actions", [])
        offset = replay.get("videoOffsetTimeMsec")
        for action in actions or []:
            add = action.get("addChatItemAction") or action.get("addLiveChatTickerItemAction") or {}
            item = add.get("item") or {}
            renderer = next((item.get(k) for k in (
                "liveChatTextMessageRenderer", "liveChatPaidMessageRenderer")
                if isinstance(item.get(k), dict)), None)
            if renderer:
                add_renderer(renderer, action.get("id"), offset)
    return out


def fetch(video_id, tmp, cookies_path=None):
    # Isolate each download: otherwise old chat files from a previous video
    # can be imported again under the current video ID.
    video_dir = os.path.join(tmp, video_id)
    os.makedirs(video_dir, exist_ok=True)
    info_path = os.path.join(video_dir, f"{video_id}.info.json")
    args = ["yt-dlp", "--skip-download", "--no-warnings", "--ignore-no-formats-error", "--write-info-json",
             "--write-comments", "--write-subs", "--sub-langs", "live_chat",
             "--sub-format", "json3/json", "-o", os.path.join(video_dir, "%(id)s.%(ext)s"),
             f"https://www.youtube.com/watch?v={video_id}"]
    if cookies_path:
        args[-1:-1] = ["--cookies", cookies_path]
    p = run(args, timeout=60)
    # YouTube periodically rejects the default logged-in player client with
    # HTTP 403. Retry once with the documented web_embedded client before
    # treating the video as unavailable. A failed fetch never counts as a
    # successful visibility scan.
    if not os.path.exists(info_path) and "HTTP Error 403" in (p.stderr or ""):
        retry_args = list(args)
        retry_args[-1:-1] = [
            "--extractor-args",
            "youtube:player_client=default,web_embedded",
        ]
        p = run(retry_args, timeout=60)
    if not os.path.exists(info_path):
        return None, p.stderr[-500:], []
    try:
        info = json.load(open(info_path, encoding="utf-8"))
        chat = []
        for name in glob.glob(os.path.join(video_dir, f"{video_id}*")):
            if name.endswith((".json", ".json3")) and not name.endswith(".info.json"):
                chat.extend(parse_chat(name))
        return info, p.stderr[-500:], chat
    except Exception as e:
        return None, str(e), []


def init_db(conn):
    # The legacy SQLite import created explicit IDs; Neon has no identity/default.
    # Add a sequence above the current maximum without rewriting existing rows.
    conn.execute("CREATE SEQUENCE IF NOT EXISTS comments_id_seq")
    conn.execute("SELECT setval('comments_id_seq', GREATEST(COALESCE((SELECT MAX(id) FROM comments), 0) + 1, 1), false)")
    conn.execute("ALTER TABLE comments ALTER COLUMN id SET DEFAULT nextval('comments_id_seq')")
    conn.execute("ALTER TABLE comments ADD COLUMN IF NOT EXISTS comment_created_at TIMESTAMPTZ")
    conn.execute("""
      CREATE TABLE IF NOT EXISTS mongoguard_import_state (
        key text PRIMARY KEY, value text NOT NULL, updated_at timestamptz NOT NULL DEFAULT now()
      )""")
    conn.execute("""
      CREATE TABLE IF NOT EXISTS mongoguard_import_runs (
        id bigserial PRIMARY KEY, started_at timestamptz NOT NULL DEFAULT now(),
        finished_at timestamptz, status text NOT NULL, scanned integer NOT NULL DEFAULT 0,
        added_comments integer NOT NULL DEFAULT 0, added_live_chat integer NOT NULL DEFAULT 0,
        errors integer NOT NULL DEFAULT 0, details jsonb NOT NULL DEFAULT '{}'::jsonb
      )""")

    conn.execute("""
      CREATE TABLE IF NOT EXISTS comment_visibility (
        comment_id BIGINT PRIMARY KEY REFERENCES comments(id) ON DELETE CASCADE,
        missing_scan_count INTEGER NOT NULL DEFAULT 0,
        first_missing_at TIMESTAMPTZ,
        last_missing_at TIMESTAMPTZ,
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
      )""")
    conn.commit()


def record_comment_visibility(conn, video_id, raw_comments, expected_count):
    """Only count absences when the raw yt-dlp export matches YouTube's advertised count."""
    if expected_count is None:
        return False
    try:
        expected = int(expected_count)
    except (TypeError, ValueError):
        return False
    if expected < 0 or len(raw_comments) != expected:
        return False
    present = sorted({str(item.get("id") or item.get("comment_id") or item.get("source_id") or "").strip() for item in raw_comments if isinstance(item, dict)} - {""})
    conn.execute("""UPDATE comment_visibility cv SET missing_scan_count=0, first_missing_at=NULL, last_missing_at=NULL, updated_at=now() FROM comments c WHERE cv.comment_id=c.id AND c.video_id=%s AND c.comment_type='comment' AND c.source_comment_id=ANY(%s)""", (video_id,present))
    conn.execute("""INSERT INTO comment_visibility(comment_id,missing_scan_count,first_missing_at,last_missing_at) SELECT c.id,1,now(),now() FROM comments c WHERE c.video_id=%s AND c.comment_type='comment' AND c.source_comment_id IS NOT NULL AND NOT (c.source_comment_id=ANY(%s)) ON CONFLICT(comment_id) DO UPDATE SET missing_scan_count=comment_visibility.missing_scan_count+1, first_missing_at=COALESCE(comment_visibility.first_missing_at,now()), last_missing_at=now(), updated_at=now()""", (video_id,present))
    return True


def choose_batch(conn, channel, known_ids, limit=None):
    if not known_ids:
        return []
    row = conn.execute("SELECT value FROM mongoguard_import_state WHERE key=%s",
                       (f"cursor:{channel}",)).fetchone()
    last = row["value"] if row else None
    start = (known_ids.index(last) + 1) % len(known_ids) if last in known_ids else 0
    batch = [known_ids[(start+i) % len(known_ids)] for i in range(min(BATCH if limit is None else limit, len(known_ids)))]
    # Do not advance the cursor here. A failed fetch must remain eligible
    # for retry on the next scheduled run.
    return batch


def save_cursor(conn, channel, video_id):
    conn.execute("""INSERT INTO mongoguard_import_state(key,value,updated_at) VALUES(%s,%s,now())
      ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=now()""",
      (f"cursor:{channel}", video_id))


def insert_rows(conn, video_id, kind, records):
    added = 0
    fallback_occurrences = {}
    for item in records:
        source_id = str(item.get("source_id") or "").strip()
        if not source_id:
            # Include occurrence number so identical legitimate messages in one
            # video are preserved, while the same ordered export is idempotent.
            identity = "\x1f".join((item.get("author") or "", item["message"],
                                    str(item.get("offset_ms"))))
            fp = hashlib.sha256(identity.encode()).hexdigest()
            occurrence = fallback_occurrences.get(fp, 0)
            fallback_occurrences[fp] = occurrence + 1
            source_id = f"fallback:{fp}:{occurrence}"
        cur = conn.execute("""INSERT INTO comments
          (video_id,author,author_channel_id,message,offset_ms,like_count,comment_type,source_comment_id,comment_created_at)
          VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s)
          ON CONFLICT (video_id,comment_type,source_comment_id)
          WHERE source_comment_id IS NOT NULL DO NOTHING""",
          (video_id,item.get("author") or "",item.get("author_channel_id"),
           item["message"],item.get("offset_ms"),item.get("like_count",0),kind,source_id,item.get("comment_created_at")))
        added += cur.rowcount
    return added


def main():
    stats = {"scanned": 0, "added_comments": 0, "added_live_chat": 0, "errors": 0}
    with psycopg.connect(os.environ["DATABASE_URL"], row_factory=dict_row, connect_timeout=15) as conn:
        # A PostgreSQL advisory lock prevents overlapping scheduled/manual runs.
        lock = conn.execute("SELECT pg_try_advisory_lock(7261842026) AS locked").fetchone()["locked"]
        if not lock:
            print("Another MongoGuard import is already running; exiting cleanly.")
            return
        init_db(conn)
        run_id = conn.execute("INSERT INTO mongoguard_import_runs(status) VALUES('running') RETURNING id").fetchone()["id"]
        conn.commit()
        try:
            with tempfile.TemporaryDirectory(prefix="mongoguard-") as tmp:
                cookie_data = os.environ.get("YOUTUBE_COOKIES", "")
                cookies_path = None
                if cookie_data.strip():
                    cookies_path = os.path.join(tmp, "youtube-cookies.txt")
                    with open(cookies_path, "w", encoding="utf-8") as cookie_file:
                        cookie_file.write(cookie_data)
                    os.chmod(cookies_path, 0o600)
                for channel, url in CHANNELS.items():
                    discovered = discover(url, cookies_path)
                    existing = conn.execute("SELECT video_id FROM videos WHERE channel=%s AND upload_date >= %s",
                                             (channel, START_DATE)).fetchall()
                    known = {r["video_id"] for r in existing}
                    skipped_rows = conn.execute("SELECT key FROM mongoguard_import_state WHERE key LIKE %s", (f"skip:{channel}:%",)).fetchall()
                    skipped_ids = {r["key"].rsplit(":", 1)[-1] for r in skipped_rows}
                    new_ids = [v for v in discovered if v not in known and v not in skipped_ids]
                    old_ids = [r["video_id"] for r in conn.execute(
                        "SELECT video_id FROM videos WHERE channel=%s AND upload_date >= %s ORDER BY upload_date DESC",
                        (channel, START_DATE)).fetchall()]
                    # Prioritize the two newest already-archived videos on every run.
                    # Separately rotate through older videos so the full archive keeps getting refreshed.
                    new_batch = new_ids[:BATCH]
                    latest_ids = old_ids[:2]
                    older_ids = [video_id for video_id in old_ids if video_id not in set(latest_ids)]
                    older_batch = choose_batch(conn, channel, older_ids, BATCH)
                    conn.commit()
                    todo = list(dict.fromkeys(new_batch + latest_ids + older_batch))
                    print(f"{channel}: {len(new_ids)} new found; {len(new_batch)} new, {len(latest_ids)} newest existing and {len(older_batch)} rotating older videos queued")
                    for video_id in todo:
                        info, error, chat = fetch(video_id, tmp, cookies_path)
                        if not info:
                            stats["errors"] += 1
                            print(f"SKIP {video_id}: {error}")
                            if "members-only content" in error.lower():
                                conn.execute("INSERT INTO mongoguard_import_state(key,value,updated_at) VALUES(%s,%s,now()) ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=now()", (f"skip:{channel}:{video_id}", "members-only"))
                                conn.commit()
                            continue
                        date = str(info.get("upload_date") or "")
                        if len(date) != 8 or date < START_DATE:
                            save_cursor(conn, channel, video_id)
                            conn.commit()
                            continue
                        raw_comments = [item for item in (info.get("comments") or []) if isinstance(item, dict)]
                        comments = []
                        for item in raw_comments:
                            if not isinstance(item, dict):
                                continue
                            message = clean_message(item.get("text"))
                            if message:
                                comments.append({
                                    "source_id": item.get("id") or item.get("comment_id"),
                                    "author": item.get("author"),
                                    "author_channel_id": item.get("author_id"),
                                    "message": message, "offset_ms": None,
                                    "like_count": item.get("like_count") or 0,
                                    "comment_created_at": datetime.fromtimestamp(float(item["timestamp"]), timezone.utc) if item.get("timestamp") not in (None, "") else None,
                                })
                        video_url = info.get("webpage_url") or f"https://www.youtube.com/watch?v={video_id}"
                        conn.execute("""INSERT INTO videos
                          (video_id,title,upload_date,had_comments,had_live_chat,url,channel)
                          VALUES(%s,%s,%s,%s,%s,%s,%s)
                          ON CONFLICT(video_id) DO NOTHING""",
                          (video_id,info.get("title") or video_id,date,bool(comments),bool(chat),video_url,channel))
                        c = insert_rows(conn,video_id,"comment",comments)
                        l = insert_rows(conn,video_id,"live_chat",chat)
                        visibility_checked = record_comment_visibility(conn, video_id, raw_comments, info.get("comment_count"))
                        if c:
                            conn.execute("UPDATE videos SET had_comments=true WHERE video_id=%s",(video_id,))
                        if l:
                            conn.execute("UPDATE videos SET had_live_chat=true WHERE video_id=%s",(video_id,))
                        conn.commit()
                        # Advance only after the video was fetched and its rows
                        # were committed. Failed downloads are retried next run.
                        save_cursor(conn, channel, video_id)
                        conn.commit()
                        stats["scanned"] += 1
                        stats["added_comments"] += c
                        stats["added_live_chat"] += l
                        print(f"{video_id}: +{c} comments, +{l} live chat; comment visibility checked={visibility_checked}")
            status = "success" if stats["errors"] == 0 else ("partial" if stats["scanned"] else "failed")
            conn.execute("""UPDATE mongoguard_import_runs SET finished_at=now(),status=%s,
              scanned=%s,added_comments=%s,added_live_chat=%s,errors=%s,details=%s
              WHERE id=%s""",
              (status,stats["scanned"],stats["added_comments"],stats["added_live_chat"],
               stats["errors"],json.dumps(stats),run_id))
            conn.commit()
            summary = {"run_id":run_id,"status":status,**stats}
            print(json.dumps(summary))
            # Do not let GitHub Actions report a green run when some videos
            # failed. The run record above remains available for diagnostics.
            if stats["errors"]:
                raise SystemExit(1)
        except Exception as exc:
            conn.execute("""UPDATE mongoguard_import_runs SET finished_at=now(),status='failed',
              errors=errors+1,details=%s WHERE id=%s""",
              (json.dumps({"error":str(exc),**stats}),run_id))
            conn.commit()
            raise
        finally:
            conn.execute("SELECT pg_advisory_unlock(7261842026)")
            conn.commit()


if __name__ == "__main__":
    main()
