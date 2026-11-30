# Third-party components

知衡 source is licensed under Apache-2.0. Runtime dependencies and optional
components retain their own licenses; see [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)
for optional document/OCR components and distribution-notice guidance.

| Component | Use | License |
|---|---|---|
| Python 3.13 | runtime | PSF License |
| SQLite | local databases | Public Domain |
| pypdf | PDF text extraction | BSD-3-Clause |
| python-docx | Word documents | MIT |
| openpyxl | Excel workbooks | MIT |
| python-pptx | PowerPoint extraction/generation | MIT |
| SQLite FTS5 | local full-text index (SQLite feature) | SQLite Public Domain |
| Windows.Media.Ocr | local Windows OCR API | Windows platform component |
| zhconv | Chinese conversion | MIT |
| vosk | optional ASR | Apache-2.0 |
| apscheduler | scheduling | MIT |
| qwen-agent | optional engine | Apache-2.0 |
| soundfile | audio I/O | BSD-3-Clause |
| Ollama | optional local model runtime | MIT |
| Qwen models | optional local models | Apache-2.0 (model card; verify model variant) |
| DeepSeek / OpenAI-compatible APIs | optional cloud providers | provider terms |
| Tkinter / WebView2 | desktop UI | PSF / Microsoft terms |
| MarkItDown | optional EPUB/HTML conversion | MIT |
| pytesseract | optional Tesseract wrapper | Apache-2.0 |
| Tesseract OCR | optional native OCR engine | Apache-2.0 |
| Leptonica | Tesseract image processing | BSD-2-Clause |
| OCRmyPDF | optional searchable-PDF OCR | MPL-2.0 |
| pypdfium2 / PDFium | optional PDF rasterization | BSD-3-Clause / Apache-2.0 |

The bundled installer may include a Python runtime and model files. Their
licenses are distributed with those components and are not relicensed by this
project. Optional system binaries and trained data are not bundled by these
requirements files.
