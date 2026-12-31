import unittest
from unittest.mock import MagicMock, patch

import app as mongo_app


class SearchApiTests(unittest.TestCase):
    def setUp(self):
        mongo_app.app.config.update(TESTING=True)
        self.client = mongo_app.app.test_client()

    def test_health_checks_process_liveness(self):
        response = self.client.get("/health")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {"status": "ok"})

    @patch("app.rows")
    def test_search_returns_existing_frontend_contract(self, rows):
        rows.side_effect = [
            [{"n": 1}],
            [{
                "author": "@test", "message": "sanning",
                "offset_ms": 12500, "comment_type": "live_chat",
                "title": "Testvideo", "upload_date": "20261201",
                "channel": "ANJO1", "video_id": "abcdefghijk", "is_deleted": False,
                "comment_created_at": None, "missing_scan_count": None,
                "first_missing_at": None, "last_missing_at": None,
            }],
        ]
        response = self.client.get("/api/search?q=sanning")
        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertEqual(body["total"], 1)
        item = body["results"][0]
        self.assertEqual(item["author"], "@test")
        self.assertEqual(item["video_title"], "Testvideo")
        self.assertEqual(item["comment_type"], "live_chat")
        self.assertEqual(item["offset_s"], 12)
        self.assertEqual(item["url"], "https://www.youtube.com/watch?v=abcdefghijk&t=12s")

    @patch("app.rows")
    def test_search_filters_type_and_channel(self, rows):
        rows.side_effect = [[{"n": 0}], []]
        response = self.client.get("/api/search?q=hej&channel=ANJO1&type=comment")
        self.assertEqual(response.status_code, 200)
        sql, params = rows.call_args_list[0].args
        self.assertIn("c.comment_type=%s", sql)
        self.assertIn("v.channel=%s", sql)
        self.assertEqual(params, ("hej", "ANJO1", "comment"))

    def test_homepage_visit_logs_client_ip_and_timestamp(self):
        with self.assertLogs(mongo_app.app.logger, level="WARNING") as captured:
            response = self.client.get("/", headers={"CF-Connecting-IP": "203.0.113.25"})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(any("MONGOGUARD_VISIT" in line and "203.0.113.25" in line and "timestamp=" in line for line in captured.output))

    def test_homepage_visit_uses_render_forwarded_ip(self):
        with self.assertLogs(mongo_app.app.logger, level="INFO") as captured:
            self.client.get("/", headers={"X-Forwarded-For": "198.51.100.42, 10.0.0.1"})
        self.assertTrue(any("198.51.100.42" in line for line in captured.output))

    @patch("app.app.logger.warning")
    def test_api_requests_are_not_visitor_page_logs(self, log_warning):
        self.client.get("/health", headers={"CF-Connecting-IP": "203.0.113.25"})
        log_warning.assert_not_called()

    def test_missing_database_url_raises_clear_error(self):
        with patch.object(mongo_app, "_pool", None), patch.object(mongo_app, "DATABASE_URL", None):
            with self.assertRaises(RuntimeError):
                mongo_app.get_pool()

    def test_rows_borrows_connection_from_pool(self):
        pool = MagicMock()
        conn = pool.connection.return_value.__enter__.return_value
        cur = conn.cursor.return_value.__enter__.return_value
        cur.description = [("n",)]
        cur.fetchall.return_value = [{"n": 7}]
        with patch.object(mongo_app, "get_pool", return_value=pool):
            self.assertEqual(mongo_app.rows("SELECT 1"), [{"n": 7}])
        pool.connection.assert_called_once()
        cur.execute.assert_called_once_with("SELECT 1", ())

    def test_empty_search_does_not_query_database(self):
        with patch("app.rows") as rows:
            response = self.client.get("/api/search")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {"results": [], "total": 0})
        rows.assert_not_called()


if __name__ == "__main__":
    unittest.main()
