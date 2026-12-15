#!/usr/bin/env python3
"""Append-only MongoGuard YouTube importer.

Safe defaults: dry-run unless MONGOGUARD_APPLY=1. Never deletes archived rows.
"""
from __future__ import annotations

import argparse
import glob
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

try:
    import emoji
except ImportError:
    print("Install requirements.txt (emoji dependency).", file=sys.stderr)
    raise

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = Path(os.environ.get("MONGOGUARD_DB", ROOT / "banjo.db"))
TMP = ROOT / "auto_update_tmp"
BACKUPS = ROOT / "backups"
START_DATE = "20240101"
RESCAN_BATCH = max(1, int(os.environ.get("MONGOGUARD_RESCAN_BATCH", "40")))
APPLY = os.environ.get("MONGOGUARD_APPLY") == "1"
CHANNELS = {
    "MotVikten": "https://www.youtube.com/@MotVikten",
    "ANJO1": "https://www.youtube.com/@ANJO1",
    "CarlFredrikAlexanderRask": "https://www.youtube.com/@CarlFredrikAlexanderRask",
}
SHORTCODE = re.compile(r":[a-z0-9_+-]{2,}:", re.I)
SPACE = re.compile(r"[ \t]+")


def clean_message(value):
    if value is None:
        return ""
    # Remove actual emoji and textual emoji shortcodes, not punctuation or ordinary text.
    value = SHORTCODE.sub("", str(value))
    value = emoji.replace_emoji(value, replace="")
    return "\n".join(SPACE.sub(" ", line).strip() for line in value.splitlines()
                      if SPACE.sub(" ", line).strip()).strip()


def run(args):
    return subprocess.run(args, capture_output=True, text=True, check=False)


def discover_video_ids(channel_url):
    ids, seen = [], set()
    for tab in ("videos", "streams"):
        p = run(["yt-dlp", "--flat-playlist", "--no-warnings", "--print", "%(id)s",
                 f"{channel_url}/{tab}"])
        if p.returncode not in (0, 1):
            raise RuntimeError(f"Playlist discovery failed for {channel_url}/{tab}: {p.stderr[-500:]}")
        for value in p.stdout.splitlines():
            value = value.strip()
            if re.fullmatch(r"[A-Za-z0-9_-]{11}", value) and value not in seen:
                ids.append(value)
                seen.add(value)
    return ids


def fetch_video(video_id):
    info_path = TMP / f"{video_id}.info.json"
    info_path.unlink(missing_ok=True)
    p = run(["yt-dlp", "--skip-download", "--no-warnings", "--write-info-json",
             "--write-comments", "--write-subs", "--sub-langs", "live_chat",
             "--sub-format", "json3/json", "--no-write-playlist-metafiles",
             "-o", str(TMP / "%(id)s.%(ext)s"),
             f"https://www.youtube.com/watch?v={video_id}"])
    if not info_path.exists():
        return None, p.stderr[-500:]
    try:
        return json.loads(info_path.read_text(encoding="utf-8")), p.stderr[-500:]
    except (OSError, json.JSONDecodeError) as e:
        return None, str(e)


def text_from_runs(runs):
    if not isinstance(runs, list):
        return ""
    return "".join(str(x.get("text", "")) for x in runs if isinstance(x, dict))


def parse_chat(path):
    result = []
    # yt-dlp's json3 live_chat subtitle is newline-delimited JSON.
    with path.open(encoding="utf-8") as f:
        for line in f:
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            replay = obj.get("replayChatItemAction", {})
            actions = replay.get("actions", []) if isinstance(replay, dict) else obj.get("actions", [])
            offset = replay.get("videoOffsetTimeMsec") if isinstance(replay, dict) else None
            for action in actions or []:
                add = action.get("addChatItemAction") or action.get("addLiveChatTickerItemAction") or {}
                item = add.get("item", {})
                renderer = next((item[k] for k in (
                    "liveChatTextMessageRenderer", "liveChatPaidMessageRenderer",
                    "liveChatMembershipItemRenderer") if isinstance(item.get(k), dict)), None)
                if not renderer:
                    continue
                message_obj = renderer.get("message") or {}
                message = clean_message(text_from_runs(message_obj.get("runs")))
                if not message:
                    continue
                result.append({
                    "source_id": renderer.get("id") or action.get("id"),
                    "author": (renderer.get("authorName") or {}).get("simpleText"),
                    "author_channel_id": renderer.get("authorExternalChannelId"),
                    "message": message,
                    "offset_ms": int(offset) if str(offset or "").isdigit() else None,
                    "like_count": 0,
                })
    return result


