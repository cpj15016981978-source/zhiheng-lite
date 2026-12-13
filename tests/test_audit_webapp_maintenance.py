"""Maintenance workers must obey the lifetime of their own test server."""
import socket
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import webapp


class MaintenanceLifecycleTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for owner, name, replacement in (
            (webapp.JW, "start_background", None),
            (webapp.JR, "start_audit_projection", None),
            (webapp.JR, "stop_audit_projection", None),
        ):
            patch = mock.patch.object(owner, name, return_value=replacement)
            patch.start()
            self.addCleanup(patch.stop)
        patch = mock.patch.object(
            webapp.UNI, "run_reminder_loop", side_effect=lambda _m, stop: stop.wait(10))
        patch.start()
        self.addCleanup(patch.stop)
        self.old = set(threading.enumerate())

    def workers(self):
        return {t for t in threading.enumerate()
                if t not in self.old and t.name in {"pai-memory", "pai-proactive"}}

    def test_restarts_and_raw_shutdown_leave_no_maintenance_threads(self):
        for i in range(3):
            with self.subTest(i=i):
                memory_seen = threading.Event()
                proactive_seen = threading.Event()
                observed = []

                def dedupe(memory):
                    observed.append(Path(memory.db_path))
                    memory_seen.set()

                with mock.patch.object(webapp.Memory, "dedupe", dedupe), \
                     mock.patch.object(webapp.PA, "refresh", side_effect=lambda _: proactive_seen.set()):
                    path = self.root / str(i) / "memory.db"
                    srv, thread = webapp.start(port=0, db_path=str(path), quiet=True)
                    try:
                        self.assertTrue(memory_seen.wait(3))
                        self.assertTrue(proactive_seen.wait(3))
                        self.assertEqual(observed, [path])
                    finally:
                        if i == 1:
                            srv.shutdown()
                            srv.server_close()
                            thread.join(3)
                        else:
                            self.assertTrue(webapp.stop(srv, thread))
                self.assertEqual(self.workers(), set())

    def test_late_start_failure_reaps_worker_already_started(self):
        seen = threading.Event()
        original = webapp._startup_step

        def startup(name, fn, critical=False):
            if name == "memory_loop":
                self.assertTrue(seen.wait(3))
                raise RuntimeError("synthetic startup failure")
            return original(name, fn, critical)

        with mock.patch.object(webapp.PA, "refresh", side_effect=lambda _: seen.set()), \
             mock.patch.object(webapp._MaintenanceRuntime, "_run_memory", return_value=None), \
             mock.patch.object(webapp, "_startup_step", side_effect=startup):
            with self.assertRaisesRegex(RuntimeError, "synthetic startup failure"):
                webapp.start(port=0, db_path=str(self.root / "rollback.db"), quiet=True)
        self.assertEqual(self.workers(), set())

    def test_timeout_closes_listener_but_owner_can_finish_active_memory_pass(self):
        entered = threading.Event()
        release = threading.Event()
        connection = []
        completed = []

        def dedupe(memory):
            c = memory.conn
            connection.append(c)
            entered.set()
            if release.wait(5):
                completed.append(c.execute("SELECT 1").fetchone()[0])

        with mock.patch.object(webapp.Memory, "dedupe", dedupe), \
             mock.patch.object(webapp.PA, "refresh", return_value=[]):
            srv, thread = webapp.start(port=0, db_path=str(self.root / "busy.db"), quiet=True)
            port = srv.server_port
            active = None
            try:
                self.assertTrue(entered.wait(3))
                active = next(t for t in self.workers() if t.name == "pai-memory")
                with self.assertRaisesRegex(RuntimeError, "maintenance"):
                    srv.shutdown(timeout=0.02)
                self.assertEqual(srv.socket.fileno(), -1)
                # Some managed runners acknowledge TCP then reset the first read.
                # The closed server must not return even an HTTP status line.
                with socket.socket() as probe:
                    probe.settimeout(1)
                    try:
                        connected = probe.connect_ex(("127.0.0.1", port)) == 0
                        if connected:
                            probe.sendall(b"GET /api/health HTTP/1.0\r\nHost: 127.0.0.1\r\n\r\n")
                            self.assertEqual(probe.recv(128), b"")
                    except (ConnectionRefusedError, ConnectionResetError, BrokenPipeError):
                        pass
            finally:
                release.set()
                if active is not None:
                    active.join(3)
                srv.server_close(timeout=1)
                thread.join(3)
        self.assertEqual(completed, [1])
        self.assertEqual(self.workers(), set())
        with self.assertRaisesRegex(sqlite3.ProgrammingError, "closed"):
            connection[0].execute("SELECT 1")
