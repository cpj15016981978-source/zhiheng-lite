# Local Document Intelligence — balanced integration

Date: 2026-11-30
Branch: `feat/balanced-doc-knowledge-ocr`
Base: `dev-1.1.0` at `fbbd5292333975a2ccfe00d9b9bf6dc1bf635d0b`

## Decision and scope

Keep the existing parser and SQLite document store as the core. Extend the
format surface through an optional MarkItDown adapter and keep OCR engines
optional. No cloud parsing, cloud vision, cloud transcription, second document
store, or mandatory OCR dependency is introduced.

## Document conversion

- Existing PDF/DOCX/XLSX/XLSM/PPTX and text parsing remains in
  `pai/file_extract.py`.
- EPUB and structured HTML/HTM route through `pai/markitdown_adapter.py`.
- The adapter calls only `MarkItDown.convert_stream(BytesIO(...))`, disables
  plugins, and never accepts a URL or local path. It does not pass an LLM client
  and does not enable image captioning, audio transcription or Azure services.
- MarkItDown is optional and separately installed with
  `pip install -r requirements-markitdown.txt`. HTML has a standard-library
  structured fallback when the optional package is absent; EPUB reports the
  missing optional dependency clearly.
- The core parser retains 10 MB input and 24,000 character output limits.

## Knowledge index

- SQLite chunks remain the source of truth; FTS5 is a rebuildable accelerator.
- A one-time `doc_index_meta.fts_backfill_v1` marker avoids a full legacy
  backfill scan on every new connection.
- Re-importing the same filename within the same profile replaces the old
  document, chunks and FTS rows in one transaction. Same-content deduplication
  remains. Other profiles are not touched.
- Document index, delete and purge operations append audit metadata only; no
  document body or extracted text is written to the audit log.

## OCR

- Windows.Media.Ocr remains the default image OCR backend on Windows.
- Tesseract is an explicit optional image backend selected with
  `PAI_OCR_BACKEND=tesseract`; it requires the external Tesseract executable
  and requested language data (default `chi_sim+chi_tra+eng`).
- OCRmyPDF is a separate opt-in scanned-PDF adapter in
  `pai/ocrmypdf_adapter.py`; it is not automatically invoked by the core
  parser. It preserves existing text by default (`--skip-text`); explicit
  `force_ocr=True` uses `--force-ocr`.
- Install Python wrappers only when needed:
  `pip install -r requirements-ocr.txt`. System Tesseract and language packs
  must be installed separately. OCRmyPDF also needs a supported PDF rasterizer
  (pypdfium2 is installed as a Python dependency; Ghostscript is optional for
  some PDF/A workflows) and recommended system fonts.
- All OCR adapters operate on local files/bytes, enforce bounded input/output
  and timeouts, and write audit metadata without OCR text.

## Audit records

The existing append-only `pai.exec_guard.audit` ledger is reused:
- `file_read` and `parse`: source filename and byte/character counts only.
- `document_index`, `document_delete`, `document_purge`: profile and
  document metadata/counts only.
- `ocr_image`, `ocr_pdf`: backend, extension, byte counts, outcome and
  bounded metadata only. OCR text is never logged.

## Third-party notices

- MarkItDown 0.1.9: MIT.
- pytesseract 0.3.13: Apache-2.0.
- Tesseract: Apache-2.0; Leptonica: BSD-2-Clause; trained data is separately
  licensed and not bundled.
- OCRmyPDF 17.14.2: MPL-2.0. Its dependencies and external tools retain their
  upstream licenses.
- Full notice pointers are recorded in `THIRD_PARTY_NOTICES.md`; existing
  runtime dependencies remain in `THIRD_PARTY.md`.

## Acceptance

- Existing parser formats remain supported and core dependencies unchanged.
- Valid EPUB and structured HTML sample documents are tested without mocking
  the converter; the optional MarkItDown sample test runs in CI.
- Same-name re-import replaces stale content without crossing profile scopes.
- FTS legacy backfill runs once per database migration marker.
- Tesseract and OCRmyPDF are opt-in; missing tools/language data fail clearly.
- Audit tests verify metadata is recorded without storing document/OCR bodies.
- Focused tests and the repository quality gate must pass before merge review.

## Release status

Version metadata is advanced to 1.3.0 on this feature branch. This document is
an implementation contract, not release approval. PR #3 remains draft and is
not authorized to merge.