def ensure_schema(conn):
    cols = {r[1] for r in conn.execute("PRAGMA table_info(comments)")}
    if "source_comment_id" not in cols:
        conn.execute("ALTER TABLE comments ADD COLUMN source_comment_id TEXT")
    conn.execute("""CREATE UNIQUE INDEX IF NOT EXISTS ux_comments_source
                    ON comments(video_id, comment_type, source_comment_id)
                    WHERE source_comment_id IS NOT NULL AND source_comment_id <> ''""")
    conn.execute("""CREATE TABLE IF NOT EXISTS import_state (
                    key TEXT PRIMARY KEY, value TEXT NOT NULL)""")
    conn.commit()


def backup(conn):
    BACKUPS.mkdir(parents=True, exist_ok=True)
    path = BACKUPS / ("banjo_before_import_" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + ".db")
    target = sqlite3.connect(path)
    try:
        conn.backup(target)
    finally:
        target.close()
    return path


def legacy_counts(cur, video_id, kind):
    # Existing rows predate source IDs. Match them as a multiset once so a
    # first re-scan does not blindly duplicate the old archive. This is only
    # a migration bridge; future imports use stable YouTube item IDs.
    rows = cur.execute(
        "SELECT author, message, offset_ms, COUNT(*) FROM comments "
        "WHERE video_id=? AND comment_type=? AND source_comment_id IS NULL "
        "GROUP BY author, message, offset_ms", (video_id, kind)).fetchall()
    return {(a or "", m or "", o): n for a, m, o, n in rows}


