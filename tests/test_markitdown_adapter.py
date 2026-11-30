# -*- coding: utf-8 -*-
"""Real format fixtures: valid EPUB container and structured HTML document."""
import io
import importlib.util
import unittest
import zipfile

from pai import file_extract as FE
from pai import markitdown_adapter as MDA


def sample_epub():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        z.writestr("META-INF/container.xml", """<?xml version="1.0"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
 <rootfiles><rootfile full-path="OEBPS/content.opf"
 media-type="application/oebps-package+xml"/></rootfiles>
</container>""")
        z.writestr("OEBPS/content.opf", """<?xml version="1.0"?>
<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="bookid">
 <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
  <dc:identifier id="bookid">urn:test:sample</dc:identifier>
  <dc:title>Local Test Book</dc:title><dc:language>zh-CN</dc:language>
 </metadata>
 <manifest><item id="chapter" href="chapter.xhtml" media-type="application/xhtml+xml"/></manifest>
 <spine><itemref idref="chapter"/></spine>
</package>""")
        z.writestr("OEBPS/chapter.xhtml", """<?xml version="1.0" encoding="utf-8"?>
<html xmlns="http://www.w3.org/1999/xhtml"><head><title>章节</title></head>
<body><h1>本地知识手册</h1><p>订单 A-108 需要复核。</p>
<table><tr><th>项目</th><th>状态</th></tr><tr><td>交付</td><td>待确认</td></tr></table>
</body></html>""")
    return buf.getvalue()


class MarkItDownSampleTest(unittest.TestCase):
    @unittest.skipUnless(importlib.util.find_spec("markitdown"),
                         "install requirements-markitdown.txt for real converter tests")
    def test_valid_epub_sample_extracts_chapter_and_table_content(self):
        text = FE.extract("sample.epub", sample_epub())
        self.assertIn("本地知识手册", text)
        self.assertIn("A-108", text)
        self.assertIn("待确认", text)

    def test_structured_html_preserves_heading_table_and_link(self):
        html = """<!doctype html><html><body>
<h1>月度交付报告</h1>
<p>订单 <strong>A-108</strong> 延迟</p>
<table><tr><th>项目</th><th>状态</th></tr>
<tr><td>交付</td><td>待确认</td></tr></table>
<a href="https://example.invalid/spec">规格说明</a>
</body></html>""".encode("utf-8")
        # Test the standard-library fallback even when MarkItDown is installed.
        from unittest import mock
        with mock.patch.dict("sys.modules", {"markitdown": None}):
            text = MDA.extract("report.html", html)
        self.assertIn("月度交付报告", text)
        self.assertIn("订单", text)
        self.assertIn("A-108", text)
        self.assertIn("待确认", text)
        self.assertIn("https://example.invalid/spec", text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
