# -*- coding: utf-8 -*-
"""长计划断点恢复验收：独立 SQLite、模拟模型调用，不访问真实用户数据。"""
import importlib
import json
import os
import pathlib
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from pai import job_runner as J
from pai import job_worker as W

class LongPlanRecoveryAcceptanceTest(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = pathlib.Path(self.td.name) / "isolated-jobs.db"
        self.env = mock.patch.dict(os.environ, {"PAI_JOB_RUNNER": "on", "PAI_JOB_WORKER": "on", "PAI_JOB_ROOTS": self.td.name})
        self.env.start()
        self.db_patch = mock.patch.object(J, "DB_PATH", self.db)
        self.db_patch.start()

    def tearDown(self):
        self.db_patch.stop()
        self.env.stop()
        self.td.cleanup()

    def make_plan(self, label):
        plan = J.create_plan(label, ["步骤一", "步骤二", "步骤三"])
        jobs = []
        previous = ""
        for index, step in enumerate(plan["steps"]):
            job = J.create(title=step, prompt=step, action_type="agent_step", action_payload={"goal": label, "step": step}, depends_on=previous, plan_id=plan["id"], step_index=index)
            jobs.append(job)
            previous = job["id"]
        J.update_plan(plan["id"], "running")
        return plan, jobs

    def test_three_steps_survive_worker_restart_and_finish(self):
        plan, jobs = self.make_plan("三步正常恢复")
        J.approve(jobs[0]["id"])
        with mock.patch.object(W.AIP, "complete", return_value=[{"output": "第一步完成", "tokens": 5, "cost": 0}]) as model:
            self.assertTrue(W.run_once(dry_run=False, job_id=jobs[0]["id"])["ok"])
        self.assertEqual(model.call_count, 1)
        self.assertEqual(J.get(jobs[0]["id"])["status"], "done")
        importlib.reload(W)
        self.assertEqual(J.get(jobs[0]["id"])["status"], "done")
        blocked = W.run_once(dry_run=False, job_id=jobs[1]["id"])
        self.assertEqual(blocked["claimed"], 0, "未批准步骤不得执行")
        self.assertEqual(J.get(jobs[0]["id"])["status"], "done")
        J.approve(jobs[1]["id"])
        with mock.patch.object(W.AIP, "complete", return_value=[{"output": "第二步完成", "tokens": 5, "cost": 0}]):
            self.assertTrue(W.run_once(dry_run=False, job_id=jobs[1]["id"])["ok"])
        self.assertEqual(J.get(jobs[0]["id"])["status"], "done", "不得重复执行第一步")
        J.approve(jobs[2]["id"])
        with mock.patch.object(W.AIP, "complete", return_value=[{"output": "第三步完成", "tokens": 5, "cost": 0}]):
            self.assertTrue(W.run_once(dry_run=False, job_id=jobs[2]["id"])["ok"])
        trace = J.trajectory(plan["id"])
        self.assertTrue(trace["ok"])
        self.assertEqual([s["status"] for s in trace["steps"]], ["done", "done", "done"])
        self.assertEqual([s["step_index"] for s in trace["steps"]], [0, 1, 2])
        self.assertEqual(J.get_plan(plan["id"])["status"], "succeeded")
        for job in jobs:
            self.assertIn("finished", [e["type"] for e in J.events(job["id"])])


    def test_real_subprocess_exit_reuses_durable_action_checkpoint(self):
        script = r"""
import json
from pai import job_runner as J
plan = J.create_plan("子进程检查点恢复", ["执行一次"])
job = J.create(
    "执行一次", "持久化动作结果",
    action_type="agent_step",
    action_payload={"goal": "完成", "step": "执行"},
    plan_id=plan["id"], step_index=0)
J.update_plan(plan["id"], "running")
J.approve(job["id"])
J.start(job["id"])
J.save_action_checkpoint(job["id"], {
    "ok": True, "action": "agent_step", "result": "子进程已完成动作",
    "file_proposals": [], "usage": {"tokens": 2, "cost": 0}, "cost": 0,
})
print(json.dumps({"plan_id": plan["id"], "job_id": job["id"]}))
"""
        child_env = dict(os.environ)
        child_env["PAI_JOB_RUNNER"] = "on"
        child_env["PAI_JOBS_DB"] = str(self.db)
        child = subprocess.run(
            [sys.executable, "-c", script],
            cwd=str(J.ROOT), env=child_env,
            capture_output=True, text=True, check=True)
        identity = json.loads(child.stdout.strip().splitlines()[-1])
        plan_id, job_id = identity["plan_id"], identity["job_id"]

        # 子进程已经真实退出；父进程只通过同一个 SQLite 文件恢复。
        self.assertEqual(J.get(job_id)["status"], "running")
        recovered = J.recover_interrupted_plan(
            plan_id, worker_stopped=True, side_effects_checked=True)
        self.assertEqual(recovered["resumed"], 1)
        self.assertFalse(J.get(job_id)["approved"])
        J.approve(job_id)

        with mock.patch.object(W.AIP, "complete") as model:
            result = W.run_once(dry_run=False, job_id=job_id)
        self.assertTrue(result["ok"])
        self.assertEqual(model.call_count, 0,
                         "真实子进程退出后，持久化检查点必须阻止动作再次执行")
        self.assertEqual(J.get(job_id)["status"], "done")
        self.assertIn("action_checkpoint_reused",
                      [event["type"] for event in J.events(job_id)])

    def test_interrupted_running_step_requires_operator_recovery_and_reapproval(self):
        plan, jobs = self.make_plan("进程中断恢复")
        J.approve(jobs[0]["id"])
        with mock.patch.object(W.AIP, "complete", return_value=[{"output": "第一步完成", "tokens": 5, "cost": 0}]):
            self.assertTrue(W.run_once(dry_run=False, job_id=jobs[0]["id"])["ok"])
        self.assertEqual(J.get(jobs[0]["id"])["status"], "done")

        # 模拟 Worker 已领取第二步并写入 running，随后进程直接退出。
        J.approve(jobs[1]["id"])
        J.start(jobs[1]["id"])
        importlib.reload(W)

        # 普通轮询不能擅自重领 running，也不能跳过恢复审批。
        blocked = W.run_once(dry_run=False, job_id=jobs[1]["id"])
        self.assertEqual(blocked["claimed"], 0)
        self.assertEqual(J.get(jobs[1]["id"])["status"], "running")
        with self.assertRaises(ValueError):
            J.recover_interrupted_plan(plan["id"], side_effects_checked=True)
        with self.assertRaises(ValueError):
            J.recover_interrupted_plan(plan["id"], worker_stopped=True)

        recovered = J.recover_interrupted_plan(
            plan["id"], worker_stopped=True, side_effects_checked=True)
        self.assertEqual(recovered["resumed"], 1)
        self.assertEqual(recovered["job_ids"], [jobs[1]["id"]])
        self.assertEqual(J.get(jobs[1]["id"])["status"], "pending")
        self.assertFalse(J.get(jobs[1]["id"])["approved"])
        self.assertEqual(J.get(jobs[0]["id"])["status"], "done",
                         "恢复不得重置或重放已完成的第一步")

        # 未重新批准不能执行；重新批准后才可继续。
        self.assertEqual(W.run_once(dry_run=False, job_id=jobs[1]["id"])["claimed"], 0)
        J.approve(jobs[1]["id"])
        with mock.patch.object(W.AIP, "complete", return_value=[{"output": "第二步恢复完成", "tokens": 5, "cost": 0}]) as model:
            self.assertTrue(W.run_once(dry_run=False, job_id=jobs[1]["id"])["ok"])
        self.assertEqual(model.call_count, 1)
        self.assertEqual(J.get(jobs[0]["id"])["status"], "done")
        self.assertIn("interrupted_recovered",
                      [e["type"] for e in J.events(jobs[1]["id"])])

        J.approve(jobs[2]["id"])
        with mock.patch.object(W.AIP, "complete", return_value=[{"output": "第三步完成", "tokens": 5, "cost": 0}]):
            self.assertTrue(W.run_once(dry_run=False, job_id=jobs[2]["id"])["ok"])
        self.assertEqual(J.get_plan(plan["id"])["status"], "succeeded")
        trace = J.trajectory(plan["id"])
        self.assertEqual([s["status"] for s in trace["steps"]], ["done", "done", "done"])

    def test_corrupt_checkpoint_rejects_whole_recovery_without_mutation(self):
        plan, jobs = self.make_plan("损坏检查点恢复")
        job = jobs[0]
        J.approve(job["id"])
        J.start(job["id"])
        J.save_action_checkpoint(job["id"], {"ok": True, "result": "安全结果"})
        with sqlite3.connect(self.db) as c:
            row = c.execute(
                "SELECT seq,payload FROM job_events WHERE job_id=? AND type='action_checkpoint'",
                (job["id"],)).fetchone()
            payload = json.loads(row[1])
            payload["output"]["result"] = "被篡改结果"
            c.execute("UPDATE job_events SET payload=? WHERE seq=?",
                      (json.dumps(payload, ensure_ascii=False), row[0]))
        before_plan = J.get_plan(plan["id"])["status"]
        before_job = J.get(job["id"])
        before_events = [(e["seq"], e["type"]) for e in J.events(job["id"])]
        with self.assertRaisesRegex(ValueError, "检查点损坏|恢复拒绝"):
            J.recover_interrupted_plan(
                plan["id"], worker_stopped=True, side_effects_checked=True)
        after_job = J.get(job["id"])
        self.assertEqual(after_job["status"], "running")
        self.assertEqual(after_job["approved"], before_job["approved"])
        self.assertEqual(J.get_plan(plan["id"])["status"], before_plan)
        self.assertEqual([(e["seq"], e["type"]) for e in J.events(job["id"])],
                         before_events)
        self.assertNotIn("interrupted_recovered",
                         [e["type"] for e in J.events(job["id"])])

    def test_recover_running_job_uses_aggregate_failed_plan(self):
        plan, jobs = self.make_plan("混合状态恢复聚合")
        expired = J.create(
            "过期步骤", "已过期", action_type="agent_step",
            action_payload={"goal": "混合状态", "step": "过期"},
            plan_id=plan["id"], step_index=3)
        with sqlite3.connect(self.db) as c:
            c.execute("UPDATE jobs SET status='done' WHERE id=?", (jobs[0]["id"],))
            c.execute("UPDATE jobs SET status='failed', error='old failure' WHERE id=?",
                      (jobs[1]["id"],))
            c.execute(
                "UPDATE jobs SET status='running', approved=1, approved_by='old-approver' "
                "WHERE id=?", (jobs[2]["id"],))
            c.execute("UPDATE jobs SET status='expired', error='old expiry' WHERE id=?",
                      (expired["id"],))
            c.execute("UPDATE plans SET status='running' WHERE id=?", (plan["id"],))
        recovered = J.recover_interrupted_plan(
            plan["id"], worker_stopped=True, side_effects_checked=True)
        self.assertEqual(recovered["resumed"], 1)
        self.assertEqual(recovered["job_ids"], [jobs[2]["id"]])
        self.assertEqual(recovered["plan"]["status"], "failed")
        self.assertEqual(J.get_plan(plan["id"])["status"], "failed")
        self.assertEqual(J.get(jobs[0]["id"])["status"], "done")
        self.assertEqual(J.get(jobs[1]["id"])["status"], "failed")
        self.assertEqual(J.get(jobs[1]["id"])["error"], "old failure")
        self.assertEqual(J.get(expired["id"])["status"], "expired")
        self.assertEqual(J.get(expired["id"])["error"], "old expiry")
        recovered_job = J.get(jobs[2]["id"])
        self.assertEqual(recovered_job["status"], "pending")
        self.assertFalse(recovered_job["approved"])
        self.assertEqual(recovered_job["approved_by"], "")

    def test_second_step_failure_retries_then_requires_reapproval(self):
        plan, jobs = self.make_plan("第二步失败恢复")
        J.approve(jobs[0]["id"])
        with mock.patch.object(W.AIP, "complete", return_value=[{"output": "第一步完成", "tokens": 5, "cost": 0}]):
            self.assertTrue(W.run_once(dry_run=False, job_id=jobs[0]["id"])["ok"])
        J.approve(jobs[1]["id"])
        for attempt in range(3):
            with mock.patch.object(W.AIP, "complete", side_effect=RuntimeError("模拟第二步失败")):
                self.assertFalse(W.run_once(dry_run=False, job_id=jobs[1]["id"])["ok"])
            self.assertEqual(J.get(jobs[1]["id"])["attempts"], attempt + 1)
        self.assertEqual(J.get(jobs[1]["id"])["status"], "failed")
        self.assertEqual(J.get_plan(plan["id"])["status"], "failed")
        self.assertEqual(J.get(jobs[0]["id"])["status"], "done")
        resumed = J.resume_plan(plan["id"])
        self.assertEqual(resumed["resumed"], 2, "失败步骤及其被阻断的下游步骤都应恢复为待审批")
        step2 = J.get(jobs[1]["id"])
        self.assertEqual(step2["status"], "pending")
        self.assertFalse(step2["approved"])
        self.assertEqual(step2["attempts"], 0)
        self.assertEqual(J.get(jobs[0]["id"])["status"], "done")
        self.assertEqual(W.run_once(dry_run=False, job_id=jobs[1]["id"])["claimed"], 0)
        J.approve(jobs[1]["id"])
        with mock.patch.object(W.AIP, "complete", return_value=[{"output": "第二步恢复完成", "tokens": 5, "cost": 0}]):
            self.assertTrue(W.run_once(dry_run=False, job_id=jobs[1]["id"])["ok"])
        J.approve(jobs[2]["id"])
        with mock.patch.object(W.AIP, "complete", return_value=[{"output": "第三步完成", "tokens": 5, "cost": 0}]):
            self.assertTrue(W.run_once(dry_run=False, job_id=jobs[2]["id"])["ok"])
        self.assertEqual(J.get_plan(plan["id"])["status"], "succeeded")
        self.assertEqual(J.get(jobs[0]["id"])["attempts"], 0)
        event_types = [e["type"] for e in J.events(jobs[1]["id"])]
        self.assertIn("retry", event_types)
        self.assertIn("failed", event_types)
        self.assertIn("resumed_by_user", event_types)
        self.assertIn("finished", event_types)

    def test_plan_state_tracks_waiting_and_expiry(self):
        plan, jobs = self.make_plan("等待与过期")
        J.start(jobs[0]["id"])
        J.wait(jobs[0]["id"], "等待人工回答")
        self.assertEqual(J.get_plan(plan["id"])["status"], "waiting")
        with sqlite3.connect(self.db) as c:
            c.execute(
                "UPDATE jobs SET expires_at='2000-01-01T00:00:00+08:00' WHERE id=?",
                (jobs[0]["id"],),
            )
        self.assertGreaterEqual(J.expire(), 1)
        self.assertEqual(J.get(jobs[0]["id"])["status"], "expired")
        self.assertEqual(J.get_plan(plan["id"])["status"], "failed")

if __name__ == "__main__":
    unittest.main()