def insert_rows(cur, video_id, kind, rows):
    counts = legacy_counts(cur, video_id, kind)
    added = 0
    for row in rows:
        sid = str(row.get("source_id") or "").strip() or None
        author = row.get("author") or ""
        message = row["message"]
        offset = row.get("offset_ms")
        key = (author, message, offset)
        # Match old rows conservatively using a multiset; never delete or update them.
        if counts.get(key, 0):
            counts[key] -= 1
            continue
        if sid:
            cur.execute("""INSERT OR IGNORE INTO comments
                (video_id, author, author_channel_id, message, offset_ms,
                 like_count, comment_type, source_comment_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (video_id, author, row.get("author_channel_id"), message,
                 offset, row.get("like_count", 0), kind, sid))
        else:
            # Fallback identity is intentionally limited to this exact record.
            # Stable IDs are preferred; no broad author/text dedupe is performed.
            cur.execute("""INSERT INTO comments
                (video_id, author, author_channel_id, message, offset_ms,
                 like_count, comment_type, source_comment_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, NULL)""",
                (video_id, author, row.get("author_channel_id"), message,
                 offset, row.get("like_count", 0), kind))
        added += cur.rowcount
    return added


def select_rescan_batch(cur, channel):
    rows = cur.execute("SELECT video_id FROM videos WHERE channel=? AND upload_date>=? "
                       "ORDER BY upload_date DESC, video_id", (channel, START_DATE)).fetchall()
    ids = [r[0] for r in rows]
    if not ids:
        return []
    key = "last_video:" + channel
    last = cur.execute("SELECT value FROM import_state WHERE key=?", (key,)).fetchone()
    start = 0
    if last and last[0] in ids:
        start = (ids.index(last[0]) + 1) % len(ids)
    batch = [ids[(start + i) % len(ids)] for i in range(min(RESCAN_BATCH, len(ids)))]
    cur.execute("INSERT INTO import_state(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, batch[-1]))
    return batch


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="Do not modify database (default)")
    args = parser.parse_args()
    apply = APPLY and not args.dry_run
    if not DB_PATH.exists():
        print(f"Database not found: {DB_PATH}", file=sys.stderr)
        return 2
    if shutil.which("yt-dlp") is None:
        print("yt-dlp is not installed.", file=sys.stderr)
        return 2
    TMP.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA foreign_keys=ON")
    cur = conn.cursor()
    tables = {r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {"videos", "comments"}.issubset(tables):
        raise RuntimeError("Unexpected database schema; expected videos and comments.")
    if apply:
        print("Backup:", backup(conn))
        ensure_schema(conn)
    else:
        print("DRY RUN: database will not be changed. Set MONGOGUARD_APPLY=1 to apply.")

    totals = {"new_videos": 0, "comments": 0, "live_chat": 0, "scanned": 0}
    try:
        for channel, url in CHANNELS.items():
            print(f"\n[{channel}] Discovering all /videos and /streams entries…")
            all_ids = discover_video_ids(url)
            known = {r[0] for r in cur.execute("SELECT video_id FROM videos WHERE channel=?", (channel,))}
            new_ids = [v for v in all_ids if v not in known]
            # New uploads first, then rotate through every archived video in batches.
            old_batch = select_rescan_batch(cur, channel) if apply else [
                r[0] for r in cur.execute("SELECT video_id FROM videos WHERE channel=? AND upload_date>=? "
                                          "ORDER BY upload_date DESC LIMIT ?", (channel, START_DATE, RESCAN_BATCH))]
            todo = list(dict.fromkeys(new_ids + old_batch))
            print(f"[{channel}] {len(new_ids)} new videos; {len(old_batch)} existing videos in this scan batch.")
            for video_id in todo:
                info, err = fetch_video(video_id)
                if not info:
                    print(f"  SKIP {video_id}: {err}")
                    continue
                date = str(info.get("upload_date") or "")
                if len(date) != 8 or date < START_DATE:
                    continue
                comments = []
                for item in info.get("comments") or []:
                    if not isinstance(item, dict):
                        continue
                    message = clean_message(item.get("text"))
                    if message:
                        comments.append({
                            "source_id": item.get("id") or item.get("comment_id"),
                            "author": item.get("author"),
                            "author_channel_id": item.get("author_id"),
                            "message": message,
                            "offset_ms": None,
                            "like_count": item.get("like_count") or 0,
                        })
                chat = []
                for name in glob.glob(str(TMP / f"{video_id}*")):
                    path = Path(name)
                    if path.is_file() and path.suffix.lower() in {".json", ".json3"} and not path.name.endswith(".info.json"):
                        chat.extend(parse_chat(path))
                title = info.get("title") or video_id
                video_url = info.get("webpage_url") or f"https://www.youtube.com/watch?v={video_id}"
                if apply:
                    cur.execute("""INSERT INTO videos
                        (video_id,title,upload_date,had_comments,had_live_chat,url,channel)
                        VALUES (?,?,?,?,?,?,?) ON CONFLICT(video_id) DO NOTHING""",
                        (video_id,title,date,int(bool(comments)),int(bool(chat)),video_url,channel))
                    c_added = insert_rows(cur, video_id, "comment", comments)
                    l_added = insert_rows(cur, video_id, "live_chat", chat)
                    if c_added:
                        cur.execute("UPDATE videos SET had_comments=1 WHERE video_id=?", (video_id,))
                    if l_added:
                        cur.execute("UPDATE videos SET had_live_chat=1 WHERE video_id=?", (video_id,))
                    conn.commit()
                else:
                    c_added, l_added = len(comments), len(chat)
                totals["scanned"] += 1
                totals["new_videos"] += int(video_id not in known)
                totals["comments"] += c_added
                totals["live_chat"] += l_added
                print(f"  {video_id}: +{c_added} comments, +{l_added} live-chat")
        if apply:
            fts = cur.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='comments_fts'").fetchone()
            if fts:
                cur.execute("INSERT INTO comments_fts(comments_fts) VALUES('rebuild')")
                cur.execute("INSERT INTO comments_fts(comments_fts) VALUES('optimize')")
            conn.commit()
        print("\nSummary:", json.dumps(totals, ensure_ascii=False))
        return 0
    finally:
        conn.close()
        shutil.rmtree(TMP, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
