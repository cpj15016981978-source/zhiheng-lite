# -*- coding: utf-8 -*-
import pathlib
import tempfile
import unittest
from contextlib import ExitStack
from unittest import mock

from pai import ocrmypdf_adapter as OA


class OcrPdfAdapterTest(unittest.TestCase):
    def test_rejects_non_pdf_and_same_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = pathlib.Path(tmp) / "source.txt"
            source.write_text("x")
            with self.assertRaises(OA.OcrPdfError):
                OA.ocr_pdf(source, pathlib.Path(tmp) / "out.pdf")
            pdf = pathlib.Path(tmp) / "source.pdf"
            pdf.write_bytes(b"%PDF-1.4 fake")
            with self.assertRaises(OA.OcrPdfError):
                OA.ocr_pdf(pdf, pdf)

    def test_missing_ocrmypdf_binary_is_explicit(self):
        with tempfile.TemporaryDirectory() as tmp:
            pdf = pathlib.Path(tmp) / "source.pdf"
            pdf.write_bytes(b"%PDF-1.4 fake")
            with mock.patch.object(OA.shutil, "which", return_value=None):
                with self.assertRaisesRegex(OA.OcrPdfError, "未安装 OCRmyPDF"):
                    OA.ocr_pdf(pdf, pathlib.Path(tmp) / "out.pdf")

    def test_success_records_metadata_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            pdf = pathlib.Path(tmp) / "source.pdf"
            out = pathlib.Path(tmp) / "out.pdf"
            pdf.write_bytes(b"%PDF-1.4 private source")
            def fake_run(command, **kwargs):
                out.write_bytes(b"%PDF-1.4 searchable")
                return mock.Mock(returncode=0)
            with ExitStack() as stack:
                stack.enter_context(mock.patch.object(OA.shutil, "which", return_value="/usr/bin/ocrmypdf"))
                stack.enter_context(mock.patch.object(OA.subprocess, "run", side_effect=fake_run))
                audit = stack.enter_context(mock.patch("pai.exec_guard.audit"))
                OA.ocr_pdf(pdf, out)
            self.assertTrue(audit.called)
            self.assertNotIn("private source", repr(audit.call_args))

    def test_nonzero_exit_removes_partial_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            pdf = pathlib.Path(tmp) / "source.pdf"
            out = pathlib.Path(tmp) / "out.pdf"
            pdf.write_bytes(b"%PDF-1.4 fake")
            def fake_run(command, **kwargs):
                out.write_bytes(b"partial")
                return mock.Mock(returncode=2)
            with ExitStack() as stack:
                stack.enter_context(mock.patch.object(OA.shutil, "which", return_value="/usr/bin/ocrmypdf"))
                stack.enter_context(mock.patch.object(OA.subprocess, "run", side_effect=fake_run))
                with self.assertRaisesRegex(OA.OcrPdfError, "退出码 2"):
                    OA.ocr_pdf(pdf, out)
            self.assertFalse(out.exists())

    def test_timeout_removes_partial_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            pdf = pathlib.Path(tmp) / "source.pdf"
            out = pathlib.Path(tmp) / "out.pdf"
            pdf.write_bytes(b"%PDF-1.4 fake")
            def fake_timeout(command, **kwargs):
                out.write_bytes(b"partial")
                raise OA.subprocess.TimeoutExpired(command, 1)
            with ExitStack() as stack:
                stack.enter_context(mock.patch.object(OA.shutil, "which", return_value="/usr/bin/ocrmypdf"))
                stack.enter_context(mock.patch.object(OA.subprocess, "run", side_effect=fake_timeout))
                with self.assertRaisesRegex(OA.OcrPdfError, "超时"):
                    OA.ocr_pdf(pdf, out)
            self.assertFalse(out.exists())

    def test_success_records_local_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            pdf = pathlib.Path(tmp) / "source.pdf"
            out = pathlib.Path(tmp) / "out.pdf"
            pdf.write_bytes(b"%PDF-1.4 fake")
            def fake_run(command, **kwargs):
                out.write_bytes(b"%PDF-1.4 searchable")
                return mock.Mock(returncode=0)
            with ExitStack() as stack:
                stack.enter_context(mock.patch.object(OA.shutil, "which", return_value="/usr/bin/ocrmypdf"))
                stack.enter_context(mock.patch.object(OA.subprocess, "run", side_effect=fake_run))
                result = OA.ocr_pdf(pdf, out)
            # resolve() may canonicalize Windows 8.3 paths (RUNNER~1 vs runneradmin).
            self.assertEqual(out.resolve(), pathlib.Path(result))
            self.assertTrue(out.is_file())


if __name__ == "__main__":
    unittest.main(verbosity=2)
