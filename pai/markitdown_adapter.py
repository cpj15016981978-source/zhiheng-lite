# -*- coding: utf-8 -*-
"""Optional MarkItDown adapter for local EPUB and structured HTML extraction.

Only byte streams are passed to MarkItDown. URI conversion and plugins are never
enabled, so this adapter does not fetch URLs or invoke cloud transcription/OCR.
"""
from __future__ import annotations

import io
import pathlib
import stat
import zipfile
from html.parser import HTMLParser
from pathlib import PurePosixPath

MAX_BYTES = 10 * 1024 * 1024
MAX_CHARS = 24000
SUPPORTED = {".epub", ".html", ".htm"}

# EPUB input is capped independently from its ZIP expansion. These limits are
# checked against the central directory before MarkItDown sees the archive.
MAX_EPUB_ENTRIES = 1000
MAX_EPUB_UNCOMPRESSED = 50 * 1024 * 1024
MAX_EPUB_MEMBER = 20 * 1024 * 1024
MAX_EPUB_RATIO = 200
EPUB_RATIO_MIN_SIZE = 1024 * 1024


class MarkItDownError(ValueError):
    pass


def _validate_epub_zip(data):
    """Reject malformed or resource-amplifying EPUB ZIPs without extracting them."""
    try:
        with zipfile.ZipFile(io.BytesIO(data), "r") as archive:
            infos = archive.infolist()
            if len(infos) > MAX_EPUB_ENTRIES:
                raise MarkItDownError("EPUB ZIP 条目数量超过安全上限")
            total_size = 0
            seen = set()
            for info in infos:
                name = info.filename
                if not name or "\x00" in name or "\\" in name:
                    raise MarkItDownError("EPUB ZIP 包含非法路径")
                path = PurePosixPath(name)
                raw_parts = name.rstrip("/").split("/")
                if path.is_absolute() or not raw_parts or any(part in ("", ".", "..") for part in raw_parts):
                    raise MarkItDownError("EPUB ZIP 包含不安全路径")
                if path.parts and ":" in path.parts[0]:
                    raise MarkItDownError("EPUB ZIP 包含不安全路径")
                normalized = path.as_posix()
                if normalized in seen:
                    raise MarkItDownError("EPUB ZIP 包含重复路径")
                seen.add(normalized)
                if info.flag_bits & 0x1:
                    raise MarkItDownError("EPUB ZIP 不允许加密条目")
                mode = (info.external_attr >> 16) & 0xFFFF
                if stat.S_ISLNK(mode):
                    raise MarkItDownError("EPUB ZIP 不允许符号链接")
                if info.file_size < 0 or info.compress_size < 0:
                    raise MarkItDownError("EPUB ZIP 条目大小无效")
                if info.file_size > MAX_EPUB_MEMBER:
                    raise MarkItDownError("EPUB ZIP 单个条目解压大小超过上限")
                total_size += info.file_size
                if total_size > MAX_EPUB_UNCOMPRESSED:
                    raise MarkItDownError("EPUB ZIP 总解压大小超过上限")
                if info.file_size >= EPUB_RATIO_MIN_SIZE:
                    if info.compress_size == 0 or info.file_size / info.compress_size > MAX_EPUB_RATIO:
                        raise MarkItDownError("EPUB ZIP 压缩比超过安全上限")
    except zipfile.BadZipFile:
        raise MarkItDownError("EPUB ZIP 格式损坏") from None
    except (OSError, RuntimeError, ValueError) as exc:
        if isinstance(exc, MarkItDownError):
            raise
        raise MarkItDownError("EPUB ZIP 无法安全读取") from None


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
    if ext == ".epub":
        try:
            _validate_epub_zip(data)
        except MarkItDownError as exc:
            _audit("deny", name, "epub_zip_preflight=%s" % str(exc)[:160])
            raise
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
