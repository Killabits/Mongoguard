#!/usr/bin/env python3
"""One-time, append-only migration from MongoGuard SQLite to Neon PostgreSQL.

Run locally where both the SQLite file and a direct Neon DATABASE_URL are available:
  pip install "psycopg[binary]>=3.2,<4"
  DATABASE_URL='postgresql://...direct-host...' python scripts/migrate_sqlite_to_postgres.py /path/to/banjo.db

The script never deletes source rows. It refuses to write if the target already
contains videos/comments, and validates row counts after the import.
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from pathlib import Path

import psycopg
from psycopg.rows import tuple_row

BATCH_SIZE = 2000


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("sqlite_db", type=Path)
    parser.add_argument("--batch-size", type=int, default=BATCH_SIZE)
    args = parser.parse_args()

    db_url = os.environ.get("DATABASE_URL")
    if not db_url:
        parser.error("Set DATABASE_URL to the Neon DIRECT connection string (no -pooler host).")
    if not args.sqlite_db.is_file():
        parser.error(f"SQLite database not found: {args.sqlite_db}")
    if args.batch_size < 1:
        parser.error("--batch-size must be positive")

    src = sqlite3.connect(f"file:{args.sqlite_db.resolve()}?mode=ro", uri=True)
    src.row_factory = sqlite3.Row
    try:
        src.execute("PRAGMA query_only=ON")
        video_count = src.execute("SELECT COUNT(*) FROM videos").fetchone()[0]
        comment_count = src.execute("SELECT COUNT(*) FROM comments").fetchone()[0]
        if not video_count or not comment_count:
            raise RuntimeError("Source database is unexpectedly empty.")

        with psycopg.connect(db_url, row_factory=tuple_row, connect_timeout=20) as dst:
            with dst.cursor() as cur:
                cur.execute("SELECT COUNT(*) FROM videos")
                target_videos = cur.fetchone()[0]
                cur.execute("SELECT COUNT(*) FROM comments")
                target_comments = cur.fetchone()[0]
                if target_videos or target_comments:
                    raise RuntimeError(
                        f"Target is not empty (videos={target_videos}, comments={target_comments}); "
                        "refusing to merge or overwrite."
                    )

            with dst.cursor() as cur:
                video_rows = src.execute("""
                    SELECT video_id, title, upload_date, had_comments,
                           had_live_chat, url, channel
                    FROM videos ORDER BY video_id
                """)
                while batch := video_rows.fetchmany(args.batch_size):
                    cur.executemany("""
                        INSERT INTO videos
                        (video_id, title, upload_date, had_comments, had_live_chat, url, channel)
                        VALUES (%s,%s,%s,%s,%s,%s,%s)
                    """, [tuple(r) for r in batch])
                    dst.commit()
                    print(f"Videos imported: {cur.rowcount if cur.rowcount >= 0 else 'batch'}", flush=True)

            with dst.cursor() as cur:
                comment_rows = src.execute("""
                    SELECT id, video_id, author, author_channel_id, message,
                           offset_ms, like_count, comment_type
                    FROM comments ORDER BY id
                """)
                imported = 0
                while batch := comment_rows.fetchmany(args.batch_size):
                    cur.executemany("""
                        INSERT INTO comments
                        (id, video_id, author, author_channel_id, message,
                         offset_ms, like_count, comment_type)
                        VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
                    """, [tuple(r) for r in batch])
                    dst.commit()
                    imported += len(batch)
                    print(f"Comments imported: {imported}/{comment_count}", flush=True)

            with dst.cursor() as cur:
                cur.execute("SELECT COUNT(*) FROM videos")
                actual_videos = cur.fetchone()[0]
                cur.execute("SELECT COUNT(*) FROM comments")
                actual_comments = cur.fetchone()[0]
                cur.execute("SELECT COUNT(*) FROM comments WHERE search_document IS NULL")
                missing_search = cur.fetchone()[0]
                cur.execute("""
                    SELECT comment_type, COUNT(*) FROM comments
                    GROUP BY comment_type ORDER BY comment_type
                """)
                type_counts = cur.fetchall()

            expected = (video_count, comment_count)
            actual = (actual_videos, actual_comments)
            print(f"Expected videos/comments: {expected}")
            print(f"Actual videos/comments:   {actual}")
            print(f"Comment types: {type_counts}")
            print(f"Rows missing search vector: {missing_search}")
            if actual != expected or missing_search:
                raise RuntimeError("Post-migration validation failed; keep source DB unchanged.")
            print("MIGRATION VERIFIED")
    finally:
        src.close()
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"MIGRATION FAILED: {exc}", file=sys.stderr)
        raise
