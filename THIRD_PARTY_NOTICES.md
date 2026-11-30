# Third-party notices

Local AI Work Agent (知衡) is distributed under Apache-2.0. The optional
components below remain under their upstream licenses. Installing an optional
requirements file does not make these components mandatory for the core app.

## Optional document conversion

- **MarkItDown 0.1.9** — MIT License. Copyright Microsoft and contributors.
  Used only through the local byte-stream API with plugins disabled. This
  project does not enable MarkItDown image captioning, audio transcription,
  Azure integrations, URL conversion, or third-party plugins.
  Source: https://github.com/microsoft/markitdown
  License: https://github.com/microsoft/markitdown/blob/main/LICENSE

## Optional OCR

- **pytesseract 0.3.13** — Apache License 2.0. Python wrapper; it does not
  include the Tesseract executable or language data.
  Source: https://github.com/madmaze/pytesseract
  License: https://github.com/madmaze/pytesseract/blob/master/LICENSE
- **Tesseract OCR** — Apache License 2.0. Install the native executable
  separately from the operating system package manager or official project.
  Source: https://github.com/tesseract-ocr/tesseract
  License: https://github.com/tesseract-ocr/tesseract/blob/main/LICENSE
- **Leptonica** — BSD-2-Clause. A native image-processing dependency used by
  Tesseract builds; check the binary distribution for its bundled notices.
  Source: https://github.com/DanBloomberg/leptonica
- **Tesseract trained data** — language files are separately distributed and
  may carry their own license and attribution. Verify each installed
  tessdata package; this repository does not bundle trained data.
- **OCRmyPDF 17.14.2** — Mozilla Public License 2.0 (MPL-2.0). Its own
  dependencies and external tools retain their respective licenses.
  Source: https://github.com/ocrmypdf/OCRmyPDF
  License: https://github.com/ocrmypdf/OCRmyPDF/blob/main/LICENSE
- **pypdfium2 / PDFium** — BSD-3-Clause / Apache-2.0 notices apply to the
  Python bindings and bundled PDFium components; retain upstream notices.
  Source: https://github.com/pypdfium2-team/pypdfium2

## Existing components

See [THIRD_PARTY.md](THIRD_PARTY.md) for the existing runtime and platform
components. System tools such as qpdf, Ghostscript, Tesseract and Noto fonts
are not installed by pip and must be installed separately. Their package
manager distributions may bundle additional notices.
