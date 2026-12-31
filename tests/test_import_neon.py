import json
import os
import tempfile
import unittest
from unittest.mock import patch

from scripts import import_neon


class NeonImporterUnitTests(unittest.TestCase):
    def test_clean_message_drops_emoji_only_and_preserves_words(self):
        self.assertEqual(import_neon.clean_message("😀😂"), "")
        self.assertEqual(import_neon.clean_message("Hej 😀 världen"), "Hej  världen".strip())

    def test_parse_chat_reads_replay_actions_and_skips_empty_messages(self):
        payload = {
            "replayChatItemAction": {
                "videoOffsetTimeMsec": "12500",
                "actions": [{
                    "addChatItemAction": {
                        "item": {
                            "liveChatTextMessageRenderer": {
                                "id": "chat-1",
                                "authorName": {"simpleText": "Test"},
                                "authorExternalChannelId": "UC123",
                                "message": {"runs": [{"text": "Hej "}, {"text": "världen"}]}
                            }
                        }
                    }
                }]
            }
        }
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", suffix=".json", delete=False) as f:
            f.write(json.dumps(payload) + "\n")
            path = f.name
        try:
            rows = import_neon.parse_chat(path)
        finally:
            os.unlink(path)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["source_id"], "chat-1")
        self.assertEqual(rows[0]["message"], "Hej världen")
        self.assertEqual(rows[0]["offset_ms"], 12500)

    def test_parse_chat_reads_json3_events(self):
        payload = {"events": [
            {"tStartMs": 1500, "segs": [{"utf8": "Hej "}, {"utf8": "från chatten"}]},
            {"tStartMs": 2500, "segs": [{"utf8": "😀"}]},
        ]}
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", suffix=".json3", delete=False) as f:
            f.write(json.dumps(payload))
            path = f.name
        try:
            rows = import_neon.parse_chat(path)
        finally:
            os.unlink(path)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["message"], "Hej från chatten")
        self.assertEqual(rows[0]["offset_ms"], 1500)
        self.assertTrue(rows[0]["source_id"].startswith("json3:"))


    def test_visibility_scan_requires_complete_comment_count(self):
        class FakeConn:
            def __init__(self):
                self.calls = []
            def execute(self, sql, params):
                self.calls.append((sql, params))
        conn = FakeConn()
        self.assertFalse(import_neon.record_comment_visibility(
            conn, "abcdefghijk", [{"id": "present"}], 2
        ))
        self.assertEqual(conn.calls, [])

    def test_visibility_scan_updates_only_after_complete_export(self):
        class FakeConn:
            def __init__(self):
                self.calls = []
            def execute(self, sql, params):
                self.calls.append((sql, params))
        conn = FakeConn()
        checked = import_neon.record_comment_visibility(
            conn, "abcdefghijk", [{"id": "present"}], 1
        )
        self.assertTrue(checked)
        self.assertEqual(len(conn.calls), 2)
        self.assertEqual(conn.calls[0][1], ("abcdefghijk", ["present"]))
        self.assertEqual(conn.calls[1][1], ("abcdefghijk", ["present"]))

    def test_visibility_scan_never_flags_fallback_source_ids(self):
        # Comments without a YouTube ID are stored with synthetic fallback
        # IDs that can never appear in a raw export. They must be excluded
        # from absence tracking or live comments get flagged as deleted.
        class FakeConn:
            def __init__(self):
                self.calls = []
            def execute(self, sql, params):
                self.calls.append((sql, params))
        conn = FakeConn()
        checked = import_neon.record_comment_visibility(
            conn, "abcdefghijk", [{"text": "Hej världen"}], 1
        )
        self.assertTrue(checked)
        self.assertEqual(conn.calls[0][1], ("abcdefghijk", []))
        self.assertEqual(conn.calls[1][1], ("abcdefghijk", []))
        for sql, _ in conn.calls:
            self.assertIn("NOT LIKE", sql)
            self.assertIn("fallback:", sql)

    def test_fetch_uses_configured_timeout(self):
        with tempfile.TemporaryDirectory() as root:
            with patch.object(import_neon, "run") as run:
                run.return_value.returncode = 1
                run.return_value.stderr = "unavailable"
                import_neon.fetch("abcdefghijk", root)
            self.assertEqual(run.call_args.kwargs["timeout"], import_neon.FETCH_TIMEOUT)

    def test_fetch_uses_video_specific_directory(self):
        with tempfile.TemporaryDirectory() as root:
            with patch.object(import_neon, "run") as run:
                run.return_value.returncode = 1
                run.return_value.stderr = "not found"
                info, error, chat = import_neon.fetch("abcdefghijk", root)
            self.assertIsNone(info)
            self.assertEqual(chat, [])
            self.assertTrue(os.path.isdir(os.path.join(root, "abcdefghijk")))


if __name__ == "__main__":
    unittest.main()
