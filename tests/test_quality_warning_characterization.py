# -*- coding: utf-8 -*-
"""Characterization tests for the two CI warning paths.

These tests intentionally describe the current behavior before any production
fix is applied. Convert the SQLite assertion to require closed connections and
the HTTP assertion to require a single response attempt in the repair phase.
"""
import http.server
import io
import os
import socket
import sqlite3
import sys
import tempfile
import threading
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


class TestHttpDisconnectHandling(unittest.TestCase):
    def _handler(self, error):
        import webapp

        handler = object.__new__(webapp.Handler)
        headers = Message()
        headers["Host"] = "127.0.0.1"
        headers["Content-Length"] = "2"
        handler.headers = headers
        handler.path = "/api/diagnostic-unknown"
        handler.rfile = io.BytesIO(b"{}")
        writer = _FailingWriter(error)
        handler.wfile = writer
        handler.close_connection = False
        statuses = []
        handler.send_response = lambda status, message=None: statuses.append(status)
        handler.send_header = lambda *args, **kwargs: None
        handler.end_headers = lambda: None
        handler._body = lambda **kwargs: ({}, None, None)
        return handler, writer, statuses

    def test_disconnect_does_not_retry_with_500(self):
        handler, writer, statuses = self._handler(
            ConnectionAbortedError("injected client disconnect"))
        handler.do_POST()
        self.assertEqual([404], statuses)
        self.assertEqual(1, writer.calls)
        self.assertTrue(handler.close_connection)

    def test_common_disconnect_exceptions_are_handled_at_write_boundary(self):
        for error_type in (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            with self.subTest(error_type=error_type.__name__):
                handler, writer, statuses = self._handler(error_type("client disconnected"))
                handler.do_POST()
                self.assertEqual([404], statuses)
                self.assertEqual(1, writer.calls)
                self.assertTrue(handler.close_connection)

    def test_real_socket_disconnect_does_not_escape_handler(self):
        import webapp

        entered = threading.Event()
        release = threading.Event()
        response_finished = threading.Event()
        response_attempts = []
        handler_errors = []

        class BlockingHandler(webapp.Handler):
            def _body(self, **kwargs):
                result = super()._body(**kwargs)
                entered.set()
                if not release.wait(5):
                    raise RuntimeError("test did not release blocked request")
                return result

            def _send(self, code, body, ctype="application/json; charset=utf-8"):
                response_attempts.append(code)
                try:
                    return super()._send(code, body, ctype)
                finally:
                    response_finished.set()

        class RecordingServer(http.server.ThreadingHTTPServer):
            daemon_threads = True

            def handle_error(self, request, client_address):
                handler_errors.append(sys.exc_info()[1])

        server = RecordingServer(("127.0.0.1", 0), BlockingHandler)
        server_thread = threading.Thread(target=server.serve_forever, daemon=True)
        client = None
        server_thread.start()
        try:
            client = socket.create_connection(server.server_address, timeout=3)
            client.sendall(
                b"POST /api/diagnostic-unknown HTTP/1.1\r\n"
                b"Host: 127.0.0.1\r\n"
                b"Content-Length: 2\r\n"
                b"Connection: close\r\n\r\n{}"
            )
            self.assertTrue(entered.wait(3), "server did not finish reading request body")
            client.shutdown(socket.SHUT_RDWR)
            client.close()
            client = None
            release.set()
            self.assertTrue(response_finished.wait(3), "server did not attempt response")
            self.assertEqual([404], response_attempts)
            self.assertEqual([], handler_errors)
        finally:
            release.set()
            if client is not None:
                client.close()
            server.shutdown()
            server.server_close()
            server_thread.join(3)

    def test_business_error_still_returns_client_error_response(self):
        import webapp

        handler = object.__new__(webapp.Handler)
        headers = Message()
        headers["Host"] = "127.0.0.1"
        headers["Content-Length"] = "2"
        handler.headers = headers
        handler.path = "/api/collaborator/task"
        handler.rfile = io.BytesIO(b"{}")
        handler.wfile = io.BytesIO()
        handler.close_connection = False
        statuses = []
        handler.send_response = lambda status, message=None: statuses.append(status)
        handler.send_header = lambda *args, **kwargs: None
        handler.end_headers = lambda: None
        handler._body = lambda **kwargs: ({"title": "diagnostic"}, None, None)
        handler._blocked_host = lambda: False
        handler._blocked_origin = lambda: False
        handler._ui_gate = lambda: True

        with mock.patch.object(webapp, "_collab", side_effect=ValueError("invalid task")):
            handler.do_POST()

        self.assertEqual([400], statuses)
        self.assertIn("invalid task", handler.wfile.getvalue().decode("utf-8"))

if __name__ == "__main__":
    unittest.main()
