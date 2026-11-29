# -*- coding: utf-8 -*-
"""Office 生成：一句话产出 docx/pptx/xlsx。"""
import pathlib
import tempfile
import unittest
from unittest import mock

from pai import office_gen as O


class OfficeGenTest(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.p = mock.patch.object(O, "OUT", pathlib.Path(self.td.name))
        self.p.start()

    def tearDown(self):
        self.p.stop()
        self.td.cleanup()

    def test_docx(self):
        from docx import Document
        r = O.generate("做一份Word：周报，内容：本周完成A\n下周计划B")
        self.assertEqual(r["kind"], "docx")
        d = Document(r["path"])
        text = "\n".join(p.text for p in d.paragraphs)
        self.assertIn("本周完成A", text)
        self.assertIn("下周计划B", text)

    def test_pptx(self):
        from pptx import Presentation
        r = O.generate("做一份PPT：周会，要点：进度；风险；下一步")
        self.assertEqual(r["kind"], "pptx")
        prs = Presentation(r["path"])
        text = "\n".join(sh.text for s in prs.slides for sh in s.shapes if hasattr(sh, "text"))
        self.assertIn("进度", text)
        self.assertIn("风险", text)

    def test_xlsx(self):
        from openpyxl import load_workbook
        r = O.generate("做一份Excel：清单，内容：A,完成；B,进行中")
        self.assertEqual(r["kind"], "xlsx")
        ws = load_workbook(r["path"]).active
        rows = [[c.value for c in row] for row in ws.iter_rows()]
        self.assertIn(["A", "完成"], [[str(x) for x in row] for row in rows])
        self.assertIn(["B", "进行中"], [[str(x) for x in row] for row in rows])

    def test_no_content_marker_leaves_body_empty(self):
        d = O.parse("做一份Word：周报")
        self.assertEqual(d["body"], "")


if __name__ == "__main__":
    unittest.main()
