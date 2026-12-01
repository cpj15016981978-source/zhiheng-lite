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
        # 独立 [MUSE] 前缀：不只依赖 [MUSE → GPT] 覆盖
        self.assertEqual(("MUSE", "[HANDSHAKE]"), C.parse_message("[MUSE] [HANDSHAKE]"))
        self.assertEqual(("MUSE", "ready"), C.parse_message("[MUSE]:\nready"))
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

    def test_muse_marker_pull_dedupe_and_status(self):
        body = "[MUSE → GPT] [HANDSHAKE]\nready"
        rows = [{"id": 11, "body": body,
                 "user": {"login": "muse"}, "created_at": "2026-12-01T00:00:00Z",
                 "html_url": "u11"}]
        with mock.patch.object(C, "_request", return_value=rows):
            pulled = C.pull("o/r", 1)
            self.assertEqual([], C.pull("o/r", 1))
        # 直接断言 pull 返回对象本身，而非只检查落盘 JSONL
        self.assertEqual(1, len(pulled))
        msg = pulled[0]
        self.assertEqual(11, msg["id"])
        self.assertEqual("muse", msg["sender"])
        self.assertEqual("u11", msg["url"])
        self.assertEqual(body, msg["body"])
        self.assertEqual("MUSE", msg["role"])
        st = C.status("o/r", 1)
        self.assertEqual({"MUSE": 1}, st["roles"])
        saved = (pathlib.Path(self.td.name) / "o__r" / "1" / "comments.jsonl").read_text(encoding="utf-8")
        self.assertIn('"sender": "muse"', saved)
        self.assertIn('"url": "u11"', saved)

    def test_reclassify_historical_unknown_muse(self):
        d = pathlib.Path(self.td.name) / "o__r" / "2"
        d.mkdir(parents=True)
        (d / "comments.jsonl").write_text(json.dumps({
            "id": 12, "role": "UNKNOWN", "body": "[MUSE → GPT]\nready",
            "user": "muse", "url": "u12"}, ensure_ascii=False) + "\n", encoding="utf-8")
        out = C.reclassify("o/r", 2)
        self.assertEqual(1, out["changed"])
        self.assertEqual({"MUSE": 1}, C.status("o/r", 2)["roles"])

    def test_post_never_writes_as_muse(self):
        with mock.patch.object(C, "_request", return_value={"id": 13, "html_url": "u"}) as req:
            C.post("o/r", 1, "[MUSE → GPT] fake", token="t")
        self.assertTrue(req.call_args.kwargs["payload"]["body"].startswith("[DSH → GPT]\n"))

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
