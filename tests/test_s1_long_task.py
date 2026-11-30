# -*- coding: utf-8 -*-
"""S1 / L1 / 对应产品升级路线 P1：长任务检查点与重启恢复。

验收：三步任务完成第一步后模拟进程中断，重新读取同一 DB，
从第二步继续，第一步不重复执行，最终 plan 状态为 succeeded。
"""
import os
import pathlib
import tempfile
import unittest
from unittest import mock

from pai import job_runner as JR
from pai import unified as U


class S1CheckpointResumeTest(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        root = pathlib.Path(self.td.name)
        self.a = root / "a.txt"
        self.b = root / "b.txt"
        self.c = root / "c.txt"
        self.a.write_text("A content", encoding="utf-8")
        self.b.write_text("B content", encoding="utf-8")
        self.c.write_text("C content", encoding="utf-8")
        self.db = root / "jobs.db"
        self.p = mock.patch.object(JR, "DB_PATH", self.db)
        self.p.start()
        self.env = mock.patch.dict(os.environ, {
            "PAI_JOB_RUNNER": "on", "PAI_JOB_WORKER": "on",
            "PAI_JOB_ROOTS": str(root),
        })
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.p.stop()
        self.td.cleanup()

    def test_three_steps_survive_restart_without_repeating_step_one(self):
        plan = U.coordinator_start("S1 三步验收", [
            "读取 %s" % self.a, "读取 %s" % self.b, "读取 %s" % self.c])
        pid = plan["id"]
        first, second, third = plan["jobs"]

        one = U.coordinator_step(pid)
        self.assertEqual("running", one["plan"]["status"])
        first_row = JR.get(first)
        self.assertEqual("done", first_row["status"])
        first_events = len(JR.events(first))
        first_result = first_row["result"]

        # 模拟进程重启：只保留 DB，重新从同一 path 读取；不走内存状态。
        restarted = U.coordinator_status(pid)
        self.assertEqual("running", restarted["plan"]["status"])
        self.assertEqual("done", next(j for j in restarted["jobs"] if j["id"] == first)["status"])

        two = U.coordinator_step(pid)
        self.assertEqual("running", two["plan"]["status"])
        self.assertEqual("done", JR.get(second)["status"])
        self.assertEqual(first_result, JR.get(first)["result"], "第一步不应重跑/改写")
        self.assertEqual(first_events, len(JR.events(first)), "第一步不应重复领活")

        three = U.coordinator_step(pid)
        self.assertEqual("succeeded", three["plan"]["status"])
        self.assertEqual("done", JR.get(third)["status"])
        self.assertEqual(first_result, JR.get(first)["result"])


if __name__ == "__main__":
    unittest.main()
