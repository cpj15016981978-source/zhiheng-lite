"""Cross-platform checks for the Windows upgrade preflight contract.

The installer itself needs Windows. Only the isolated backup entrypoint is
executed here, using a disposable database and local bundled application code.
"""
import ast
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
import zipfile


ROOT = Path(__file__).resolve().parents[1]
INSTALLER = ROOT / "packaging" / "install_zhiheng.ps1"


class DesktopUpgradePreflightTest(unittest.TestCase):
    def setUp(self):
        self.script = INSTALLER.read_text(encoding="utf-8-sig")

    def test_incoming_runtime_and_backup_checked_before_any_target_write(self):
        self.assertTrue(INSTALLER.read_bytes().startswith(b"\xef\xbb\xbf"))
        package_check = self.script.index('& $PackagePy -I -B -c "import webview, pystray, PIL"')
        preflight_failure = self.script.index("if ($PreflightExit -ne 0)")
        backup = self.script.index("& $PackagePy -I -B -c $BackupCode $AppSrc")
        backup_failure = self.script.index("if ($BackupExit -ne 0)")
        create_target = self.script.index("New-Item -ItemType Directory -Force -Path $Target")
        copy_runtime = self.script.index("robocopy $PySrc $TargetPythonDir")
        self.assertEqual(sorted((package_check, preflight_failure, backup, backup_failure,
                                 create_target, copy_runtime)),
                         [package_check, preflight_failure, backup, backup_failure,
                          create_target, copy_runtime])
        self.assertNotIn("Push-Location $Target", self.script)
        self.assertIn("安装包 Python 与目标目录重叠", self.script)
        self.assertIn("安装包内含 data 目录", self.script)

    def test_exact_backup_entrypoint_copies_isolated_sqlite(self):
        code = re.search(r"^ *\$BackupCode = '([^']+)'$", self.script, re.M)[1]
        with TemporaryDirectory() as scratch:
            data = Path(scratch) / "data"
            data.mkdir()
            dbpath = data / "sentinel.db"
            with sqlite3.connect(dbpath) as db:
                db.execute("CREATE TABLE sentinel(value TEXT)")
                db.execute("INSERT INTO sentinel VALUES ('fixture-only')")
            cp = subprocess.run(
                [sys.executable, "-I", "-B", "-c", code, str(ROOT)],
                cwd=scratch, env={**os.environ, "PAI_DATA_DIR": str(data)},
                capture_output=True, text=True, check=True, timeout=20,
            )
            output = ast.literal_eval(cp.stdout.strip())
            built = Path(output["path"]).resolve()
            self.assertEqual(built.parent, (data / "backups").resolve())
            with zipfile.ZipFile(built) as archive:
                self.assertIsNone(archive.testzip())
                bytes_ = archive.read("data/sentinel.db")
            copied = Path(scratch) / "copied.db"
            copied.write_bytes(bytes_)
            with sqlite3.connect(copied) as db:
                self.assertEqual(db.execute("SELECT value FROM sentinel").fetchone()[0], "fixture-only")
