# -*- coding: utf-8 -*-
"""Real, local OCR runtime smoke test for the optional OCR extension.

Runs the installed Tesseract binary through the app adapter, then OCRmyPDF on a
generated image-only PDF and verifies that the output contains searchable text.
"""
from __future__ import annotations

import tempfile
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PIL import Image, ImageDraw, ImageFont
from pypdf import PdfReader
from reportlab.pdfgen import canvas

from pai import image_ocr
from pai import ocrmypdf_adapter


EXPECTED = "ZHiheng OCR smoke test 2026"


def main():
    with tempfile.TemporaryDirectory(prefix="zhiheng-ocr-smoke-") as temp:
        root = Path(temp)
        image_path = root / "ocr-smoke.png"
        source_pdf = root / "scan-only.pdf"
        searchable_pdf = root / "searchable.pdf"

        image = Image.new("RGB", (1800, 360), "white")
        draw = ImageDraw.Draw(image)
        font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 84)
        draw.text((55, 105), EXPECTED, fill="black", font=font)
        image.save(image_path, format="PNG")

        recognized = image_ocr.extract(
            image_path.read_bytes(), ".png", backend="tesseract", lang="eng"
        )
        if "ZHiheng" not in recognized or "2026" not in recognized:
            raise AssertionError("Tesseract did not recognize the expected smoke-test text: %r" % recognized)

        page = canvas.Canvas(str(source_pdf), pagesize=(1800, 360))
        page.drawImage(str(image_path), 0, 0, width=1800, height=360)
        page.save()

        ocrmypdf_adapter.ocr_pdf(
            source_pdf, searchable_pdf, language="eng", timeout=240
        )
        extracted = "\n".join((page.extract_text() or "") for page in PdfReader(str(searchable_pdf)).pages)
        if "ZHiheng" not in extracted or "2026" not in extracted:
            raise AssertionError("OCRmyPDF output PDF has no expected searchable text: %r" % extracted)

        print("Tesseract image OCR: PASS")
        print("OCRmyPDF searchable PDF: PASS")


if __name__ == "__main__":
    main()
