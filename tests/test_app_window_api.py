# -*- coding: utf-8 -*-
"""App window task endpoints: task-scoped instruction inbox and nonce gate."""
import http.client
import json
import os
import pathlib
import re
import tempfile
import unittest
from unittest import mock

import webapp
from pai import job_runner as JR


class AppWindowTaskApiTest(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = pathlib.Path(self.td.name) / "jobs.db"
        self.job_db = mock.patch.object(JR, "DB_PATH", self.db)
        self.job_db.start()
        self.env = mock.patch.dict(os.environ, {"PAI_JOB_RUNNER": "on", "PAI_DEV_INSECURE": "1"})
        self.env.start()
        self.httpd, self.thread = webapp.start(
            port=0, db_path=str(pathlib.Path(self.td.name) / "memory.db"), quiet=True)
        self.port = self.httpd.server_address[1]
        _, html = self.req("GET", "/chat")
        match = re.search(r'window\.__DSH_NONCE__="([^"]+)"', html)
        self.assertTrue(match, "dev-insecure page should expose test nonce")
        self.nonce = match.group(1)

    def tearDown(self):
        webapp.stop(self.httpd, self.thread)
        self.env.stop()
        self.job_db.stop()
        self.td.cleanup()

    def req(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        h = {"Content-Type": "application/json"}
        h.update(headers or {})
        conn.request(method, path, json.dumps(body or {}).encode("utf-8"), h)
        response = conn.getresponse()
        data = response.read().decode("utf-8", "replace")
        conn.close()
        return response.status, data

    def write_headers(self):
        return {
            "Origin": "http://127.0.0.1:%d" % self.port,
            "X-DSH-Nonce": self.nonce,
        }

    def test_instruction_is_bound_to_requested_job_and_visible_as_pending(self):
        job = JR.create("API test task", "original prompt")
        JR.start(job["id"])
        status, raw = self.req(
            "POST", "/api/app/tasks/%s/instructions" % job["id"],
            {"instruction": "补充：检查日志"}, self.write_headers())
        self.assertEqual(status, 202, raw)
        result = json.loads(raw)
        self.assertEqual(result["job_id"], job["id"])
        status, raw = self.req("GET", "/api/app/tasks/%s" % job["id"])
        self.assertEqual(status, 200, raw)
        snapshot = json.loads(raw)
        self.assertEqual(snapshot["task"]["prompt"], "original prompt")
        self.assertEqual(snapshot["task"]["status"], "running")
        self.assertEqual(snapshot["pending_instructions"][0]["payload"]["instruction"], "补充：检查日志")

    def test_instruction_write_without_nonce_is_rejected(self):
        job = JR.create("nonce test task")
        status, raw = self.req(
            "POST", "/api/app/tasks/%s/instructions" % job["id"],
            {"instruction": "不应写入"})
        self.assertEqual(status, 403, raw)
        self.assertEqual(JR.pending_instructions(job["id"]), [])

    def test_app_route_and_assets_are_isolated_from_web_chat(self):
        status, app = self.req("GET", "/app")
        self.assertEqual(status, 200)
        self.assertIn("独立 App 窗口", app)
        status, script = self.req("GET", "/m1/app_window.js")
        self.assertEqual(status, 200)
        self.assertIn("/api/app/chat", script)
        status, chat = self.req("GET", "/chat")
        self.assertEqual(status, 200)
        self.assertIn("给月白发消息", chat)
        self.assertNotIn("独立 App 窗口", chat)

    def test_app_chat_endpoint_streams_without_changing_legacy_endpoint(self):
        handler = webapp.Handler
        original = handler._sse_chat
        calls = []
        handler._sse_chat = lambda instance, text, model=None: calls.append((instance.path, text, model))
        try:
            status, raw = self.req(
                "POST", "/api/app/chat", {"text": "第一条 App 消息"},
                self.write_headers())
            self.assertEqual(status, 200, raw)
            self.assertEqual(calls, [("/api/app/chat", "第一条 App 消息", None)])
        finally:
            handler._sse_chat = original

    def test_unknown_task_returns_404(self):
        status, raw = self.req(
            "POST", "/api/app/tasks/not-a-real-job/instructions",
            {"instruction": "补充"}, self.write_headers())
        self.assertEqual(status, 404, raw)


if __name__ == "__main__":
    unittest.main()
