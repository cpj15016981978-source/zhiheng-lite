import unittest

from pai.r4_prior_execution_reviews import ApprovalBinding, PriorExecutionReview
from pai.r4_web_approval import build_windows_approval_ingress
from pai.r4_windows_identity import WindowsRecoveryIdentity, _local_account


class FakeWindows:
    interactive = "S-1-5-21-1"
    verified = "S-1-5-21-1"

    def interactive_sid(self):
        return self.interactive

    def reauthenticate_sid(self, title, detail):
        self.prompt = (title, detail)
        return self.verified


class WindowsIdentityTest(unittest.TestCase):
    def setUp(self):
        self.backend = FakeWindows()
        self.identity = WindowsRecoveryIdentity("S-1-5-21-1", self.backend)

    def test_identity_comes_from_the_interactive_sid_not_request_headers(self):
        self.assertEqual(self.identity.operator({"X-User": "different"}), "S-1-5-21-1")
        self.assertTrue(self.identity.verify("S-1-5-21-1", "test", "test"))
        self.backend.interactive = "S-1-5-21-2"
        self.assertIsNone(self.identity.operator({}))
        self.assertFalse(self.identity.verify("S-1-5-21-1", "test", "test"))

    def test_cancel_or_other_account_denies(self):
        for sid in (None, "S-1-5-21-2"):
            with self.subTest(sid=sid):
                self.backend.verified = sid
                self.assertFalse(self.identity.verify("S-1-5-21-1", "test", "test"))

    def test_review_prompt_binds_the_reference_and_verdict(self):
        record = PriorExecutionReview("rev", ApprovalBinding("p1", "j1", 4, 3, 10),
                                     "S-1-5-21-1", "evidence:log-1", "safe_to_retry", "unused")
        self.assertTrue(self.identity.confirm_prior_review(record))
        self.assertIn("evidence:log-1", self.backend.prompt[1])
        self.assertIn("safe_to_retry", self.backend.prompt[1])
        self.assertIn("4 / 3 / 10", self.backend.prompt[1])

    def test_factory_wires_identity_and_secondary_verification(self):
        ingress = build_windows_approval_ingress("S-1-5-21-1", lambda: None, lambda *args: None,
                                                 backend=self.backend)
        self.assertEqual(ingress.authenticated_operator({}), "S-1-5-21-1")
        self.assertTrue(ingress.reauthenticate_operator("S-1-5-21-1", "test", "test"))
        with self.assertRaises(ValueError):
            build_windows_approval_ingress("untrusted-name", lambda: None, lambda *args: None,
                                           backend=self.backend)

    def test_only_local_accounts_are_supported(self):
        self.assertEqual(_local_account("user", "", "MACHINE"), "user")
        self.assertEqual(_local_account("MACHINE\\user", "", "MACHINE"), "user")
        self.assertEqual(_local_account("user", ".", "MACHINE"), "user")
        self.assertIsNone(_local_account("company\\user", "", "MACHINE"))
        self.assertIsNone(_local_account("user@company.example", "", "MACHINE"))
        self.assertIsNone(_local_account("", ".", "MACHINE"))


if __name__ == "__main__":
    unittest.main()
