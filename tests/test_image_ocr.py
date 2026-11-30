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


if __name__ == "__main__":
    unittest.main(verbosity=2)
