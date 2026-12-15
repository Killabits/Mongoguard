#!/usr/bin/env python3
"""
MongoGuard incremental YouTube importer.

Draft baseline based on the supplied auto_update_banjo.py.
IMPORTANT: do not run against production until tested on a copy of banjo.db.
"""

from __future__ import annotations

import glob
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

try:
    import emoji
except ImportError:
    print("Missing dependency: install requirements.txt (emoji package).", file=sys.stderr)
    raise

BASE_DIR = Path(__file__).resolve().parent.parent
DB_PATH = Path(os.environ.get("MONGOGUARD_DB", BASE_DIR / "banjo.db"))
TMP_DIR = BASE_DIR / "auto_update_tmp"
BACKUP_DIR = BASE_DIR / "backups"

# More than 15 reduces the chance of missing uploads between scheduled runs.
# Increase this if the updater is not run regularly.
RECENT_PLAYLIST_LIMIT = int(os.environ.get("MONGOGUARD_PLAYLIST_LIMIT", "100"))
CHANNELS = {
    "MotVikten": "https://www.youtube.com/@MotVikten",
    "ANJO1": "https://www.youtube.com/@ANJO1",
    "CarlFredrikAlexanderRask": "https://www.youtube.com/@CarlFredrikAlexanderRask",
}
SHORTCODE_RE = re.compile(r":[a-z0-9_+-]{2,}:", re.IGNORECASE)
MULTISPACE_RE = re.compile(r"[ \t]{2,}")


def clean_message(value: str | None) -> str:
    """Remove emoji characters only; preserve all remaining text and punctuation."""
    if not value:
        return ""
    text = SHORTCODE_RE.sub("", str(value))
    text = emoji.replace_emoji(text, replace="")
    text = MULTISPACE_RE.sub(" ", text)
    return "\n".join(line.strip() for line in text.splitlines() if line.strip()).strip()


def extract_runs_text(runs) -> str:
    if not isinstance(runs, list):
        return ""
    return "".join(
        str(item["text"])
        for item in runs
        if isinstance(item, dict) and item.get("text") is not None
    ).strip()


