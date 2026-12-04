# -*- coding: utf-8 -*-
import pathlib
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import desktop_shell  # noqa: E402


class DesktopShellStartupTest(unittest.TestCase):
    def test_server_uses_webapp_entrypoint_and_inherits_native_confirmation(self):
        shell = desktop_shell.Shell(port=18753, tray=False)
        process = mock.Mock()
        process.poll.return_value = None
        with mock.patch.object(desktop_shell, "_healthy", side_effect=[False, True]), \
             mock.patch.object(desktop_shell.subprocess, "Popen", return_value=process) as popen:
            self.assertTrue(shell.ensure_server())

        command = popen.call_args.args[0]
        env = popen.call_args.kwargs["env"]
        self.assertEqual(pathlib.Path(command[1]).name, "webapp.py")
        self.assertIn("--no-browser", command)
        self.assertNotIn("--allow-real-db", command)
        self.assertEqual(env["PAI_UI_NONCE"], shell.nonce)
        self.assertEqual(env["PAI_NATIVE_CONFIRM"], "1")
        self.assertEqual(env["PAI_REQUIRE_NATIVE_CONFIRM"], "1")
        self.assertIs(shell.server_process, process)

    def test_missing_pywebview_opens_browser_and_keeps_server_alive(self):
        shell = desktop_shell.Shell(port=18753, tray=False)
        process = mock.Mock()
        process.poll.return_value = None
        shell.server_process = process
        with mock.patch.dict(sys.modules, {"webview": None}), \
             mock.patch.object(shell, "ensure_server", return_value=True) as ensure, \
             mock.patch.object(desktop_shell, "_open_external") as open_external:
            self.assertEqual(shell.run(), 0)

        ensure.assert_called_once()
        open_external.assert_called_once_with(shell.port)
        process.terminate.assert_not_called()
        process.kill.assert_not_called()

    def test_server_is_stopped_if_native_window_creation_fails(self):
        shell = desktop_shell.Shell(port=18753, tray=False)
        process = mock.Mock()
        process.poll.return_value = None
        shell.server_process = process
        webview = mock.Mock()
        webview.create_window.side_effect = RuntimeError("window backend unavailable")
        with mock.patch.dict(sys.modules, {"webview": webview}), \
             mock.patch.object(shell, "ensure_server", return_value=True):
            with self.assertRaisesRegex(RuntimeError, "window backend unavailable"):
                shell.run()

        process.terminate.assert_called_once()


if __name__ == "__main__":
    unittest.main(verbosity=2)
