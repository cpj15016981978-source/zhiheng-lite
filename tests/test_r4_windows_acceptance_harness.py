import unittest
from unittest.mock import patch

from r4_windows_acceptance import accept


class FakeWindowsBackend:
    sid = "S-1-5-21-1"

    def __init__(self):
        self.results = iter((None, self.sid, None, self.sid, self.sid))
        self.titles = []

    def interactive_sid(self):
        return self.sid

    def reauthenticate_sid(self, title, detail):
        self.titles.append(title)
        return next(self.results)


class WindowsAcceptanceHarnessTest(unittest.TestCase):
    def test_isolated_harness_control_flow_without_native_windows(self):
        fake = FakeWindowsBackend()
        with patch("builtins.print"):
            accept(fake, confirm=lambda title, detail, *, require_native: require_native)
        self.assertEqual(fake.titles, [
            "R4 上次执行人工核验", "R4 上次执行人工核验",
            "R4 审批人重新验证", "R4 审批人重新验证", "R4 上次执行人工核验",
        ])
