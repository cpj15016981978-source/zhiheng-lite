# -*- coding: utf-8 -*-
import pathlib
import tempfile
import unittest

from pai.collaborator import CollaboratorStore, CollaboratorError


class CollaboratorTest(unittest.TestCase):
    def setUp(self):
        self.db = pathlib.Path(tempfile.mkdtemp()) / "memory.db"
        self.s = CollaboratorStore(self.db)

    def tearDown(self):
        self.s.close()

    def test_default_role(self):
        d = self.s.list()
        self.assertEqual("月白", d["collaborators"][0]["name"])
        self.assertIn("不自动执行", d["collaborators"][0]["boundaries"])

    def test_task_lifecycle(self):
        out = self.s.create_task("整理报价表", priority="high")
        self.s.update_task(out["id"], status="doing")
        tasks = self.s.list()["tasks"]
        self.assertEqual("doing", tasks[0]["status"])

    def test_handoff_hash(self):
        h = self.s.add_handoff("完成报价表", done="x", next_step="等审批", evidence="tests ok")
        self.assertEqual(64, len(h["sha256"]))
        self.assertEqual("完成报价表", self.s.list()["handoffs"][0]["summary"])

    def test_bad_task_rejected(self):
        with self.assertRaises(CollaboratorError):
            self.s.create_task("")


if __name__ == "__main__":
    unittest.main()
