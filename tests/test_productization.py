# -*- coding: utf-8 -*-
"""1.2.0 产品化基线：许可证、单版本源、数据目录。"""
import json
import pathlib
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]


class ProductizationTest(unittest.TestCase):
    def test_noncommercial_license_present(self):
        text = (ROOT / "LICENSE").read_text(encoding="utf-8")
        self.assertIn("PolyForm Noncommercial License 1.0.0", text)
        self.assertIn("Required Notice: Copyright 2026", text)
        self.assertIn("Noncommercial Purposes", text)
        self.assertTrue((ROOT / "LICENSE-APACHE-2.0").exists())
        self.assertTrue((ROOT / "NOTICE").exists())
        self.assertTrue((ROOT / "THIRD_PARTY.md").exists())
        self.assertTrue((ROOT / "SECURITY.md").exists())

    def test_version_single_source(self):
        v = json.loads((ROOT / "version.json").read_text(encoding="utf-8"))
        self.assertEqual(v["version"], "1.2.0-dev")
        self.assertIn("1.2.0-dev", (ROOT / "README.txt").read_text(encoding="utf-8"))

    def test_data_dir_is_not_repo_data(self):
        from pai import paths
        self.assertNotEqual(paths.DATA_DIR.resolve(), (ROOT / "data").resolve())
        self.assertTrue(paths.DATA_DIR.exists())


if __name__ == "__main__":
    unittest.main()
