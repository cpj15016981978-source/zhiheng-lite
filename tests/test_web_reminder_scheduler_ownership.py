"""The Web server owns its reminder loop, not a second cron that outlives it."""
import datetime
import importlib.util
import os
import sqlite3
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from pai import job_worker as W, unified as U
import webapp


@unittest.skipUnless(importlib.util.find_spec("apscheduler"), "requires APScheduler")
class WebReminderSchedulerOwnershipTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.next_db = root / "next-legacy-fixture.db"
        self.root = root
        self.enterContext(patch.object(W, "_SCHED", None))
        self.enterContext(patch.object(W, "_THREAD", None))
        self.enterContext(patch.dict(os.environ, {
            "PAI_JOB_RUNNER": "on", "PAI_JOB_WORKER": "on"}))
        for owner, method in (
            (W, "ensure_daily_job"), (W, "ensure_daily_brief"), (W, "run_forever"),
            (webapp.PA, "run_background"), (webapp.JR, "start_audit_projection"),
            (webapp.JR, "stop_audit_projection"), (webapp.Memory, "dedupe"),
        ):
            self.enterContext(patch.object(owner, method, return_value=None))
        self.addCleanup(self._stop_scheduler)

    def _stop_scheduler(self):
        scheduler = W._SCHED
        if scheduler is not None and scheduler.running:
            scheduler.shutdown(wait=True)

    def test_standalone_scheduler_keeps_the_reminder_fallback(self):
        scheduler = W.start_scheduler()
        self.assertIsNotNone(scheduler)
        self.assertIs(scheduler.get_job("user-reminders").func, W.run_due_reminders)

    def test_web_loop_still_delivers_a_due_reminder_to_its_inbox(self):
        from types import SimpleNamespace

        now = datetime.datetime(2026, 1, 15, 10, 30)
        seen = []
        scanned = threading.Event()
        run_once = U.run_due_once

        def scan(memory):
            seen.append(run_once(memory, now=now))
            scanned.set()

        with patch.object(U, "DB", self.root / "active-tasks.db"), \
             patch.object(U, "run_due_once", side_effect=scan), \
             patch.dict("sys.modules", {"winsound": SimpleNamespace(
                 MessageBeep=lambda *_: None, MB_ICONASTERISK=0)}), \
             patch("pai.exec_guard.audit"):
            self.assertIn("已加", U.add_task("10:29", "synthetic reminder"))
            srv, thread = webapp.start(port=0, db_path=str(self.root / "memory.db"), quiet=True)
            try:
                self.assertTrue(scanned.wait(4))
                self.assertEqual(seen[0]["delivered"], 1)
                memory = srv.reminder.mem
                # The test thread owns this read, not the Web or reminder thread.
                # Release it before shutdown and before TemporaryDirectory cleanup.
                with memory.lease() as lease:
                    probe = lease.conn
                    self.assertEqual([r["message"] for r in memory.read_outbox()],
                                     ["synthetic reminder"])
                with self.assertRaisesRegex(sqlite3.ProgrammingError, "closed"):
                    probe.execute("SELECT 1")
            finally:
                self.assertTrue(webapp.stop(srv, thread))
            self.assertEqual(memory.active_connections, 0)

    def test_closed_web_server_cannot_leave_a_reminder_cron_writing_next_db(self):
        from apscheduler.events import EVENT_JOB_ERROR, EVENT_JOB_EXECUTED

        loop_entered = threading.Event()

        def reminder_loop(_memory, stop):
            loop_entered.set()
            stop.wait()

        with patch.object(U, "run_reminder_loop", side_effect=reminder_loop):
            srv, thread = webapp.start(port=0, db_path=str(self.root / "memory.db"), quiet=True)
            try:
                self.assertTrue(loop_entered.wait(3))
            finally:
                self.assertTrue(webapp.stop(srv, thread))

        self.assertFalse(srv.reminder.thread.is_alive())
        scheduler = W._SCHED
        self.assertIsNotNone(scheduler)
        self.assertEqual({"daily-summary", "daily-factory-brief", "daily-backup"},
                         {job.id for job in scheduler.get_jobs()} - {"user-reminders"})
        self.assertFalse(self.next_db.exists())
        with patch.object(U, "DB", self.next_db):
            job = scheduler.get_job("user-reminders")
            if job is not None:
                done = threading.Event()
                scheduler.add_listener(
                    lambda event: done.set() if event.job_id == job.id else None,
                    EVENT_JOB_EXECUTED | EVENT_JOB_ERROR,
                )
                scheduler.modify_job(job.id, next_run_time=datetime.datetime.now().astimezone())
                self.assertTrue(done.wait(4), "reminder cron did not run")
            self.assertFalse(self.next_db.exists(), "stopped Web server touched the next database")
            self.assertIsNone(job, "Web scheduler must not own a second reminder loop")
