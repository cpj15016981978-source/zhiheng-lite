# -*- coding: utf-8 -*-
import json, os, pathlib, tempfile, unittest
from pai import privacy_mode as PM
from pai import network_policy as NP

class PrivacyModeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.old = PM.FILE
        self.old_flag = NP.FLAG
        self.old_off = os.environ.get("PAI_OFFLINE")
        PM.FILE = self.tmp / "privacy_mode.json"
        NP.FLAG = self.tmp / "network_policy.json"

    def tearDown(self):
        PM.FILE = self.old
        NP.FLAG = self.old_flag
        if self.old_off is None: os.environ.pop("PAI_OFFLINE", None)
        else: os.environ["PAI_OFFLINE"] = self.old_off

    def test_default_is_explicit_compat(self):
        self.assertEqual("explicit_cloud", PM.status()["mode"])
        self.assertTrue(PM.allows_cloud("deepseek"))

    def test_local_only_disallows_cloud(self):
        PM.set_mode("local_only")
        self.assertFalse(PM.allows_cloud("deepseek"))
        self.assertTrue(PM.allows_cloud("ollama"))

    def test_explicit_cloud_allows_cloud(self):
        PM.set_mode("explicit_cloud")
        self.assertTrue(PM.allows_cloud("deepseek"))

    def test_bad_mode_rejected(self):
        with self.assertRaises(ValueError):
            PM.set_mode("private_magic")


class MemoryPrivacyTest(unittest.TestCase):
    def test_encrypted_export_removes_plaintext_zip(self):
        import os, pathlib, tempfile
        from pai import memory_privacy as MP
        from pai import paths
        old = paths.DATA_DIR
        paths.DATA_DIR = pathlib.Path(tempfile.mkdtemp())
        try:
            (paths.DATA_DIR / "memory.db").write_bytes(b"SQLite format 3\\x00fake")
            out = MP.export_encrypted()
            self.assertTrue(out["ok"])
            p = pathlib.Path(out["path"])
            self.assertTrue(p.is_file())
            self.assertEqual(p.suffix, ".zhbackup")
            # plaintext backup zip should not remain
            self.assertFalse(list((paths.DATA_DIR / "backups").glob("qingniao-*.zip")))
        finally:
            paths.DATA_DIR = old
