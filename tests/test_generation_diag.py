# -*- coding: utf-8 -*-
"""item5：可关闭的匿名生成计时诊断 + 计数回归。"""
import io
import json
import os
import pathlib
import unittest
from contextlib import redirect_stderr
from unittest import mock

from pai import generation_diag as GD


class GenerationDiagTest(unittest.TestCase):
    def test_disabled_is_silent_and_ids_are_anonymous(self):
        with mock.patch.dict(os.environ, {"PAI_GEN_DIAG": "0"}):
            buf = io.StringIO()
            with redirect_stderr(buf):
                gid = GD.new_id()
                GD.start(gid, "sse", "m")
                GD.mark(gid, "first_token")
                GD.finish(gid)
            self.assertEqual(buf.getvalue(), "")
            self.assertTrue(gid.startswith("gen-"))
            self.assertNotIn("133", gid)

    def test_enabled_emits_stage_timings_without_content(self):
        with mock.patch.dict(os.environ, {"PAI_GEN_DIAG": "1"}):
            buf = io.StringIO()
            with redirect_stderr(buf):
                gid = GD.new_id()
                GD.start(gid, "sse", "mock")
                GD.mark(gid, "context_start")
                GD.mark(gid, "first_token", queue_ms=3)
                GD.finish(gid)
            rows = [json.loads(x) for x in buf.getvalue().splitlines() if x.strip()]
            self.assertEqual(rows[0]["gen"], gid)
            self.assertEqual(rows[0]["stage"], "start")
            self.assertIn("first_token", [r["stage"] for r in rows])
            self.assertTrue(all("text" not in r and "prompt" not in r and "session" not in r
                                for r in rows))
            self.assertTrue(all(isinstance(r["ms"], (int, float)) for r in rows))

    def test_webapp_wires_all_paths_and_frontend_marker(self):
        root = pathlib.Path(__file__).resolve().parents[1]
        web = (root / "webapp.py").read_text(encoding="utf-8")
        html = (root / "web" / "chat.html").read_text(encoding="utf-8")
        self.assertIn('GD.start(gid, "sse"', web)
        self.assertIn('GD.start(gid, "chat"', web)
        self.assertIn("on_stage=lambda stage: GD.mark(gid, stage)", web)
        self.assertIn("performance.mark('zh-first-token')", html)


if __name__ == "__main__":
    unittest.main()
