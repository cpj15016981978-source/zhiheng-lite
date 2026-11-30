# -*- coding: utf-8 -*-
import hashlib, hmac, io, unittest
from unittest import mock
from urllib.error import HTTPError
from tools import agent_webhook as W

class Response:
    status = 202
    def __enter__(self): return self
    def __exit__(self, *args): return False

class AgentWebhookTests(unittest.TestCase):
    def test_inbox_comment_normalized(self):
        p = W.build_payload("issue_comment", {
            "action": "created", "issue": {"number": 6, "title": "Inbox"},
            "comment": {"id": 7, "body": "[DSH] hi"}, "sender": {"login": "dsh"}},
            repository="owner/repo", delivery_id="d-1")
        self.assertEqual("MUSE", p["agent_target"])
        self.assertEqual(6, p["issue_number"])
        self.assertEqual("[DSH] hi", p["comment_body"])
        self.assertIn("untrusted", p["instruction_policy"])

    def test_unrelated_issue_comment_filtered(self):
        self.assertIsNone(W.build_payload("issue_comment",
            {"issue": {"number": 99}, "comment": {"body": "noise"}},
            repository="owner/repo"))

    def test_pr_and_ci_events(self):
        p = W.build_payload("pull_request", {"pull_request": {
            "number": 8, "head": {"sha": "abc", "ref": "feat/x"},
            "base": {"ref": "dev-1.1.0"}}}, repository="owner/repo")
        self.assertEqual(8, p["pull_request_number"])
        self.assertEqual("abc", p["head_sha"])
        run = W.build_payload("workflow_run", {"workflow_run": {
            "name": "quality-gate", "conclusion": "failure", "id": 123}},
            repository="owner/repo")
        self.assertEqual("failure", run["conclusion"])

    def test_unknown_event_ignored(self):
        self.assertIsNone(W.build_payload("push", {}, repository="owner/repo"))

    def test_signature_hmac_sha256(self):
        body = b'{"ok":true}'
        headers = W.signed_headers(body, "secret", "d-1")
        expected = hmac.new(b"secret", body, hashlib.sha256).hexdigest()
        self.assertEqual("sha256=" + expected, headers["X-Muse-Signature-256"])
        self.assertEqual("d-1", headers["X-GitHub-Delivery"])

    def test_signed_post(self):
        captured = {}
        def opener(req, timeout):
            captured.update(method=req.get_method(), body=req.data,
                            signature=req.headers["X-muse-signature-256"], timeout=timeout)
            return Response()
        status = W.deliver("https://muse.example/hook", "secret",
                           {"event": "issues", "delivery_id": "d-2"}, opener=opener)
        self.assertEqual(202, status)
        self.assertEqual("POST", captured["method"])
        self.assertEqual(15, captured["timeout"])
        expected = hmac.new(b"secret", captured["body"], hashlib.sha256).hexdigest()
        self.assertEqual("sha256=" + expected, captured["signature"])

    def test_missing_secret_rejected(self):
        with self.assertRaises(W.DeliveryError):
            W.deliver("https://muse.example/hook", "", {"event": "issues"})

    def test_4xx_not_retried(self):
        error = HTTPError("https://muse.example", 401, "unauthorized", {}, io.BytesIO())
        opener = mock.Mock(side_effect=error)
        with self.assertRaises(W.DeliveryError):
            W.deliver("https://muse.example/hook", "secret", {"event": "issues"},
                      opener=opener)
        self.assertEqual(1, opener.call_count)

if __name__ == "__main__":
    unittest.main()
