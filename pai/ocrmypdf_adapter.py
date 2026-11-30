# -*- coding: utf-8 -*-
"""Optional local OCRmyPDF adapter for scanned PDFs.

This is an explicit extension API; it is not invoked by the core parser.
OCRmyPDF, Tesseract, language data and PDF rasterization tools are external
optional prerequisites. No URL input or cloud service is accepted.
"""
from __future__ import annotations

import os
import pathlib
import shutil
import subprocess

MAX_PDF_BYTES = 100 * 1024 * 1024
MAX_TIMEOUT = 600


class OcrPdfError(ValueError):
    pass


def _audit(decision, source, detail=""):
    try:
        from pai import exec_guard as EG
        EG.audit("ocr_pdf", "medium", decision, str(source)[:200], detail[:500])
    except Exception:
        pass


def ocr_pdf(input_path, output_path, language="chi_sim+chi_tra+eng", timeout=300,
            force_ocr=False):
    """Create a searchable PDF locally; returns output path.

    Existing text is preserved by --skip-text. Output must differ from input.
    """
    source = pathlib.Path(input_path).expanduser().resolve()
    target = pathlib.Path(output_path).expanduser().resolve()
    if not source.is_file() or source.suffix.lower() != ".pdf":
        raise OcrPdfError("输入必须是本地 PDF 文件")
    if source == target:
        raise OcrPdfError("输出路径不能覆盖原 PDF")
    size = source.stat().st_size
    if size <= 0 or size > MAX_PDF_BYTES:
        raise OcrPdfError("PDF 为空或超过 100MB")
    if target.exists():
        raise OcrPdfError("输出文件已存在；请指定新的输出路径")
    if not shutil.which("ocrmypdf"):
        _audit("deny", source.name, "ocrmypdf executable missing")
        raise OcrPdfError("未安装 OCRmyPDF 命令行程序；请按 requirements-ocr.txt 安装")
    lang = "+".join(x for x in str(language).split("+") if x)
    if not lang:
        raise OcrPdfError("OCR 语言不能为空")
    timeout = max(1, min(MAX_TIMEOUT, int(timeout)))
    target.parent.mkdir(parents=True, exist_ok=True)
    command = ["ocrmypdf", "--language", lang]
    command.append("--force-ocr" if force_ocr else "--skip-text")
    command.extend([str(source), str(target)])
    succeeded = False
    try:
        proc = subprocess.run(command, capture_output=True, text=True,
                              timeout=timeout, check=False)
        if proc.returncode != 0:
            _audit("deny", source.name, "exit=%d" % proc.returncode)
            raise OcrPdfError("OCRmyPDF 失败（退出码 %d）" % proc.returncode)
        if not target.is_file() or target.stat().st_size <= 0:
            _audit("deny", source.name, "output_missing")
            raise OcrPdfError("OCRmyPDF 未生成有效输出")
        _audit("allow", source.name,
               "bytes=%d output_bytes=%d lang=%s" % (size, target.stat().st_size, lang))
        succeeded = True
        return str(target)
    except subprocess.TimeoutExpired:
        _audit("deny", source.name, "timeout")
        raise OcrPdfError("OCRmyPDF 超时") from None
    except OcrPdfError:
        raise
    except OSError as exc:
        _audit("deny", source.name, type(exc).__name__)
        raise OcrPdfError("OCRmyPDF 运行失败：%s" % type(exc).__name__) from None
    finally:
        if not succeeded:
            try:
                target.unlink(missing_ok=True)
            except OSError:
                pass