def run_cmd(args: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(args, capture_output=True, text=True, check=False)


def get_channel_cutoff_date(cur: sqlite3.Cursor, channel: str) -> str:
    row = cur.execute(
        """SELECT MAX(upload_date) FROM videos
           WHERE channel=? AND upload_date IS NOT NULL AND LENGTH(upload_date)=8""",
        (channel,),
    ).fetchone()
    latest = row[0] if row and row[0] else None
    if not latest:
        return (datetime.utcnow() - timedelta(days=7)).strftime("%Y%m%d")
    try:
        return (datetime.strptime(latest, "%Y%m%d") - timedelta(days=1)).strftime("%Y%m%d")
    except ValueError:
        return latest


def fetch_candidate_ids(channel_url: str, existing_ids: set[str]) -> list[str]:
    candidates, seen = [], set()
    for tab in ("videos", "streams"):
        result = run_cmd([
            "yt-dlp", "--flat-playlist", "--no-warnings",
            "--playlist-end", str(RECENT_PLAYLIST_LIMIT),
            "--print", "%(id)s", f"{channel_url}/{tab}",
        ])
        if result.returncode not in (0, 1):
            print(f"WARNING: playlist lookup failed for {channel_url}/{tab}: {result.stderr[-500:]}")
        for line in result.stdout.splitlines():
            video_id = line.strip()
            if len(video_id) == 11 and video_id not in existing_ids and video_id not in seen:
                seen.add(video_id)
                candidates.append(video_id)
    return candidates


def fetch_video_info(video_id: str, out_dir: Path) -> dict | None:
    result = run_cmd([
        "yt-dlp", "--skip-download", "--no-warnings", "--ignore-errors",
        "--write-info-json", "--no-write-playlist-metafiles",
        "-o", str(out_dir / "%(id)s.%(ext)s"),
        f"https://www.youtube.com/watch?v={video_id}",
    ])
    info_path = out_dir / f"{video_id}.info.json"
    if not info_path.exists():
        if result.stderr:
            print(f"WARNING: metadata unavailable for {video_id}: {result.stderr[-400:]}")
        return None
    try:
        return json.loads(info_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"WARNING: invalid info JSON for {video_id}: {exc}")
        return None


def download_comments_and_chat(video_id: str, out_dir: Path) -> dict | None:
    """Write comments into info JSON and request live_chat subtitle/replay data."""
    info_path = out_dir / f"{video_id}.info.json"
    # Remove metadata from the preliminary lookup so a failed comment fetch
    # cannot be mistaken for a successful, empty download.
    info_path.unlink(missing_ok=True)
    result = run_cmd([
        "yt-dlp", "--skip-download", "--no-warnings", "--ignore-errors",
        "--write-info-json", "--write-comments", "--write-subs",
        "--sub-langs", "live_chat", "--sub-format", "json3/json",
        "--no-write-playlist-metafiles",
        "-o", str(out_dir / "%(id)s.%(ext)s"),
        f"https://www.youtube.com/watch?v={video_id}",
    ])
    if not info_path.exists():
        if result.stderr:
            print(f"WARNING: comments/chat download issue for {video_id}: {result.stderr[-500:]}")
        return None
    try:
        return json.loads(info_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"WARNING: invalid downloaded info JSON for {video_id}: {exc}")
        return None


def parse_livechat_file(chat_path: Path) -> list[dict]:
    rows = []
    with chat_path.open("r", encoding="utf-8") as handle:
        for line in handle:
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict):
                continue
            replay = obj.get("replayChatItemAction")
            actions = replay.get("actions") or [] if isinstance(replay, dict) else obj.get("actions", [])
            replay_offset = None
            if isinstance(replay, dict) and replay.get("videoOffsetTimeMsec") is not None:
                try:
                    replay_offset = int(replay["videoOffsetTimeMsec"])
                except (TypeError, ValueError):
                    pass
            for action in actions:
                if not isinstance(action, dict):
                    continue
                add = action.get("addChatItemAction") or action.get("addLiveChatTickerItemAction")
                item = add.get("item") if isinstance(add, dict) else None
                if not isinstance(item, dict):
                    continue
                renderer = (
                    item.get("liveChatTextMessageRenderer")
                    or item.get("liveChatPaidMessageRenderer")
                    or item.get("liveChatMembershipItemRenderer")
                )
                if not isinstance(renderer, dict):
                    continue
                author_obj = renderer.get("authorName") or {}
                author = author_obj.get("simpleText") if isinstance(author_obj, dict) else None
                message_obj = renderer.get("message") or {}
                raw = extract_runs_text(message_obj.get("runs") if isinstance(message_obj, dict) else [])
                cleaned = clean_message(raw)
                # Emoji-only messages become empty and are discarded. Text + emoji keeps the text.
                if not cleaned:
                    continue
                offset = replay_offset
                if offset is None and renderer.get("videoOffsetTimeMsec") is not None:
                    try:
                        offset = int(renderer["videoOffsetTimeMsec"])
                    except (TypeError, ValueError):
                        pass
                rows.append({
                    "author": author,
                    "author_channel_id": renderer.get("authorExternalChannelId"),
                    "message": cleaned,
                    "offset_ms": offset,
                })
    return rows


def create_backup(conn: sqlite3.Connection) -> Path:
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    backup = BACKUP_DIR / f"banjo_backup_{datetime.utcnow():%Y%m%d_%H%M%S}.db"
    target = sqlite3.connect(backup)
    try:
        conn.backup(target)
    finally:
        target.close()
    return backup


