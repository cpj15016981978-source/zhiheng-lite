# -*- coding: utf-8 -*-
"""语义记忆搜索：local-hash 兜底可用，混合搜索包含 semantic 来源。"""
import os
import pathlib
import tempfile
import unittest

from pai.memory import Memory


class SemanticMemoryTest(unittest.TestCase):
    def setUp(self):
        os.environ.pop("PAI_EMBED_BASE_URL", None)
        self.mem = Memory(str(pathlib.Path(tempfile.mkdtemp()) / "m.db"))
        self.mem.remember_item("周报：本周完成审批链修复", kind="note")
        self.mem.remember_item("合同：甲方是东宝床垫厂", kind="note")

    def tearDown(self):
        self.mem.close()

    def test_semantic_recall(self):
        rows = self.mem.recall_items_semantic("周报进展", 5)
        self.assertTrue(rows)
        self.assertIn("周报", rows[0].get("text", ""))

    def test_hybrid_does_not_return_irrelevant_semantic_junk(self):
        out = self.mem.hybrid_search("周报", limit=10)
        texts = [x.get("text", "") for x in out["items"]]
        self.assertTrue(any("周报" in t for t in texts))
        self.assertFalse(any("合同" in t for t in texts), "无关的语义行不应混进来")
        self.assertEqual(0.15, out["semantic_min"])

    def test_experience_record_and_recall(self):
        eid = self.mem.record_experience("task_1", "修复审批", "succeeded",
                                        action="read_text",
                                        verification={"passed": True},
                                        lesson="先验 token", confidence=0.8)
        self.assertIsInstance(eid, int)
        rows = self.mem.recall_experiences("审批")
        self.assertEqual("task_1", rows[0]["task_id"])
        self.assertIn("token", rows[0]["lesson"])

    def test_semantic_min_is_configurable(self):
        old = os.environ.get("PAI_SEMANTIC_MIN")
        os.environ["PAI_SEMANTIC_MIN"] = "0.8"
        try:
            out = self.mem.hybrid_search("周报", limit=10)
            self.assertEqual(0.8, out["semantic_min"])
        finally:
            if old is None:
                os.environ.pop("PAI_SEMANTIC_MIN", None)
            else:
                os.environ["PAI_SEMANTIC_MIN"] = old


if __name__ == "__main__":
    unittest.main()
