"""Synthetic regressions for Claim, Pause/Resume, and stale action results."""
from contextlib import closing
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from pai import job_runner as J, job_worker as W


class AuditJobFencingTest(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(J, "DB_PATH", Path(tmp) / "jobs.db"))
        self.enterContext(patch.dict(os.environ, {"PAI_JOB_RUNNER": "on", "PAI_JOB_WORKER": "on"}))
        self.enterContext(patch.object(W, "_record_completion_metrics"))

    def job(self, **kw):
        job = J.create("临时作业", **kw)
        J.approve(job["id"])
        return job["id"]

    def test_pause_resume_during_work_cannot_commit_or_report_success(self):
        jid = self.job(action_type="agent_step")
        J.add_instruction(jid, "临时指令")

        def paused(job):
            J.wait(jid)
            J.resume(jid)
            return {"ok": True, "result": "陈旧回包"}

        with patch.object(W, "_execute", side_effect=paused):
            out = W.run_once(False, jid)
        self.assertFalse(out["ok"])
        self.assertEqual(J.get(jid)["status"], "running")
        self.assertIsNone(J.action_checkpoint(jid))
        self.assertEqual(len(J.pending_instructions(jid)), 1)
        self.assertFalse({"verified", "finished", "instruction_consumed"} &
                         {e["type"] for e in J.events(jid)})
        W._record_completion_metrics.assert_not_called()

    def test_expired_and_invalid_rows_do_not_block_valid_queue(self):
        invalid, expired, future = self.job(), self.job(), self.job()
        with closing(J._conn()) as c, c:
            c.executemany("UPDATE jobs SET expires_at=?, created_at=? WHERE id=?", [
                ("2026-02-30T01:00:00+00:00", "2025-01-01", invalid),
                ("2026-01-01T10:00:00+08:00", "2025-01-02", expired),
                ("2026-01-01T00:00:00-08:00", "2025-01-03", future),
            ])
        with patch.object(J, "_now", return_value="2026-01-01T05:00:00+00:00"), \
                patch.object(W, "_execute", return_value={"ok": True}) as execute:
            out = W.run_once(False)
        self.assertEqual(out["job_id"], future)
        self.assertEqual(execute.call_count, 1)
        self.assertEqual(J.get(future)["status"], "done")
        for jid in (invalid, expired):
            self.assertEqual(J.get(jid)["status"], "expired")
            self.assertEqual(sum(e["type"] == "expired" for e in J.events(jid)), 1)

    def test_direct_claim_never_accepts_at_cutoff(self):
        jid = self.job()
        with closing(J._conn()) as c, c, patch.object(J, "_now", return_value="2026-01-01T05:00:00+00:00"):
            c.execute("UPDATE jobs SET expires_at=? WHERE id=?", ("2026-01-01T13:00:00+08:00", jid))
            self.assertEqual(J._claim_running(c, jid), "")

    def test_current_worker_can_reuse_checkpoint_across_retry(self):
        jid = self.job(action_payload={"verify": {"exit_code": 0}})
        with patch.object(W, "_execute", return_value={"ok": True}) as execute, \
                patch.object(W.VF, "verify", side_effect=[
                    {"ok": False, "checks": []}, {"ok": True, "checks": []},
                ]):
            self.assertFalse(W.run_once(False, jid)["ok"])
            self.assertEqual(J.get(jid)["status"], "pending")
            self.assertTrue(W.run_once(False, jid)["ok"])
        self.assertEqual(execute.call_count, 1)
        self.assertEqual(J.get(jid)["status"], "done")
        self.assertIn("action_checkpoint_reused", [e["type"] for e in J.events(jid)])

    def test_lost_finish_race_cannot_report_other_worker_result_as_own(self):
        jid = self.job()
        original = J.finish

        def swapped(job_id, result, **kw):
            # 手动已完成；当前 Worker 的 CAS 必须拒绝，不得声称自己已提交成功。
            original(job_id, "人工收尾")
            return original(job_id, result, **kw)

        with patch.object(W, "_execute", return_value={"ok": True}), \
                patch.object(J, "finish", side_effect=swapped):
            outcome = W.run_once(False, jid)
        self.assertFalse(outcome["ok"])
        self.assertTrue(outcome["superseded"])
        self.assertEqual(J.get(jid)["result"], "人工收尾")
        W._record_completion_metrics.assert_not_called()

    def test_stale_action_and_proposal_are_denied_before_any_write(self):
        jid = self.job(action_type="agent_step")
        with closing(J._conn()) as c, c:
            token = J._claim_running(c, jid)
        J.wait(jid)
        J.resume(jid)
        with self.assertRaises(J.ExecutionSuperseded):
            J.begin_action(jid, token=token)
        with self.assertRaises(J.ExecutionSuperseded):
            J.create_file_proposal("sample.md", "synthetic", job_id=jid, token=token)
        self.assertNotIn("action_started", [e["type"] for e in J.events(jid)])
        self.assertFalse(J.list_file_proposals())
