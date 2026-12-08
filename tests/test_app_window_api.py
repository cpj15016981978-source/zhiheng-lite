# -*- coding: utf-8 -*-
"""Core conversation/task integration tests; no App-specific API surface."""
import http.client
import json
import os
import pathlib
import re
import tempfile
import threading
import unittest
from unittest import mock

import webapp
from pai import job_runner as JR
from pai import job_worker as W


class CoreConversationTaskApiTest(unittest.TestCase):
    def _quarantine_background(self):
        """停掉其他测试遗留下来的 Worker/提醒调度线程；不改生产配置。"""
        try:
            W.stop_background()
        except Exception:
            pass
        thread = getattr(W, "_THREAD", None)
        if thread is not None and thread.is_alive():
            thread.join(2)
        if thread is not None and thread.is_alive():
            raise AssertionError("Worker 线程仍未停止；拒绝宣称已隔离")
        sched = getattr(W, "_SCHED", None)
        if sched is not None:
            try:
                sched.shutdown(wait=False)
            except Exception:
                pass
            W._SCHED = None

    def setUp(self):
        self.td = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.td.cleanup)
        self.db = pathlib.Path(self.td.name) / "jobs.db"
        self.job_db = mock.patch.object(JR, "DB_PATH", self.db)
        self.job_db.start()
        self.addCleanup(self.job_db.stop)
        self.env = mock.patch.dict(os.environ, {
            "PAI_JOB_RUNNER": "on", "PAI_JOB_WORKER": "on", "PAI_DEV_INSECURE": "1"})
        self.env.start()
        self.addCleanup(self.env.stop)
        # 接口测试不启动后台 Worker 轮询；只允许测试内手动单次 run_once。
        self.worker_start = mock.patch.object(webapp.JW, "start_background", return_value=None)
        self.worker_start.start()
        self.addCleanup(self.worker_start.stop)
        # webapp.start() 还会直接启动 UNI.run_reminder_loop；测试中不得启动真实轮询。
        self.reminder_loop_calls = []
        self.reminder_loop_called = threading.Event()
        self.reminder_loop_real = webapp.UNI.run_reminder_loop

        def fake_reminder_loop(*args, **kwargs):
            self.reminder_loop_calls.append(threading.current_thread().name)
            self.reminder_loop_called.set()
            return None

        self.reminder_loop = mock.patch.object(
            webapp.UNI, "run_reminder_loop", side_effect=fake_reminder_loop)
        self.reminder_loop_mock = self.reminder_loop.start()
        self.addCleanup(self.reminder_loop.stop)
        self._quarantine_background()
        self.addCleanup(self._quarantine_background)
        self.httpd, self.thread = webapp.start(
            port=0, db_path=str(pathlib.Path(self.td.name) / "memory.db"), quiet=True)
        self.addCleanup(lambda: webapp.stop(self.httpd, self.thread))
        self.port = self.httpd.server_address[1]
        _, html = self.req("GET", "/chat")
        match = re.search(r'window\.__DSH_NONCE__="([^"]+)"', html)
        self.assertTrue(match, "dev-insecure page should expose test nonce")
        self.nonce = match.group(1)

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

    def test_web_startup_uses_reminder_test_double_only(self):
        self.assertTrue(self.reminder_loop_called.wait(5),
                        "webapp.start 未调用测试替身 run_reminder_loop")
        self.assertGreaterEqual(self.reminder_loop_mock.call_count, 1)
        self.assertIsNot(webapp.UNI.run_reminder_loop, self.reminder_loop_real,
                         "测试期间真实 run_reminder_loop 必须被替身替换")
        self.assertTrue(any(name == "pai-reminders"
                            for name in self.reminder_loop_calls),
                        "webapp.start 的 pai-reminders 线程未命中测试替身")

    def test_job_instruction_reaches_worker_checkpoint(self):
        job = JR.create(
            "API test task", "original prompt",
            action_type="agent_step",
            action_payload={"goal": "核对", "step": "检查"})
        status, raw = self.req(
            "POST", "/api/jobs/%s/instructions" % job["id"],
            {"instruction": "补充：检查日志"}, self.write_headers())
        self.assertEqual(status, 202, raw)
        result = json.loads(raw)
        self.assertEqual(result["job_id"], job["id"])
        self.assertEqual(JR.get(job["id"])["prompt"], "original prompt")
        pending = JR.pending_instructions(job["id"])
        self.assertEqual(pending[0]["payload"]["instruction"], "补充：检查日志")
        JR.approve(job["id"])
        prompts = []
        def fake_complete(prompt):
            prompts.append(prompt)
            return [{"output": "检查完成", "tokens": 4, "cost": 0}]
        with mock.patch.object(W.AIP, "complete", side_effect=fake_complete):
            out = W.run_once(dry_run=False, job_id=job["id"])
        self.assertTrue(out["ok"])
        self.assertTrue(prompts)
        self.assertIn("补充：检查日志", prompts[0],
                      "HTTP 接收的补充指令必须进入该次 agent_step 动作")
        started = [e for e in JR.events(job["id"]) if e["type"] == "action_started"]
        self.assertEqual(len(started), 1)
        self.assertEqual(started[0]["payload"]["instruction_event_seqs"], [pending[0]["seq"]])

    def test_non_agent_step_instruction_is_rejected_without_event(self):
        job = JR.create("noop task", "original prompt")
        status, raw = self.req(
            "POST", "/api/jobs/%s/instructions" % job["id"],
            {"instruction": "不应写入"}, self.write_headers())
        self.assertEqual(status, 400, raw)
        self.assertEqual(JR.pending_instructions(job["id"]), [])
        self.assertFalse(any(e["type"] == "instruction_received" for e in JR.events(job["id"])))

    def test_job_instruction_without_nonce_is_rejected(self):
        job = JR.create("nonce test task")
        status, raw = self.req(
            "POST", "/api/jobs/%s/instructions" % job["id"],
            {"instruction": "不应写入"})
        self.assertEqual(status, 403, raw)
        self.assertEqual(JR.pending_instructions(job["id"]), [])

    def test_runner_disabled_rejects_before_job_lookup_or_write(self):
        job = JR.create("disabled runner task", "original prompt")
        with mock.patch.dict(os.environ, {"PAI_JOB_RUNNER": "off"}):
            with mock.patch.object(JR, "get",
                                   side_effect=AssertionError("must not lookup job")), \
                 mock.patch.object(JR, "add_instruction",
                                   side_effect=AssertionError("must not write instruction")):
                status, raw = self.req(
                    "POST", "/api/jobs/%s/instructions" % job["id"],
                    {"instruction": "不应写入"}, self.write_headers())
        self.assertEqual(status, 503, raw)
        self.assertEqual(JR.pending_instructions(job["id"]), [])
        self.assertFalse(any(e["type"] == "instruction_received"
                             for e in JR.events(job["id"])))

    def test_unknown_job_instruction_returns_404(self):
        status, raw = self.req(
            "POST", "/api/jobs/not-a-real-job/instructions",
            {"instruction": "补充"}, self.write_headers())
        self.assertEqual(status, 404, raw)


if __name__ == "__main__":
    unittest.main()
