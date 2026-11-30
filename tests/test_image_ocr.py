# -*- coding: utf-8 -*-
import unittest
from unittest import mock

from pai import image_ocr as OCR


class ImageOcrTest(unittest.TestCase):
    def test_empty_image_rejected(self):
        with self.assertRaises(OCR.OcrError):
            OCR.extract(b"")

    def test_non_bytes_rejected(self):
        with self.assertRaises(OCR.OcrError):
            OCR.extract("not image data")

    def test_oversized_image_rejected_before_subprocess(self):
        with mock.patch.object(OCR.subprocess, "run") as run:
            with self.assertRaises(OCR.OcrError):
                OCR.extract(b"x" * (OCR.MAX_BYTES + 1))
            run.assert_not_called()

    def test_unsupported_suffix_rejected_before_subprocess(self):
        with mock.patch.object(OCR.subprocess, "run") as run:
            with self.assertRaises(OCR.OcrError):
                OCR.extract(b"image", ".exe")
            run.assert_not_called()

    def test_nonzero_engine_exit_is_not_reported_as_empty_success(self):
        with mock.patch.object(
            OCR.subprocess, "run",
            return_value=mock.Mock(returncode=1, stderr=b"failure", stdout=b""),
        ):
            with self.assertRaisesRegex(OCR.OcrError, "引擎执行失败"):
                OCR.extract(b"image", ".png")

    def test_output_is_bounded_and_temp_files_are_removed(self):
        paths = []

        def fake_run(command, env, **kwargs):
            paths.extend([env["IMG"], env["OUT"]])
            with open(env["OUT"], "w", encoding="utf-8") as stream:
                stream.write("字" * (OCR.MAX_TEXT + 50))
            return mock.Mock(returncode=0)

        with mock.patch.object(OCR.subprocess, "run", side_effect=fake_run):
            result = OCR.extract(b"image", ".png")
        self.assertEqual(len(result), OCR.MAX_TEXT)
        import os
        self.assertTrue(paths)
        self.assertTrue(all(not os.path.exists(path) for path in paths))

    def test_tesseract_backend_reports_missing_optional_dependency(self):
        import sys
        with mock.patch.dict(sys.modules, {"pytesseract": None, "PIL": None}):
            with self.assertRaisesRegex(OCR.OcrError, "requirements-ocr.txt"):
                OCR.extract(b"image", ".png", backend="tesseract")

    def test_tesseract_backend_audits_metadata_not_ocr_text(self):
        with mock.patch.object(OCR, "_extract_tesseract", return_value="OCR秘密文字"), \
             mock.patch("pai.exec_guard.audit") as audit:
            self.assertEqual("OCR秘密文字", OCR.extract(
                b"image", ".png", backend="tesseract", lang="eng"))
        self.assertTrue(audit.called)
        self.assertNotIn("OCR秘密文字", repr(audit.call_args))

    def test_unknown_backend_rejected(self):
        with self.assertRaisesRegex(OCR.OcrError, "未知 OCR 后端"):
            OCR.extract(b"image", ".png", backend="remote")

    def test_timeout_is_reported_and_temp_files_are_removed(self):
        paths = []

        def fake_timeout(command, env, **kwargs):
            paths.extend([env["IMG"], env["OUT"]])
            raise OCR.subprocess.TimeoutExpired(command, 60)

        with mock.patch.object(OCR.subprocess, "run", side_effect=fake_timeout):
            with self.assertRaisesRegex(OCR.OcrError, "超时"):
                OCR.extract(b"image", ".png")
        import os
        self.assertTrue(paths)
        self.assertTrue(all(not os.path.exists(path) for path in paths))


if __name__ == "__main__":
    unittest.main(verbosity=2)