def insert_message(cur: sqlite3.Cursor, row: dict, video_id: str, kind: str) -> None:
    cur.execute(
        """INSERT INTO comments
           (video_id, author, author_channel_id, message, offset_ms, like_count, comment_type)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (video_id, row.get("author"), row.get("author_channel_id"),
         row["message"], row.get("offset_ms"), row.get("like_count", 0), kind),
    )
    # Do not manually insert into comments_fts. The production DB has an INSERT
    # trigger maintaining its external-content FTS5 index; doing both can conflict.


def main() -> int:
    if not DB_PATH.exists() or DB_PATH.stat().st_size == 0:
        print(f"ERROR: database not found: {DB_PATH}")
        return 1
    if shutil.which("yt-dlp") is None:
        print("ERROR: yt-dlp is not installed or not in PATH.")
        return 1

    shutil.rmtree(TMP_DIR, ignore_errors=True)
    TMP_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA foreign_keys=ON")
    cur = conn.cursor()

    required = {"videos", "comments"}
    tables = {r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not required.issubset(tables):
        print(f"ERROR: unexpected database schema; missing {required - tables}")
        conn.close()
        return 1

    backup_path = create_backup(conn)
    print(f"Backup: {backup_path}")
    existing_ids = {r[0] for r in cur.execute("SELECT video_id FROM videos") if r[0]}
    totals = {"videos": 0, "comments": 0, "live_chat": 0}

    try:
        for channel, channel_url in CHANNELS.items():
            cutoff = get_channel_cutoff_date(cur, channel)
            print(f"\n[{channel}] scanning /videos and /streams from {cutoff}")
            candidates = fetch_candidate_ids(channel_url, existing_ids)
            print(f"[{channel}] {len(candidates)} unseen candidate IDs")

            for video_id in candidates:
                info = fetch_video_info(video_id, TMP_DIR)
                if not info:
                    continue
                upload_date = str(info.get("upload_date") or "")
                if len(upload_date) != 8 or upload_date < cutoff:
                    continue

                downloaded = download_comments_and_chat(video_id, TMP_DIR)
                if downloaded is None:
                    # Do not mark the video as processed; a later run can retry it.
                    continue
                title = downloaded.get("title") or info.get("title") or video_id
                video_url = downloaded.get("webpage_url") or info.get("webpage_url") or f"https://www.youtube.com/watch?v={video_id}"

                comments = []
                for item in downloaded.get("comments") or []:
                    if not isinstance(item, dict):
                        continue
                    message = clean_message(item.get("text"))
                    if message:
                        comments.append({
                            "author": item.get("author"),
                            "author_channel_id": item.get("author_id"),
                            "message": message,
                            "like_count": item.get("like_count") or 0,
                        })

                chat_rows = []
                for path in glob.glob(str(TMP_DIR / f"{video_id}*")):
                    chat_path = Path(path)
                    if chat_path.name.endswith(".info.json") or not chat_path.is_file():
                        continue
                    # Only parse subtitle/replay JSON files, not unrelated sidecar files.
                    if chat_path.suffix.lower() not in {".json", ".json3"}:
                        continue
                    chat_rows.extend(parse_livechat_file(chat_path))

                cur.execute(
                    """INSERT INTO videos
                       (video_id, title, upload_date, had_comments, had_live_chat, url, channel)
                       VALUES (?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(video_id) DO NOTHING""",
                    (video_id, title, upload_date, int(bool(comments)),
                     int(bool(chat_rows)), video_url, channel),
                )
                for row in comments:
                    insert_message(cur, row, video_id, "comment")
                for row in chat_rows:
                    insert_message(cur, row, video_id, "live_chat")

                existing_ids.add(video_id)
                totals["videos"] += 1
                totals["comments"] += len(comments)
                totals["live_chat"] += len(chat_rows)
                conn.commit()
                print(f"  {video_id}: {len(comments)} comments, {len(chat_rows)} live-chat messages")

        # Rebuild once from the source table to ensure FTS is synchronized.
        has_fts = cur.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='comments_fts'"
        ).fetchone()
        if has_fts:
            cur.execute("INSERT INTO comments_fts(comments_fts) VALUES('rebuild')")
            cur.execute("INSERT INTO comments_fts(comments_fts) VALUES('optimize')")
        conn.commit()
        print("\nUPDATE COMPLETE")
        print(f"New videos: {totals['videos']}")
        print(f"New comments: {totals['comments']}")
        print(f"New live-chat messages: {totals['live_chat']}")
        return 0
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
        shutil.rmtree(TMP_DIR, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
