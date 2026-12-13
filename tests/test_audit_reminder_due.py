"""Reminder acquisition must use the latest schedule in its claim transaction."""
import datetime
import pathlib
import sqlite3
import tempfile
import unittest
from unittest import mock

from pai import unified as U


class AuditReminderDueTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = pathlib.Path(tmp.name) / "tasks.db"
        local = mock.patch.object(U, "DB", self.db)
        local.start()
        self.addCleanup(local.stop)
        self.now = datetime.datetime(2026, 1, 15, 9, 15)
        self.assertIn("已加", U.add_task("09:00", "synthetic", name="fixture"))

    def test_rescheduled_after_scan_is_not_claimed_before_new_time(self):
        actual_due = U.due

        def scan_then_reschedule(now):
            candidates = actual_due(now)
            self.assertEqual([candidate[0] for candidate in candidates], [1])
            self.assertIn("已更新", U.update_task(1, time_str="10:00", prompt="updated"))
            return candidates

        with mock.patch.object(U, "due", side_effect=scan_then_reschedule):
            self.assertEqual(U.claim_due(now=self.now, owner="fixture"), [])
        self.assertIsNone(U.run_state(1, now=self.now))

        at_new_time = self.now.replace(hour=10, minute=0)
        claims = U.claim_due(now=at_new_time, owner="fixture")
        self.assertEqual([(claim["rid"], claim["prompt"]) for claim in claims],
                         [(1, "updated")])
        self.assertEqual(U.claim_due(now=at_new_time, owner="fixture"), [])

    def test_schedule_cannot_change_between_revalidation_and_claim(self):
        actual_claim = U._claim_one

        def attempt_parallel_edit(connection, mem, reminder, day, now, owner):
            competing = sqlite3.connect(str(self.db), timeout=0)
            try:
                with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                    with competing:
                        competing.execute("UPDATE reminders SET time_str=? WHERE id=?",
                                          ("10:00", reminder["id"]))
            finally:
                competing.close()
            return actual_claim(connection, mem, reminder, day, now, owner)

        with mock.patch.object(U, "_claim_one", side_effect=attempt_parallel_edit):
            claims = U.claim_due(now=self.now, owner="fixture")
        self.assertEqual([claim["rid"] for claim in claims], [1])
        self.assertIn("已更新", U.update_task(1, time_str="10:00"))
