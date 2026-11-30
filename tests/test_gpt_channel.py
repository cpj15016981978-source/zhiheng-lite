# -*- coding: utf-8 -*-
import json
import pathlib
import tempfile
import unittest
from unittest import mock

from tools import gpt_channel as C


class GptChannelTest(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.p = mock.patch.object(C, "STATE_DIR", pathlib.Path(self.td.name))
        self.p.start()

    def tearDown(self):
        self.p.stop()
        self.td.cleanup()

    def test_parse_protocol(self):
        self.assertEqual(("GPT", "Decision: A"), C.parse_message("[GPT]\nDecision: A"))
        self.assertEqual(("DSH", "ok"), C.parse_message("\n[DSH]:\nok"))
        self.assertEqual(("GPT", "[TASK: S1]"), C.parse_message("[GPT → DSH] [TASK: S1]"))
        self.assertEqual(("DSH", "[STATUS: READY_FOR_REVIEW]"), C.parse_message("[DSH → GPT] [STATUS: READY_FOR_REVIEW]"))
        self.assertEqual(("MUSE", "[HANDSHAKE]"), C.parse_message("[MUSE → GPT] [HANDSHAKE]"))
        self.assertEqual(("GPT", "[TASK: MUSE-POLL-01]"), C.parse_message("[GPT → MUSE] [TASK: MUSE-POLL-01]"))
        self.assertEqual((None, "hello"), C.parse_message("hello"))

    def test_pull_is_idempotent(self):
        rows = [{"id": 1, "body": "[GPT]\nDecision: A", "user": {"login": "gpt"},
                 "created_at": "2026-11-30T00:00:00Z", "html_url": "u1"},
                {"id": 2, "body": "[DSH]\nok", "user": {"login": "dsh"},
                 "created_at": "2026-11-30T00:01:00Z", "html_url": "u2"}]
        with mock.patch.object(C, "_request", return_value=rows) as req:
            first = C.pull("o/r", 1)
            second = C.pull("o/r", 1)
        self.assertEqual([1, 2], [x["id"] for x in first])
        self.assertEqual([], second)
        self.assertTrue((pathlib.Path(self.td.name) / "o__r" / "1" / "comments.jsonl").is_file())
        self.assertEqual(2, len(req.call_args_list))

    def test_post_requires_token_but_dry_run_does_not(self):
        with self.assertRaises(C.ChannelError):
            C.post("o/r", 1, "hello")
        out = C.post("o/r", 1, "hello", dry_run=True)
        self.assertEqual("[DSH → GPT]\nhello", out["body"])

    def test_post_payload_prefix(self):
        with mock.patch.object(C, "_request", return_value={"id": 9, "html_url": "u"}) as req:
            out = C.post("o/r", 1, "Decision: A", token="t")
        self.assertEqual(9, out["id"])
        body = req.call_args.kwargs["payload"]["body"]
        self.assertTrue(body.startswith("[DSH → GPT]\n"))
        self.assertIn("Decision: A", body)


if __name__ == "__main__":
    unittest.main()
