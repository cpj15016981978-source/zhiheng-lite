# -*- coding: utf-8 -*-
"""Core conversation/task integration tests; no App-specific API surface."""
import http.client
import json
import os
import pathlib
import re
import tempfile
import threading
import time
import unittest
from unittest import mock

import webapp
from pai import job_runner as JR
from pai import job_worker as W
from pai import paths as PATHS
from pai import exec_guard as EG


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
        self.data_dir = mock.patch.object(PATHS, "DATA_DIR", pathlib.Path(self.td.name))
        self.data_dir.start()
        self.addCleanup(self.data_dir.stop)
        self.env = mock.patch.dict(os.environ, {
            "PAI_JOB_RUNNER": "on", "PAI_JOB_WORKER": "on", "PAI_DEV_INSECURE": "1"})
        self.env.start()
        self.addCleanup(self.env.stop)
        # 测试不启动真实后台投影；聚焦测试显式调用 project_instruction_audits。
        self.audit_start = mock.patch.object(JR, "start_audit_projection", return_value=False)
        self.audit_start.start()
        self.addCleanup(self.audit_start.stop)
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
        # 最后注册，LIFO 先停 HTTP + 投影线程，再撤替身/还原路径/清临时目录。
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

    def test_instruction_idempotency_audit_projection_and_readonly_audit_get(self):
        job = JR.create(
            "键与投影", "original", action_type="agent_step",
            action_payload={"goal": "核对", "step": "检查"})
        headers = dict(self.write_headers(), **{"Idempotency-Key": "http-key"})
        status, raw = self.req(
            "POST", "/api/jobs/%s/instructions" % job["id"],
            {"instruction": "补充：投影"}, headers)
        self.assertEqual(status, 202, raw)
        first = json.loads(raw)
        self.assertEqual(first["request_id"], "http-key")
        self.assertFalse(first["idempotent_replay"])

        # GET 只读：不触发补记，但能看见 pending。
        with mock.patch.object(JR, "project_instruction_audits",
                               side_effect=AssertionError("GET must not drain")):
            status, raw = self.req("GET", "/api/audit")
        self.assertEqual(status, 200, raw)
        audit_view = json.loads(raw)
        self.assertIn("audit_ref", audit_view["projection_pending"][0])
        self.assertEqual([a for a in EG.audit_recent(100)
                          if a.get("action") == "job_instruction"], [])

        # 同键同内容 replay，事件仍一条。
        status, raw = self.req(
            "POST", "/api/jobs/%s/instructions" % job["id"],
            {"instruction": "补充：投影"}, headers)
        self.assertEqual(status, 202, raw)
        self.assertTrue(json.loads(raw)["idempotent_replay"])
        # 同键异内容 409，不新增事件。
        status, raw = self.req(
            "POST", "/api/jobs/%s/instructions" % job["id"],
            {"instruction": "补充：不同"}, headers)
        self.assertEqual(status, 409, raw)
        self.assertEqual(json.loads(raw)["error_code"], "IDEMPOTENCY_CONFLICT")
        events = [e for e in JR.events(job["id"])
                  if e["type"] == "instruction_received"]
        self.assertEqual(len(events), 1)

        # 显式补记后才在 audit.db 出现，pending 清空。
        self.assertEqual(JR.project_instruction_audits(), 1)
        status, raw = self.req("GET", "/api/audit")
        audit_view = json.loads(raw)
        self.assertEqual(audit_view["projection_pending"], [])
        self.assertEqual(len([a for a in audit_view["items"]
                              if a.get("action") == "job_instruction"]), 1)

    def test_background_projection_start_failure_keeps_202(self):
        job = JR.create("补记启动失败", "original", action_type="agent_step",
                        action_payload={"goal": "核对", "step": "检查"})
        self.audit_start.stop()
        try:
            with mock.patch.object(
                    JR, "wake_audit_projection",
                    side_effect=RuntimeError("wake failed")):
                status, raw = self.req(
                    "POST", "/api/jobs/%s/instructions" % job["id"],
                    {"instruction": "仍是已收"}, self.write_headers())
        finally:
            self.audit_start.start()
        self.assertEqual(status, 202, raw)
        self.assertFalse(json.loads(raw)["idempotent_replay"])
        pending = JR.audit_projection_status()["pending"]
        self.assertEqual(len(pending), 1)
        self.assertEqual(JR.project_instruction_audits(), 1)
        self.assertEqual(len([a for a in EG.audit_recent(100)
                              if a.get("action") == "job_instruction"]), 1)

    def test_inflight_post_after_shutdown_does_not_restart_worker(self):
        job = JR.create("关停竞态", "original", action_type="agent_step",
                        action_payload={"goal": "核对", "step": "检查"})
        real_wake = JR.wake_audit_projection
        reached, release = threading.Event(), threading.Event()
        result = {}

        def blocked_wake():
            reached.set()
            release.wait(5)
            return real_wake()

        def post_body():
            result["status"], result["raw"] = self.req(
                "POST", "/api/jobs/%s/instructions" % job["id"],
                {"instruction": "关停前刚提交"}, self.write_headers())

        with mock.patch.object(JR, "wake_audit_projection",
                               side_effect=blocked_wake):
            t = threading.Thread(target=post_body)
            t.start()
            self.assertTrue(reached.wait(5), "POST did not reach wake point")
            # 此刻收件事务已提交，模拟服务关停，再放行唤醒。
            JR.stop_audit_projection()
            release.set()
            t.join(5)
        self.assertFalse(t.is_alive())
        self.assertEqual(result.get("status"), 202, result.get("raw"))
        self.assertEqual(len(JR.audit_projection_status()["pending"]), 1)
        self.assertFalse(JR.wake_audit_projection(),
                         "shutdown must not restart projection worker")

        # 只有下一次显式服务启动才重新开放并补记。
        self.audit_start.stop()
        self.assertTrue(JR.start_audit_projection(limit=2, interval=0.05))
        deadline = time.time() + 8
        while time.time() < deadline:
            if JR.audit_projection_status()["pending"] == []:
                break
            time.sleep(0.05)
        JR.stop_audit_projection()
        self.assertEqual(JR.audit_projection_status()["pending"], [])
        self.assertEqual(len([a for a in EG.audit_recent(100)
                              if a.get("action") == "job_instruction"]), 1)

    def test_instruction_unknown_and_not_accepted_responses(self):
        job = JR.create("错误语义", "original", action_type="agent_step",
                        action_payload={"goal": "核对", "step": "检查"})
        headers = self.write_headers()
        with mock.patch.object(
                JR, "add_instruction",
                side_effect=JR.InstructionAcceptanceUnknown("commit unknown")):
            status, raw = self.req(
                "POST", "/api/jobs/%s/instructions" % job["id"],
                {"instruction": "不明"}, headers)
        self.assertEqual(status, 500, raw)
        body = json.loads(raw)
        self.assertEqual(body["accepted"], "unknown")
        self.assertFalse(body["retryable"])
        self.assertIsNone(body["request_id"])
        headers = dict(self.write_headers(), **{"Idempotency-Key": "err-key"})
        with mock.patch.object(
                JR, "add_instruction",
                side_effect=JR.InstructionNotAccepted("tx failed")):
            status, raw = self.req(
                "POST", "/api/jobs/%s/instructions" % job["id"],
                {"instruction": "未收"}, headers)
        self.assertEqual(status, 503, raw)
        self.assertFalse(json.loads(raw)["accepted"])
        self.assertTrue(json.loads(raw)["retryable"])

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
