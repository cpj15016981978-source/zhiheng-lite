# -*- coding: utf-8 -*-
import pathlib
import tempfile
import unittest
from unittest import mock

from pai import memory_layers as ML
from pai.memory import Memory


class MemoryLayersProfileIsolationTest(unittest.TestCase):
    def test_layered_memory_is_scoped_and_purge_uses_same_profile_db(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)

            def db_path(profile=None):
                name = profile or "work"
                return root / name / "memory.db"

            with mock.patch.object(ML.PF, "db_path", side_effect=db_path), \
                    mock.patch.object(ML, "BASE", root / "no_legacy_brain"):
                ML.remember("profile", "work-title", "sk-PROFILE-SECRET", profile="work")
                ML.remember("profile", "side-title", "sk-PROFILE-SECRET", profile="side")

                work_db = db_path("work")
                side_db = db_path("side")
                self.assertNotEqual(work_db, side_db)
                self.assertTrue(work_db.exists())
                self.assertTrue(side_db.exists())

                # M2 and the work layered-memory table must share one database.
                m = Memory(str(work_db))
                try:
                    counts = m.purge(r"sk-PROFILE-SECRET")
                    self.assertEqual(counts["memory_layers"], 1)
                    self.assertNotIn("sk-PROFILE-SECRET", ML.read("profile", profile="work"))
                finally:
                    m.close()

                # Purging work must not touch the same text stored under side.
                self.assertIn("sk-PROFILE-SECRET", ML.read("profile", profile="side"))

    def test_explicit_database_override_keeps_prompt_and_purge_aligned(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            custom_db = root / "custom" / "selected.db"

            with mock.patch.object(ML.PF, "db_path", return_value=root / "profile" / "memory.db"), \
                    mock.patch.object(ML, "BASE", root / "no_legacy_brain"):
                ML.remember("profile", "custom", "sk-CUSTOM-SECRET", db_path=custom_db)
                self.assertIn("sk-CUSTOM-SECRET", ML.prompt_block(db_path=custom_db))

                m = Memory(str(custom_db))
                try:
                    counts = m.purge(r"sk-CUSTOM-SECRET")
                    self.assertEqual(counts["memory_layers"], 1)
                finally:
                    m.close()
                self.assertNotIn("sk-CUSTOM-SECRET", ML.prompt_block(db_path=custom_db))

    def test_profile_switch_uses_current_profile_database(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)

            # Exercise the real profile resolver: mocking db_path here would
            # bypass its PAI_PROFILE environment lookup when profile=None.
            with mock.patch.object(ML.PF, "BASE", root), \
                    mock.patch.object(ML, "BASE", root / "no_legacy_brain"), \
                    mock.patch.dict("os.environ", {"PAI_PROFILE": "work"}):
                ML.remember("profile", "work", "work-only")
                self.assertIn("work-only", ML.read("profile"))
                with mock.patch.dict("os.environ", {"PAI_PROFILE": "side"}):
                    self.assertNotIn("work-only", ML.read("profile"))
                    ML.remember("profile", "side", "side-only")
                    self.assertIn("side-only", ML.read("profile"))
                self.assertIn("work-only", ML.read("profile"))
                self.assertNotIn("side-only", ML.read("profile"))

    def test_non_work_profile_does_not_import_global_legacy_markdown(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            legacy = root / "brain"
            legacy.mkdir()
            (legacy / "profile.md").write_text("legacy-private-text", encoding="utf-8")

            def db_path(profile=None):
                name = profile or "work"
                return root / name / "memory.db"

            with mock.patch.object(ML.PF, "db_path", side_effect=db_path), \
                    mock.patch.object(ML, "BASE", legacy):
                self.assertNotIn("legacy-private-text", ML.read("profile", profile="side"))
                self.assertIn("legacy-private-text", ML.read("profile", profile="work"))


if __name__ == "__main__":
    unittest.main()
