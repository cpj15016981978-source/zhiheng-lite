# -*- coding: utf-8 -*-
"""UI regression: user messages must never render the AI activity card."""
import pathlib
import unittest


class ActivityRenderTest(unittest.TestCase):
    def test_activity_is_assistant_only(self):
        html = (pathlib.Path(__file__).resolve().parents[1] / "web" / "chat.html").read_text(encoding="utf-8")
        self.assertIn("function activityHtml(m)", html)
        self.assertIn("m.role !== 'ai'", html)

    def test_activity_is_inserted_for_messages(self):
        html = (pathlib.Path(__file__).resolve().parents[1] / "web" / "chat.html").read_text(encoding="utf-8")
        self.assertIn("activityHtml(m)", html)


if __name__ == "__main__":
    unittest.main()
