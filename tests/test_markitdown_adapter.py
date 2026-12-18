# -*- coding: utf-8 -*-
"""EPUB ZIP preflight security tests and structured HTML/EPUB fixtures."""
import io
import importlib.util
import random
import unittest
import zipfile
from unittest import mock

from pai import file_extract as FE
from pai import markitdown_adapter as MDA


def make_zip(entries):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", allowZip64=True) as archive:
        for name, payload, compression in entries:
            archive.writestr(name, payload, compress_type=compression)
    return buf.getvalue()


def sample_epub():
    return make_zip([
        ("mimetype", "application/epub+zip", zipfile.ZIP_STORED),
        ("META-INF/container.xml", """<?xml version="1.0"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
 <rootfiles><rootfile full-path="OEBPS/content.opf"
 media-type="application/oebps-package+xml"/></rootfiles>
</container>""", zipfile.ZIP_DEFLATED),
        ("OEBPS/content.opf", """<?xml version="1.0"?>
<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="bookid">
 <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
  <dc:identifier id="bookid">urn:test:sample</dc:identifier>
  <dc:title>Local Test Book</dc:title><dc:language>zh-CN</dc:language>
 </metadata>
 <manifest><item id="chapter" href="chapter.xhtml" media-type="application/xhtml+xml"/></manifest>
 <spine><itemref idref="chapter"/></spine>
</package>""", zipfile.ZIP_DEFLATED),
        ("OEBPS/chapter.xhtml", """<?xml version="1.0" encoding="utf-8"?>
<html xmlns="http://www.w3.org/1999/xhtml"><head><title>章节</title></head>
<body><h1>本地知识手册</h1><p>订单 A-108 需要复核。</p>
<table><tr><th>项目</th><th>状态</th></tr><tr><td>交付</td><td>待确认</td></tr></table>
</body></html>""", zipfile.ZIP_DEFLATED),
    ])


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
        with mock.patch.dict("sys.modules", {"markitdown": None}):
            text = MDA.extract("report.html", html)
        self.assertIn("月度交付报告", text)
        self.assertIn("订单", text)
        self.assertIn("A-108", text)
        self.assertIn("待确认", text)
        self.assertIn("https://example.invalid/spec", text)

    def assert_epub_rejected(self, data, message):
        converter = mock.Mock()
        with mock.patch.dict("sys.modules", {"markitdown": mock.Mock(MarkItDown=converter)}):
            with self.assertRaisesRegex(MDA.MarkItDownError, message):
                MDA.extract("hostile.epub", data)
        converter.assert_not_called()

    def test_rejects_excessive_zip_entry_count_before_conversion(self):
        entries = [("f%04d" % i, "x", zipfile.ZIP_STORED)
                   for i in range(MDA.MAX_EPUB_ENTRIES + 1)]
        self.assert_epub_rejected(make_zip(entries), "条目数量")

    def assert_zip_rejected(self, data, message):
        with self.assertRaisesRegex(MDA.MarkItDownError, message):
            MDA._validate_epub_zip(data)

    def test_rejects_excessive_total_uncompressed_size_before_conversion(self):
        rng = random.Random(7319)
        # Keep the repeated random block inside DEFLATE's 32 KiB window:
        # expansion exceeds 50 MiB while compressed input remains below 10 MiB
        # and each member stays below the 20 MiB member limit.
        block = rng.randbytes(4 * 1024)
        payload = block * 2304
        data = make_zip([("part-%d.bin" % i, payload, zipfile.ZIP_DEFLATED)
                         for i in range(6)])
        # Exercise the ZIP expansion limit directly: the public adapter's
        # 10 MiB input cap intentionally rejects oversized source files first.
        self.assertLessEqual(len(data), MDA.MAX_BYTES)
        self.assert_zip_rejected(data, "总解压大小")

    def test_rejects_oversized_single_member_before_conversion(self):
        payload = b"x" * (MDA.MAX_EPUB_MEMBER + 1)
        data = make_zip([("large.bin", payload, zipfile.ZIP_STORED)])
        # A single member larger than 20 MiB cannot pass the 10 MiB
        # whole-file cap; test the ZIP preflight boundary independently.
        self.assert_zip_rejected(data, "单个条目")

    def test_rejects_extreme_compression_ratio_before_conversion(self):
        payload = b"0" * (MDA.EPUB_RATIO_MIN_SIZE + 100_000)
        data = make_zip([("bomb.txt", payload, zipfile.ZIP_DEFLATED)])
        self.assert_epub_rejected(data, "压缩比")

    def test_rejects_traversal_and_duplicate_paths_before_conversion(self):
        traversal = make_zip([("../outside.txt", "x", zipfile.ZIP_STORED)])
        self.assert_epub_rejected(traversal, "不安全路径")
        duplicate = make_zip([("chapter.xhtml", "one", zipfile.ZIP_STORED),
                              ("chapter.xhtml", "two", zipfile.ZIP_STORED)])
        self.assert_epub_rejected(duplicate, "重复路径")

    def test_rejects_corrupt_zip_before_conversion(self):
        self.assert_epub_rejected(b"not a zip archive", "格式损坏")


if __name__ == "__main__":
    unittest.main(verbosity=2)
