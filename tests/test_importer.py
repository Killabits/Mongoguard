import importlib.util
import sqlite3
import tempfile
import unittest
from pathlib import Path

# The project dependency is installed from requirements.txt in CI.
spec = importlib.util.spec_from_file_location(
    "mongo_importer", Path(__file__).parents[1] / "scripts" / "auto_update_banjo.py"
)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


class ImporterTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.executescript("""
            CREATE TABLE videos (
                video_id TEXT PRIMARY KEY, title TEXT, upload_date TEXT,
                had_comments INTEGER, had_live_chat INTEGER, url TEXT, channel TEXT
            );
            CREATE TABLE comments (
                id INTEGER PRIMARY KEY AUTOINCREMENT, video_id TEXT,
                author TEXT, author_channel_id TEXT, message TEXT,
                offset_ms INTEGER, like_count INTEGER, comment_type TEXT
            );
        """)
        mod.ensure_schema(self.db)
        self.cur = self.db.cursor()

    def tearDown(self):
        self.db.close()

    def test_schema_adds_id_without_removing_existing_rows(self):
        self.cur.execute(
            "INSERT INTO comments(video_id,author,message,comment_type) VALUES('v','A','old','comment')"
        )
        self.db.commit()
        mod.ensure_schema(self.db)
        row = self.cur.execute("SELECT message,source_comment_id FROM comments").fetchone()
        self.assertEqual(row, ("old", None))

    def test_stable_ids_dedupe_retries_but_keep_distinct_repeated_messages(self):
        rows = [
            {"source_id": "c1", "author": "A", "message": "Hej!", "offset_ms": None},
            {"source_id": "c2", "author": "A", "message": "Hej!", "offset_ms": None},
        ]
        self.assertEqual(mod.insert_rows(self.cur, "v", "comment", rows), 2)
        self.assertEqual(mod.insert_rows(self.cur, "v", "comment", rows), 0)
        self.assertEqual(self.cur.execute("SELECT COUNT(*) FROM comments").fetchone()[0], 2)

    def test_legacy_rows_are_preserved_and_matched_once(self):
        self.cur.execute(
            "INSERT INTO comments(video_id,author,message,offset_ms,comment_type) "
            "VALUES('v','A','gammalt',10,'live_chat')"
        )
        rows = [{"source_id": "chat-1", "author": "A", "message": "gammalt", "offset_ms": 10}]
        self.assertEqual(mod.insert_rows(self.cur, "v", "live_chat", rows), 0)
        self.assertEqual(self.cur.execute("SELECT COUNT(*) FROM comments").fetchone()[0], 1)

    def test_clean_message_discards_emoji_only_and_preserves_text(self):
        self.assertEqual(mod.clean_message("  "), "")
        self.assertEqual(mod.clean_message("Hej!"), "Hej!")


if __name__ == "__main__":
    unittest.main()
