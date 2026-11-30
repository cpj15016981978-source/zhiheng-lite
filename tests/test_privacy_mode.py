# -*- coding: utf-8 -*-
import json
import os
import pathlib
import shutil
import tempfile
import unittest

from pai import privacy_mode as PM
from pai import network_policy as NP
from pai import offline as OFF


class PrivacyModeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.old_file = PM.FILE
        self.old_flag = NP.FLAG
        self.old_off = os.environ.get("PAI_OFFLINE")
        PM.FILE = self.tmp / "privacy_mode.json"
        NP.FLAG = self.tmp / "network_policy.json"
        os.environ["PAI_OFFLINE"] = "0"

    def tearDown(self):
        PM.FILE = self.old_file
        NP.FLAG = self.old_flag
        if self.old_off is None:
            os.environ.pop("PAI_OFFLINE", None)
        else:
            os.environ["PAI_OFFLINE"] = self.old_off
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_missing_config_defaults_privacy_first(self):
        self.assertEqual("privacy_first", PM.status()["mode"])
        self.assertFalse(PM.allows_cloud("deepseek"))
        self.assertTrue(PM.allows_cloud("ollama"))

    def test_legacy_explicit_cloud_is_not_consent(self):
        PM.FILE.write_text(json.dumps({"mode": "explicit_cloud"}), encoding="utf-8")
        self.assertEqual("privacy_first", PM.status()["mode"])
        self.assertFalse(PM.allows_cloud("deepseek"))

    def test_corrupt_config_fails_closed(self):
        PM.FILE.write_text("{broken", encoding="utf-8")
        self.assertEqual("privacy_first", PM.status()["mode"])
        self.assertFalse(PM.allows_cloud("deepseek"))

    def test_local_only_disallows_cloud_but_keeps_local(self):
        PM.set_mode("local_only")
        self.assertFalse(PM.allows_cloud("deepseek"))
        self.assertTrue(PM.allows_cloud("ollama"))

    def test_explicit_cloud_requires_persisted_confirmation(self):
        PM.set_mode("explicit_cloud")
        data = json.loads(PM.FILE.read_text(encoding="utf-8"))
        self.assertIs(data["explicit_cloud_confirmed"], True)
        self.assertTrue(PM.allows_cloud("deepseek"))

    def test_all_cloud_services_share_privacy_gate(self):
        for service in ("cloud_model", "vision", "web_search", "browser",
                        "asr", "mail", "calendar", "router_vision"):
            self.assertFalse(OFF.is_allowed(service), service)
        for service in ("mock", "ollama", "vosk", "local_model"):
            self.assertTrue(OFF.is_allowed(service), service)

    def test_explicit_cloud_still_respects_offline_gate(self):
        PM.set_mode("explicit_cloud")
        self.assertTrue(OFF.is_allowed("vision"))
        os.environ["PAI_OFFLINE"] = "1"
        self.assertFalse(OFF.is_allowed("vision"))
        self.assertTrue(OFF.is_allowed("ollama"))

    def test_bad_mode_rejected(self):
        with self.assertRaises(ValueError):
            PM.set_mode("private_magic")


class MemoryPrivacyTest(unittest.TestCase):
    def test_encrypted_export_removes_plaintext_zip(self):
        from pai import memory_privacy as MP
        from pai import paths
        old = paths.DATA_DIR
        paths.DATA_DIR = pathlib.Path(tempfile.mkdtemp())
        try:
            (paths.DATA_DIR / "memory.db").write_bytes(b"SQLite format 3\x00fake")
            out = MP.export_encrypted()
            self.assertTrue(out["ok"])
            backup = pathlib.Path(out["path"])
            self.assertTrue(backup.is_file())
            self.assertEqual(backup.suffix, ".zhbackup")
            self.assertFalse(list((paths.DATA_DIR / "backups").glob("qingniao-*.zip")))
        finally:
            paths.DATA_DIR = old
