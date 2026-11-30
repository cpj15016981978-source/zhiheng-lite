# -*- coding: utf-8 -*-
"""Optional MarkItDown adapter for local EPUB and structured HTML extraction.

Only byte streams are passed to MarkItDown. URI conversion and plugins are never
enabled, so this adapter does not fetch URLs or invoke cloud transcription/OCR.
"""
from __future__ import annotations

import io
import pathlib
from html.parser import HTMLParser

MAX_BYTES = 10 * 1024 * 1024
MAX_CHARS = 24000
SUPPORTED = {".epub", ".html", ".htm"}


class MarkItDownError(ValueError):
    pass


class _StructuredHTML(HTMLParser):
    """Small offline fallback preserving headings, lists, links and table rows."""
    BLOCK = {"p", "div", "section", "article", "header", "footer", "br",
             "h1", "h2", "h3", "h4", "h5", "h6", "li", "tr"}
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.row = []
        self.in_cell = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag in ("td", "th"):
            self.in_cell = True
        if tag == "a" and attrs.get("href"):
            self.parts.append(" (链接: %s)" % attrs["href"][:500])
        if tag in self.BLOCK:
            self.parts.append("\n")
        if tag in ("h1", "h2", "h3"):
            self.parts.append("\n" + "#" * int(tag[1]) + " ")

    def handle_endtag(self, tag):
        if tag in ("td", "th"):
            self.in_cell = False
            self.parts.append(" | ")
        elif tag in self.BLOCK or tag in ("table", "ul", "ol"):
            self.parts.append("\n")

    def handle_data(self, data):
        value = " ".join(str(data).split())
        if value:
            self.parts.append(value + (" " if self.in_cell else ""))

    def text(self):
        return "\n".join(line.strip() for line in "".join(self.parts).splitlines()
                          if line.strip())


def _audit(decision, name, detail):
    try:
        from pai import exec_guard as EG
        EG.audit("document_convert", "low", decision, str(name)[:200], detail[:500])
    except Exception:
        pass


def extract(name, data):
    ext = pathlib.Path(str(name or "")).suffix.lower()
    if ext not in SUPPORTED:
        raise MarkItDownError("MarkItDown 适配器仅支持 EPUB/HTML")
    if not isinstance(data, (bytes, bytearray, memoryview)) or not data:
        raise MarkItDownError("文件为空或数据格式错误")
    data = bytes(data)
    if len(data) > MAX_BYTES:
        raise MarkItDownError("文件超过 10MB")
    try:
        from markitdown import MarkItDown
    except ImportError:
        if ext in (".html", ".htm"):
            parser = _StructuredHTML()
            try:
                parser.feed(data.decode("utf-8"))
            except UnicodeDecodeError:
                parser = _StructuredHTML()
                parser.feed(data.decode("gbk", errors="replace"))
            result = parser.text()
        else:
            _audit("deny", name, "missing optional dependency markitdown")
            raise MarkItDownError("EPUB 解析需要可选依赖；请安装 requirements-markitdown.txt")
    else:
        try:
            # convert_stream is intentionally used instead of convert/convert_uri:
            # untrusted file names cannot become paths or network URLs.
            result_obj = MarkItDown(enable_plugins=False).convert_stream(
                io.BytesIO(data), file_extension=ext
            )
            result = str(getattr(result_obj, "markdown", "") or "")
        except Exception as exc:
            _audit("deny", name, "converter_error=%s" % type(exc).__name__)
            raise MarkItDownError("MarkItDown 解析失败：%s" % type(exc).__name__) from None
    result = result.strip()
    if not result:
        _audit("deny", name, "empty extraction")
        raise MarkItDownError("没有提取到文字")
    _audit("allow", name, "extension=%s bytes=%d chars=%d" % (ext, len(data), len(result)))
    return result[:MAX_CHARS]
