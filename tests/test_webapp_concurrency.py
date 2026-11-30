# -*- coding: utf-8 -*-
"""连续对话：长分析未结束时，普通消息仍能独立回答。"""
import http.client
import json
import pathlib
import tempfile
import threading
import time
import unittest

import webapp


class SlowOrch:
    started = threading.Event()
    release = threading.Event()

    def __init__(self, mem):
        pass

    def handle(self, text, **kw):
        if "LONG" in text:
            SlowOrch.started.set()
            SlowOrch.release.wait(10)
            return {"response": "LONG_DONE", "trace": {}}
        return {"response": "FAST_OK", "trace": {}}


class ConcurrentChatTest(unittest.TestCase):
    def setUp(self):
        SlowOrch.started.clear()
        SlowOrch.release.clear()
        self.old = webapp.Orchestrator
        webapp.Orchestrator = SlowOrch
        self.db = pathlib.Path(tempfile.mkdtemp()) / "concurrent.db"
        self.httpd, self.thread = webapp.start(port=0, db_path=str(self.db), quiet=True)
        self.port = self.httpd.server_address[1]

    def tearDown(self):
        SlowOrch.release.set()
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)
        webapp.Orchestrator = self.old

    def _post(self, path, body):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        conn.request("POST", path, body=json.dumps(body),
                     headers={"Content-Type": "application/json"})
        r = conn.getresponse()
        raw = r.read().decode("utf-8", "replace")
        conn.close()
        return r.status, raw

    def test_chat_answers_while_sse_analysis_runs(self):
        sse_result = {}

        def run_sse():
            try:
                sse_result["out"] = self._post("/api/events", {"text": "LONG analysis"})
            except Exception as exc:  # pragma: no cover
                sse_result["err"] = exc

        t = threading.Thread(target=run_sse, daemon=True)
        t.start()
        self.assertTrue(SlowOrch.started.wait(5), "SSE 分析没有开始")

        for i in range(3):
            t0 = time.perf_counter()
            status, raw = self._post("/api/chat", {"text": "快速问题%d" % i, "remember": False})
            elapsed = time.perf_counter() - t0
            self.assertEqual(200, status)
            self.assertIn("FAST_OK", raw)
            self.assertLess(elapsed, 2.0, "并发消息被长分析阻塞了")

        SlowOrch.release.set()
        t.join(timeout=10)
        self.assertFalse(t.is_alive())
        self.assertIn("LONG_DONE", sse_result.get("out", ("", ""))[1])


if __name__ == "__main__":
    unittest.main()
