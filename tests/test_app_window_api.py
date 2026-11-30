# -*- coding: utf-8 -*-
"""Core conversation/task integration tests; no App-specific API surface."""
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


class CoreConversationTaskApiTest(unittest.TestCase):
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
        return {"Origin": "http://127.0.0.1:%d" % self.port,
                "X-DSH-Nonce": self.nonce}

    def test_existing_chat_surface_is_canonical(self):
        status, html = self.req("GET", "/chat")
        self.assertEqual(status, 200)
        self.assertIn("给月白发消息", html)
        status, missing = self.req("GET", "/app")
        self.assertEqual(status, 404)

    def test_job_instruction_uses_existing_jobs_namespace_and_nonce(self):
        job = JR.create("API test task", "original prompt")
        JR.start(job["id"])
        status, raw = self.req(
            "POST", "/api/jobs/%s/instructions" % job["id"],
            {"instruction": "补充：检查日志"}, self.write_headers())
        self.assertEqual(status, 202, raw)
        result = json.loads(raw)
        self.assertEqual(result["job_id"], job["id"])
        self.assertEqual(JR.get(job["id"])["prompt"], "original prompt")
        self.assertEqual(JR.pending_instructions(job["id"])[0]["payload"]["instruction"],
                         "补充：检查日志")

    def test_job_instruction_without_nonce_is_rejected(self):
        job = JR.create("nonce test task")
        status, raw = self.req(
            "POST", "/api/jobs/%s/instructions" % job["id"],
            {"instruction": "不应写入"})
        self.assertEqual(status, 403, raw)
        self.assertEqual(JR.pending_instructions(job["id"]), [])

    def test_unknown_job_instruction_returns_404(self):
        status, raw = self.req(
            "POST", "/api/jobs/not-a-real-job/instructions",
            {"instruction": "补充"}, self.write_headers())
        self.assertEqual(status, 404, raw)


if __name__ == "__main__":
    unittest.main()
