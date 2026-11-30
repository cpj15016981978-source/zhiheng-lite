# Local Document Intelligence: balanced integration

Date: 2026-11-30
Branch: `feat/balanced-doc-knowledge-ocr`
Base: `dev-1.1.0` at `fbbd5292333975a2ccfe00d9b9bf6dc1bf635d0b`

## Decision

Extend the existing local document pipeline. Do not add a second document store,
a vector database, a cloud parser, or a mandatory heavyweight dependency.

## Existing capability and integration boundary

| Area | Existing implementation | This branch |
|---|---|---|
| Documents | `pai/file_extract.py` parses text, PDF, DOCX, XLSX/XLSM and PPTX locally | Keep existing parsers; retain input/output limits and improve regression coverage |
| Knowledge | `pai/doc_index.py` stores chunks in profile-scoped SQLite and ranks locally | Add optional SQLite FTS5 index, legacy backfill, bounded search, profile-scoped deletion and keyword fallback |
| OCR | `pai/image_ocr.py` invokes Windows.Media.Ocr through a fixed PowerShell command | Keep Windows-native local OCR; bound bytes, dimensions, time and output; check process exit status |

The existing `pai/unified.py` knowledge import/search routes remain the orchestration
entry points. This branch does not create parallel APIs or change their command
syntax.

## Dependency and license decision

- No new mandatory Python package is introduced.
- PDF/DOCX/XLSX/PPTX continue using the packages already pinned in
  `requirements.txt`; their licenses remain recorded in `THIRD_PARTY.md`.
- FTS5 is an SQLite feature, not a new Python package or database service.
  If the bundled SQLite lacks FTS5, keyword scoring remains available.
- Windows.Media.Ocr is a Windows platform API; OCR remains local and does not
  send image bytes to a hosted service.
- MarkItDown (MIT), Tesseract (Apache-2.0 plus Leptonica/trained-data notices)
  and OCRmyPDF (MPL-2.0) are evaluated but not bundled in this balanced phase.
  A future cross-platform OCR backend must be optional and separately reviewed.

## Security and resource boundaries

- Document indexing is limited to 1,200,000 characters and 1,200 chunks per
  document. The existing extraction layer continues to enforce its 10 MB input
  and 24,000-character output limits.
- Search is local-only, profile-scoped, and caps query tokens and result count.
- FTS5 is a rebuildable acceleration index; the existing `chunks` table remains
  the source of truth. Legacy databases are backfilled idempotently.
- Document deletion checks the owning profile before deleting document, chunk,
  and FTS rows.
- The existing memory `:purge` flow also scans document names and extracted
  chunks in the separate document database, deleting matching documents and
  their FTS rows; the capability registry points to the shared text-host list.
- OCR accepts only a fixed image suffix allowlist, at most 10 MB, at most
  10,000 pixels on either side and 40 million pixels total; it has a 60-second
  timeout and a 16,000-character output cap.
- PowerShell receives a fixed script and file paths through environment
  variables; user-provided image content is never interpolated into a command.
- Temporary OCR files are removed in a `finally` block. Nonzero process exit,
  timeout, unsupported input, and empty OCR output fail explicitly.

## Delivery sequence

1. Documents: preserve parser behavior and test size/output boundaries.
2. Knowledge: FTS5 migration/search, keyword fallback, profile isolation,
   dedupe, bounds and deletion tests.
3. OCR: validate input and resource bounds, process exit/timeout behavior and
   temporary-file cleanup tests.
4. Integration: verify existing `unified.py` import/search entry points still
   use the same APIs; run focused tests and the repository quality gate.

## Acceptance

- Existing supported document formats remain supported without new mandatory
  packages.
- Old SQLite document indexes remain readable and searchable after opening.
- FTS5 and fallback searches never cross profile boundaries.
- Indexing rejects oversized text deterministically.
- Deleting a document from one profile cannot delete another profile's data.
- The global memory purge also removes matching content from the document index.
- OCR never invokes a network service and rejects oversized/unsupported input.
- Focused tests and CI pass before a PR is considered mergeable.

## Evidence and release status

This document records the implementation contract, not a release approval.
No merge to `main` or `dev-1.1.0` is authorized by this branch.
