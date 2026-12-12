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
from pai import roi as ROI


class JobWorkerTest(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.p = mock.patch.object(J, "DB_PATH", pathlib.Path(self.td.name) / "jobs.db")
        self.p.start()
        self.env = mock.patch.dict(os.environ, {"PAI_JOB_RUNNER": "on", "PAI_JOB_WORKER": "on"})
        self.env.start()
        self.p2 = mock.patch.object(AR, "PATH", pathlib.Path(self.td.name) / "agents.json")
        self.p2.start()
        # ROI 是旁路观测库：测试必须只用临时目录，不写仓库 data/roi.db。
        self.p3 = mock.patch.object(ROI, "DB", pathlib.Path(self.td.name) / "roi.db")
        self.p3.start()

    def tearDown(self):
        self.p3.stop()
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

    def test_metrics_write_failure_after_finish_keeps_done_job_and_plan(self):
        """指标写失败发生在业务完成之后：不得回退作业/计划，也不得重试或报失败。"""
        plan = J.create_plan("指标失败不回退", ["执行"])
        job = J.create("执行", plan_id=plan["id"], step_index=0)
        J.approve(job["id"])
        real_add = J.add_event

        def flaky_add(job_id, typ, payload=None):
            if typ == "metrics":
                raise RuntimeError("模拟 metrics 落库失败")
            return real_add(job_id, typ, payload)

        execute = mock.Mock(return_value={"ok": True, "action": "noop", "message": "无外部动作"})
        with mock.patch.object(W, "_execute", execute), \
                mock.patch.object(J, "add_event", side_effect=flaky_add):
            out = W.run_once(dry_run=False, job_id=job["id"])
        self.assertTrue(out["ok"], out)
        row = J.get(job["id"])
        self.assertEqual(row["status"], "done")
        self.assertEqual(row["attempts"], 0)
        self.assertEqual(execute.call_count, 1, "业务动作只执行一次")
        self.assertEqual(J.get_plan(plan["id"])["status"], "succeeded")
        types = [e["type"] for e in J.events(job["id"])]
        self.assertNotIn("retry", types)
        self.assertNotIn("failed", types)
        self.assertNotIn("metrics", types, "模拟写失败时指标确实缺失")
        # 已完成作业不会再被领取：动作不会因指标失败而重跑。
        self.assertEqual(W.run_once(dry_run=False)["claimed"], 0)
        self.assertEqual(execute.call_count, 1)

    def test_plan_sync_failure_after_completion_does_not_report_failure(self):
        """完成后的 Plan 投影失败只是派生状态滞后，不得把已完成作业报成失败。"""
        plan = J.create_plan("计划投影失败", ["执行"])
        job = J.create("执行", plan_id=plan["id"], step_index=0)
        J.approve(job["id"])
        real_sync = J.sync_plan_state

        def flaky_sync(plan_id, conn=None):
            if conn is None:  # 只有完成后的独立投影会传 conn=None
                raise RuntimeError("模拟计划投影失败")
            return real_sync(plan_id, conn)

        with mock.patch.object(J, "sync_plan_state", side_effect=flaky_sync), \
                mock.patch.object(W, "_execute",
                                  return_value={"ok": True, "action": "noop"}):
            out = W.run_once(dry_run=False, job_id=job["id"])
        self.assertTrue(out["ok"], out)
        self.assertEqual(J.get(job["id"])["status"], "done")
        self.assertEqual(J.get(job["id"])["attempts"], 0)
        self.assertNotEqual(J.get_plan(plan["id"])["status"], "failed")
        types = [e["type"] for e in J.events(job["id"])]
        self.assertNotIn("retry", types)
        self.assertNotIn("failed", types)

    def test_late_failure_notification_cannot_revert_done_job(self):
        plan = J.create_plan("迟到失败不回退", ["执行"])
        job = J.create("执行", plan_id=plan["id"], step_index=0)
        J.approve(job["id"])
        captured = {}

        def fake_execute(data):
            # 只有当前执行能读到令牌；完成时令牌会被释放。
            captured["token"] = J.get(data["id"])["execution_token"]
            return {"ok": True, "action": "noop"}

        with mock.patch.object(W, "_execute", side_effect=fake_execute):
            out = W.run_once(dry_run=False, job_id=job["id"])
        self.assertTrue(out["ok"], out)
        self.assertTrue(captured["token"], "领活必须签发执行令牌")
        before = J.get(job["id"])
        self.assertEqual(before["status"], "done")
        self.assertEqual(J.get_plan(plan["id"])["status"], "succeeded")
        for token in (None, "", captured["token"], "stale-from-old-execution"):
            current = J.fail_or_retry(job["id"], "迟到的失败通知", token=token)
            self.assertEqual(current["status"], "done")
            now = J.get(job["id"])
            self.assertEqual(now["status"], "done")
            self.assertEqual(now["attempts"], before["attempts"])
            self.assertEqual(now["execution_token"], before["execution_token"])
        types = [e["type"] for e in J.events(job["id"])]
        self.assertNotIn("retry", types)
        self.assertEqual(types.count("failed"), 0)
        self.assertEqual(J.get_plan(plan["id"])["status"], "succeeded")

    def test_stale_worker_token_cannot_touch_current_running_execution(self):
        job = J.create("陈旧令牌")
        J.approve(job["id"])
        seen = {}

        def fake_execute(data):
            seen["token"] = J.get(data["id"])["execution_token"]
            self.assertTrue(seen["token"])
            # 旧 worker / 旧执行用错令牌：完成与失败都只能是 no-op，不能抛错。
            stale_finish = J.finish(data["id"], "旧执行完成", token="stale-token")
            self.assertEqual(stale_finish["status"], "running")
            stale_fail = J.fail_or_retry(data["id"], "旧执行失败", token="stale-token")
            self.assertEqual(stale_fail["status"], "running")
            self.assertEqual(J.get(data["id"])["attempts"], 0)
            return {"ok": True, "action": "noop"}

        with mock.patch.object(W, "_execute", side_effect=fake_execute):
            out = W.run_once(dry_run=False, job_id=job["id"])
        self.assertTrue(out["ok"], out)
        self.assertEqual(J.get(job["id"])["status"], "done")
        types = [e["type"] for e in J.events(job["id"])]
        self.assertEqual(types.count("finished"), 1, "只有当前执行的完成事件")
        self.assertNotIn("retry", types)
        # 做完后旧令牌仍然无效。
        self.assertEqual(J.fail_or_retry(
            job["id"], "旧执行又来", token=seen["token"])["status"], "done")


if __name__ == "__main__":
    unittest.main()
