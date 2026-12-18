# -*- coding: utf-8 -*-
import os
import pathlib
import sqlite3
import tempfile
import unittest

from pai import doc_index as DI


class DocIndexTest(unittest.TestCase):
    def setUp(self):
        self.old = os.environ.get("PAI_DOC_DB")
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = pathlib.Path(self.tmp.name) / "doc.db"
        os.environ["PAI_DOC_DB"] = str(self.db)

    def tearDown(self):
        if self.old is None:
            os.environ.pop("PAI_DOC_DB", None)
        else:
            os.environ["PAI_DOC_DB"] = self.old

    def test_index_and_search(self):
        text = "报价单需要核对数量。" * 100 + "工厂对账流程要走审批。" * 100
        out = DI.index("work", "报价单.md", text)
        self.assertGreater(out["chunks"], 1)
        hits = DI.search("work", out["doc_id"], "对账 审批", 3)
        self.assertTrue(hits)
        self.assertIn("对账", hits[0]["text"])

    def test_search_all_and_profile_isolation(self):
        out = DI.index("work", "a.md", "工厂对账流程必须审批")
        self.assertTrue(DI.search_all("work", "工厂对账"))
        self.assertEqual(DI.search_all("side", "工厂对账"), [])
        self.assertEqual(DI.search("side", out["doc_id"], "对账"), [])

    def test_duplicate_updates_display_name_without_duplicate_chunks(self):
        first = DI.index("work", "old.md", "同一份文件的内容")
        second = DI.index("work", "new.md", "同一份文件的内容")
        self.assertTrue(second["skipped"])
        self.assertEqual(first["doc_id"], second["doc_id"])
        self.assertEqual(DI.list_docs("work")[0]["name"], "new.md")

    def test_delete_is_profile_scoped(self):
        out = DI.index("work", "a.md", "工厂对账")
        self.assertFalse(DI.delete_doc("side", out["doc_id"]))
        self.assertTrue(DI.search("work", out["doc_id"], "对账"))
        self.assertTrue(DI.delete_doc("work", out["doc_id"]))
        self.assertEqual(DI.search("work", out["doc_id"], "对账"), [])

    def test_empty_and_oversized_documents_rejected(self):
        with self.assertRaises(ValueError):
            DI.index("work", "empty.md", "")
        with self.assertRaises(ValueError):
            DI.index("work", "large.md", "x" * (DI.MAX_TEXT_CHARS + 1))

    def test_legacy_chunks_are_backfilled_into_fts_when_available(self):
        # Simulate the pre-FTS schema and data, then open it through the new code.
        c = sqlite3.connect(str(self.db))
        c.executescript("""
        create table documents(
          id text primary key, profile text not null, name text not null,
          sha256 text not null, created_at text not null);
        create table chunks(
          id integer primary key autoincrement, doc_id text not null,
          seq integer not null, text text not null);
        insert into documents values(
          'legacy1','work','legacy.md','legacy-sha','2026-01-01T00:00:00+00:00');
        insert into chunks(doc_id,seq,text) values('legacy1',0,'旧文档包含本地知识检索');
        """)
        c.commit()
        c.close()
        hits = DI.search("work", "legacy1", "知识检索")
        self.assertTrue(hits)
        self.assertIn("知识检索", hits[0]["text"])

    def test_fts_unavailable_uses_keyword_fallback(self):
        from unittest import mock
        with mock.patch.object(DI, "_ensure_fts", return_value=False):
            out = DI.index("work", "fallback.md", "本地知识库支持工厂对账")
            hits = DI.search_all("work", "知识库 对账")
        self.assertTrue(hits)
        self.assertEqual(hits[0]["doc_id"], out["doc_id"])

    def test_reimport_same_name_replaces_old_version_and_fts(self):
        first = DI.index("work", "report.md", "第一版独有词孔雀 内容")
        second = DI.index("work", "report.md", "第二版独有词长颈鹿 内容")
        self.assertNotEqual(first["doc_id"], second["doc_id"])
        self.assertEqual(second["replaced"], 1)
        self.assertEqual(len(DI.list_docs("work")), 1)
        self.assertEqual(DI.search_all("work", "孔雀"), [])
        hits = DI.search_all("work", "长颈鹿")
        self.assertTrue(hits)
        self.assertEqual(hits[0]["doc_id"], second["doc_id"])

    def test_reimport_same_name_does_not_cross_profile(self):
        first = DI.index("work", "report.md", "工作版包含孔雀")
        other = DI.index("side", "report.md", "副业版包含长颈鹿")
        DI.index("work", "report.md", "工作新版包含企鹅")
        self.assertTrue(DI.search_all("side", "长颈鹿"))
        self.assertEqual(DI.search_all("work", "孔雀"), [])

    def test_index_audit_never_contains_document_body(self):
        from unittest import mock
        with mock.patch("pai.exec_guard.audit") as audit:
            DI.index("work", "private.md", "不可记录的正文秘密")
        self.assertTrue(audit.called)
        args = audit.call_args.args
        self.assertNotIn("不可记录的正文秘密", repr(args))

    def test_empty_query_returns_no_results(self):
        DI.index("work", "a.md", "工厂对账")
        self.assertEqual(DI.search_all("work", "   "), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
