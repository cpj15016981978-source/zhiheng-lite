# -*- coding: utf-8 -*-
"""Characterization tests for the two CI warning paths.

These tests intentionally describe the current behavior before any production
fix is applied. Convert the SQLite assertion to require closed connections and
the HTTP assertion to require a single response attempt in the repair phase.
"""
import io
import os
import sqlite3
import tempfile
import unittest
from email.message import Message
from unittest import mock

from pai import workspaces as W


class _TrackedConnection:
    """Track close() while preserving sqlite connection context-manager semantics."""
    def __init__(self, connection):
        self._connection = connection
        self.closed = False

    @property
    def row_factory(self):
        return self._connection.row_factory

    @row_factory.setter
    def row_factory(self, value):
        self._connection.row_factory = value

    def execute(self, *args, **kwargs):
        return self._connection.execute(*args, **kwargs)

    def __enter__(self):
        self._connection.__enter__()
        return self._connection

    def __exit__(self, *args):
        return self._connection.__exit__(*args)

    def close(self):
        self.closed = True
        return self._connection.close()


class TestWorkspaceConnectionLeakCharacterization(unittest.TestCase):
    def test_workspace_apis_close_connections(self):
        temp = tempfile.TemporaryDirectory()
        tracked = []
        try:
            db = os.path.join(temp.name, "workspaces.db")
            real_connect = sqlite3.connect

            def connect(*args, **kwargs):
                item = _TrackedConnection(real_connect(*args, **kwargs))
                tracked.append(item)
                return item

            with mock.patch.object(W, "DB", __import__("pathlib").Path(db)), \
                    mock.patch.object(W.sqlite3, "connect", side_effect=connect):
                workspace = W.create("diagnostic")
                W.list_workspaces()
                W.get(workspace["id"])
                W.add_item(workspace["id"], "note", title="probe")
                W.set_status(workspace["id"], "waiting")

            self.assertGreaterEqual(len(tracked), 5)
            self.assertTrue(all(item.closed for item in tracked),
                            "Every workspace API must close its SQLite connection")
        finally:
            # Close explicitly after observing the leak so Windows can remove
            # the temporary SQLite database; this cleanup must not mask the
            # lifecycle behavior under test.
            for item in tracked:
                item.close()
            temp.cleanup()


    def test_connections_close_when_an_operation_raises(self):
        temp = tempfile.TemporaryDirectory()
        tracked = []
        try:
            db = os.path.join(temp.name, "workspaces.db")
            real_connect = sqlite3.connect

            def connect(*args, **kwargs):
                item = _TrackedConnection(real_connect(*args, **kwargs))
                tracked.append(item)
                return item

            with mock.patch.object(W, "DB", __import__("pathlib").Path(db)), \
                    mock.patch.object(W.sqlite3, "connect", side_effect=connect):
                workspace = W.create("exception-path")
                tracked.clear()
                with mock.patch.object(W, "_now", side_effect=RuntimeError("injected")):
                    with self.assertRaisesRegex(RuntimeError, "injected"):
                        W.set_status(workspace["id"], "waiting")
                self.assertTrue(tracked)
                self.assertTrue(all(item.closed for item in tracked))
        finally:
            for item in tracked:
                item.close()
            temp.cleanup()

class _FailingWriter:
    def __init__(self, error):
        self.error = error
        self.calls = 0

    def write(self, data):
        self.calls += 1
        raise self.error


class TestHttpDisconnectCharacterization(unittest.TestCase):
    def test_unknown_post_retries_with_500_after_response_write_disconnect(self):
        import webapp

        handler = object.__new__(webapp.Handler)
        headers = Message()
        headers["Host"] = "127.0.0.1"
        headers["Content-Length"] = "2"
        handler.headers = headers
        handler.path = "/api/diagnostic-unknown"
        handler.rfile = io.BytesIO(b"{}")
        writer = _FailingWriter(ConnectionAbortedError("injected client disconnect"))
        handler.wfile = writer
        handler.close_connection = False
        statuses = []
        handler.send_response = lambda status, message=None: statuses.append(status)
        handler.send_header = lambda *args, **kwargs: None
        handler.end_headers = lambda: None
        handler._body = lambda **kwargs: ({}, None, None)

        # The first _send(404) fails at wfile.write; do_POST catches it as a
        # generic exception and attempts a second _send(500), which fails too.
        with self.assertRaises(ConnectionAbortedError):
            handler.do_POST()

        self.assertEqual([404, 500], statuses)
        self.assertEqual(2, writer.calls)


if __name__ == "__main__":
    unittest.main()
