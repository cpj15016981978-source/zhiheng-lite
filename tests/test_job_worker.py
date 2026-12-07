# -*- coding: utf-8 -*-
"""job_worker：dry-run 只领 pending、只写计划，不碰外部。"""
import importlib
import os
import pathlib
import tempfile
import unittest
from unittest import mock

from pai import job_runner as J
from pai import agent_registry as AR
from pai import job_worker as W


class JobWorkerTest(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.p = mock.patch.object(J, "DB_PATH", pathlib.Path(self.td.name) / "jobs.db")
        self.p.start()
        self.env = mock.patch.dict(os.environ, {"PAI_JOB_RUNNER": "on", "PAI_JOB_WORKER": "on"})
        self.env.start()
        self.p2 = mock.patch.object(AR, "PATH", pathlib.Path(self.td.name) / "agents.json")
        self.p2.start()

    def tearDown(self):
        self.env.stop()
        self.p2.stop()
        self.p.stop()
        self.td.cleanup()

    def test_dry_run_does_not_finish_or_approve(self):
        job = J.create("整理台账", "把未排产单整理一下", agent="codex", cwd="D:/tmp")
        out = W.run_once(dry_run=True)
        self.assertTrue(out["ok"])
        self.assertEqual(out["claimed"], 1)
        self.assertEqual(out["mode"], "dry-run")
        row = J.get(job["id"])
        self.assertEqual(row["status"], "pending")
        self.assertFalse(row["approved"])
        self.assertIn("不写工作目录", out["plan"]["would_not"])
        types = [e["type"] for e in J.events(job["id"])]
        self.assertIn("dry_run", types)
        self.assertNotIn("claimed", types)

    def test_dependency_chain(self):
        a = J.create("第一步")
        b = J.create("第二步", depends_on=a["id"])
        J.approve(a["id"]); J.approve(b["id"])
        self.assertEqual(W.run_once(dry_run=False)["job_id"], a["id"])
        self.assertEqual(J.get(b["id"])["status"], "pending")
        self.assertEqual(W.run_once(dry_run=False)["job_id"], b["id"])
        self.assertIn("upstream", J.get(b["id"])["result"])

    def test_claim_syncs_plan_before_action(self):
        plan = J.create_plan("等待计划", ["等待", "执行"])
        waiting = J.create("等待", plan_id=plan["id"], step_index=0)
        runnable = J.create("执行", plan_id=plan["id"], step_index=1)
        J.wait(waiting["id"], "等待人工回答")
        J.approve(runnable["id"])
        seen = []

        def fake_execute(job):
            seen.append(J.get_plan(plan["id"])["status"])
            return {"ok": True, "result": "done"}

        with mock.patch.object(W, "_execute", side_effect=fake_execute):
            out = W.run_once(dry_run=False, job_id=runnable["id"])
        self.assertTrue(out["ok"])
        self.assertEqual(seen, ["running"])

    def test_dry_run_and_claim_rollback_do_not_change_plan(self):
        plan = J.create_plan("等待计划", ["等待", "执行"])
        waiting = J.create("等待", plan_id=plan["id"], step_index=0)
        runnable = J.create("执行", plan_id=plan["id"], step_index=1)
        J.wait(waiting["id"], "等待人工回答")
        J.approve(runnable["id"])
        before = J.get_plan(plan["id"])["status"]
        W.run_once(dry_run=True, job_id=runnable["id"])
        self.assertEqual(J.get_plan(plan["id"])["status"], before)
        with mock.patch.object(J, "sync_plan_state", side_effect=RuntimeError("sync down")):
            with self.assertRaises(RuntimeError):
                W.run_once(dry_run=False, job_id=runnable["id"])
        self.assertEqual(J.get(runnable["id"])["status"], "pending")
        self.assertEqual(J.get_plan(plan["id"])["status"], before)

    def test_no_pending_is_clean(self):
        out = W.run_once(dry_run=True)
        self.assertEqual(out["claimed"], 0)

    def test_worker_disabled_refuses(self):
        J.create("x")
        with mock.patch.dict(os.environ, {"PAI_JOB_WORKER": "off"}):
            with self.assertRaises(RuntimeError):
                W.run_once(dry_run=True)

    def test_real_execute_requires_approval(self):
        job = J.create("x")
        self.assertEqual(W.run_once(dry_run=False)["claimed"], 0)
        J.approve(job["id"])
        out = W.run_once(dry_run=False)
        self.assertTrue(out["ok"])
        self.assertEqual(J.get(job["id"])["status"], "done")

    def test_allowlisted_read_text(self):
        job = J.create("读文件", action_type="read_text",
                       action_payload={"path": str(pathlib.Path(__file__).resolve())})
        J.approve(job["id"], "Boss")
        out = W.run_once(dry_run=False)
        self.assertTrue(out["ok"])
        self.assertEqual(out["result"]["action"], "read_text")
        self.assertIn("job_worker", J.get(job["id"])["result"])

    def test_path_outside_root_rejected(self):
        job = J.create("越界", action_type="read_text",
                       action_payload={"path": r"C:\Windows\win.ini"})
        J.approve(job["id"], "Boss")
        for _ in range(3):
            out = W.run_once(dry_run=False)
            self.assertFalse(out["ok"])
        self.assertEqual(J.get(job["id"])["status"], "failed")
        self.assertEqual(J.get(job["id"])["attempts"], 3)

    def test_revoked_agent_cannot_claim(self):
        a = AR.register("runner", "Boss", ["job:create", "job:claim"])
        job = J.create("x", agent_id=a["id"])
        J.approve(job["id"])
        AR.revoke(a["id"])
        out = W.run_once(dry_run=False)
        self.assertFalse(out["ok"])
        self.assertIn("agent", out["error"])

    def test_agent_step_consumes_supplementary_instructions_at_checkpoint(self):
        job = J.create("执行步骤", "原始任务", action_type="agent_step",
                       action_payload={"goal": "完成任务", "step": "第一步"})
        J.add_instruction(job["id"], "优先核对日志", by="Boss")
        prompts = []
        def fake_complete(prompt):
            prompts.append(prompt)
            return [{"output": "步骤结果", "tokens": 12, "cost": 0}]
        J.approve(job["id"])
        with mock.patch.object(W.AIP, "complete", side_effect=fake_complete):
            out = W.run_once(dry_run=False, job_id=job["id"])
        self.assertTrue(out["ok"])
        self.assertIn("优先核对日志", prompts[0])
        self.assertEqual(J.pending_instructions(job["id"]), [])
        consumed = [e for e in J.events(job["id"]) if e["type"] == "instruction_consumed"]
        self.assertEqual(len(consumed), 1)
        self.assertEqual(consumed[0]["payload"]["count"], 1)

    def test_unknown_action_rejected_at_create(self):
        with self.assertRaises(ValueError):
            J.create("坏动作", action_type="shell")



    def test_checkpoint_retry_does_not_repeat_completed_model_action(self):
        job = J.create(
            "可恢复步骤", "生成报告",
            action_type="agent_step",
            action_payload={"goal": "完成报告", "step": "整理结果", "verify": {"exit_code": 0}})
        J.approve(job["id"])
        model = mock.Mock(return_value=[{"output": "步骤结果", "tokens": 8, "cost": 0}])
        verification = mock.Mock(side_effect=[
            {"ok": False, "checks": [{"check": "temporary", "ok": False}]},
            {"ok": True, "checks": [{"check": "temporary", "ok": True}]},
        ])
        with mock.patch.object(W.AIP, "complete", model), mock.patch.object(W.VF, "verify", verification):
            first = W.run_once(dry_run=False, job_id=job["id"])
            self.assertFalse(first["ok"])
            self.assertEqual(J.get(job["id"])["status"], "pending")
            self.assertIsNotNone(J.action_checkpoint(job["id"]))
            # 模拟 Worker 进程重启：重新导入模块后只能从持久化检查点恢复。
            importlib.reload(W)
            second = W.run_once(dry_run=False, job_id=job["id"])
        self.assertTrue(second["ok"])
        self.assertEqual(model.call_count, 1, "已有动作检查点时只能继续验证和收尾")
        self.assertEqual(J.get(job["id"])["status"], "done")
        self.assertIn("action_checkpoint_reused", [e["type"] for e in J.events(job["id"])])

    def test_empty_custom_verify_cannot_complete(self):
        job = J.create(
            "空自定义验收不能完成", "输出报告",
            action_type="agent_step",
            action_payload={"goal": "完成任务", "step": "输出结果",
                            "verify": {"unknown_rule": True}})
        J.approve(job["id"])
        with mock.patch.object(W.AIP, "complete",
                               return_value=[{"output": "结果", "tokens": 5, "cost": 0}]):
            out = W.run_once(dry_run=False, job_id=job["id"])
        self.assertFalse(out["ok"])
        self.assertNotEqual(J.get(job["id"])["status"], "done")

    def test_false_action_result_never_becomes_done_without_custom_verify(self):
        job = J.create(
            "空结果不能完成", "输出报告",
            action_type="agent_step",
            action_payload={"goal": "完成任务", "step": "输出结果"})
        J.approve(job["id"])
        with mock.patch.object(W.AIP, "complete",
                               return_value=[{"output": "", "tokens": 0, "cost": 0}]):
            out = W.run_once(dry_run=False, job_id=job["id"])
        self.assertFalse(out["ok"])
        self.assertNotEqual(J.get(job["id"])["status"], "done")
        self.assertIsNone(J.action_checkpoint(job["id"]))


    def test_file_proposal_persistence_error_prevents_success(self):
        job = J.create(
            "文件提案冲突", "生成报告",
            action_type="agent_step",
            action_payload={"goal": "完成报告", "step": "输出文件"})
        J.approve(job["id"])
        output = "[写文件: report.md]\n第一版\n[/写文件]"
        with mock.patch.object(
            W.AIP, "complete",
            return_value=[{"output": output, "tokens": 8, "cost": 0}],
        ), mock.patch.object(
            J, "create_file_proposal",
            side_effect=RuntimeError("模拟提案持久化失败"),
        ):
            first = W.run_once(dry_run=False, job_id=job["id"])
        self.assertFalse(first["ok"])
        self.assertNotEqual(J.get(job["id"])["status"], "done")
        self.assertIsNone(J.action_checkpoint(job["id"]))


    def test_corrupt_checkpoint_prevents_worker_replay(self):
        job = J.create(
            "损坏检查点", "执行步骤",
            action_type="agent_step",
            action_payload={"goal": "完成", "step": "执行"})
        J.approve(job["id"])
        J.start(job["id"])
        J.save_action_checkpoint(job["id"], {
            "ok": True, "action": "agent_step", "result": "已完成动作",
            "file_proposals": [], "usage": {"tokens": 1, "cost": 0}, "cost": 0,
        })
        import json
        import sqlite3
        with sqlite3.connect(J.DB_PATH) as c:
            row = c.execute(
                "SELECT seq,payload FROM job_events WHERE job_id=? AND type='action_checkpoint'",
                (job["id"],)).fetchone()
            payload = json.loads(row[1])
            payload["output"]["result"] = "篡改"
            c.execute("UPDATE job_events SET payload=? WHERE seq=?",
                      (json.dumps(payload, ensure_ascii=False), row[0]))
            c.execute("UPDATE jobs SET status='pending',approved=1 WHERE id=?", (job["id"],))
        with mock.patch.object(W.AIP, "complete") as model:
            out = W.run_once(dry_run=False, job_id=job["id"])
        self.assertFalse(out["ok"])
        self.assertEqual(model.call_count, 0, "检查点损坏时不能重新调用模型")
        self.assertNotEqual(J.get(job["id"])["status"], "done")

    def test_file_proposal_retry_is_deduplicated_for_same_job(self):
        job = J.create(
            "生成提案", "写文件",
            action_type="agent_step",
            action_payload={"goal": "生成文件", "step": "输出报告"},
            plan_id="plan-test", step_index=2)
        output = "[写文件: report.md]\n报告正文\n[/写文件]"
        with mock.patch.object(W.AIP, "complete", return_value=[
            {"output": output, "tokens": 4, "cost": 0}
        ]) as model:
            first = W._execute(job)
            second = W._execute(job)
        self.assertEqual(model.call_count, 2, "模拟模型动作重试")
        self.assertEqual(len(J.list_file_proposals()), 1)
        self.assertFalse(first["file_proposals"][0]["deduplicated"])
        self.assertTrue(second["file_proposals"][0]["deduplicated"])

if __name__ == "__main__":
    unittest.main()
