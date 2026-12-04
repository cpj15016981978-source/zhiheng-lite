# -*- coding: utf-8 -*-
import json
import os
import pathlib
import sys
import tempfile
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
        self.assertTrue(env["PAI_DESKTOP_INSTANCE"])
        self.assertTrue(env["PAI_DESKTOP_CONTROL_TOKEN"])
        self.assertIs(shell.server_process, process)

    def test_missing_pywebview_opens_browser_and_keeps_server_alive(self):
        shell = desktop_shell.Shell(port=18753, tray=False)
        process = mock.Mock()
        process.poll.return_value = None
        shell.server_process = process
        with mock.patch.dict(sys.modules, {"webview": None}), \
             mock.patch.object(shell, "_reuse_fallback_server", return_value=False), \
             mock.patch.object(shell, "ensure_server", return_value=True) as ensure, \
             mock.patch.object(desktop_shell, "_open_external") as open_external:
            self.assertEqual(shell.run(), 0)

        ensure.assert_called_once()
        open_external.assert_called_once_with(shell.port)
        process.terminate.assert_not_called()
        process.kill.assert_not_called()


    def test_reuses_only_matching_owned_fallback_instance(self):
        shell = desktop_shell.Shell(port=18753, tray=False)
        with tempfile.TemporaryDirectory() as tmp:
            marker = pathlib.Path(tmp) / "fallback.json"
            marker.write_text(json.dumps({
                "port": 18754, "instance": "owned-instance",
                "control_token": "owned-control-token", "pid": 1234
            }), encoding="utf-8")
            with mock.patch.object(desktop_shell, "_fallback_state_path", return_value=marker), \
                 mock.patch.object(desktop_shell, "_process_is_running", return_value=True), \
                 mock.patch.object(desktop_shell, "_health_payload",
                                   return_value={"desktop_instance": "owned-instance"}), \
                 mock.patch.dict(sys.modules, {"webview": None}), \
                 mock.patch.object(desktop_shell.subprocess, "Popen") as popen, \
                 mock.patch.object(desktop_shell, "_open_external") as open_external:
                self.assertEqual(shell.run(), 0)

            self.assertEqual(shell.port, 18754)
            popen.assert_not_called()
            open_external.assert_called_once_with(18754)

    def test_does_not_reuse_unowned_or_mismatched_service(self):
        shell = desktop_shell.Shell(port=18753, tray=False)
        process = mock.Mock()
        process.pid = 4321
        process.poll.return_value = None
        with tempfile.TemporaryDirectory() as tmp:
            marker = pathlib.Path(tmp) / "fallback.json"
            marker.write_text(json.dumps({
                "port": 18753, "instance": "stale-instance",
                "control_token": "stale-control-token", "pid": 1234
            }), encoding="utf-8")
            with mock.patch.object(desktop_shell, "_fallback_state_path", return_value=marker), \
                 mock.patch.object(desktop_shell, "_process_is_running", return_value=True), \
                 mock.patch.object(desktop_shell, "_health_payload",
                                   return_value={"desktop_instance": "different-instance"}), \
                 mock.patch.object(desktop_shell, "_healthy",
                                   side_effect=[True, False, True]), \
                 mock.patch.object(desktop_shell.subprocess, "Popen", return_value=process) as popen, \
                 mock.patch.object(desktop_shell, "_write_fallback_state") as write_state:
                self.assertFalse(shell._reuse_fallback_server())
                self.assertTrue(shell.ensure_server(fallback=True))

            self.assertEqual(shell.port, 18754)
            self.assertFalse(marker.exists())
            popen.assert_called_once()
            env = popen.call_args.kwargs["env"]
            self.assertEqual(env["PAI_NATIVE_CONFIRM"], "1")
            self.assertEqual(env["PAI_REQUIRE_NATIVE_CONFIRM"], "1")
            self.assertTrue(env["PAI_DESKTOP_INSTANCE"])
            self.assertTrue(env["PAI_DESKTOP_CONTROL_TOKEN"])
            write_state.assert_called_once_with(
                18754, shell._fallback_instance, shell._fallback_control_token, 4321)


    def test_stop_command_targets_only_verified_fallback_instance(self):
        with tempfile.TemporaryDirectory() as tmp:
            marker = pathlib.Path(tmp) / "fallback.json"
            marker.write_text(json.dumps({
                "port": 18755, "instance": "owned-instance",
                "control_token": "local-control-token", "pid": 2345
            }), encoding="utf-8")
            response = mock.MagicMock()
            response.status = 200
            response.__enter__.return_value = response
            with mock.patch.object(desktop_shell, "_fallback_state_path", return_value=marker), \
                 mock.patch.object(desktop_shell, "_process_is_running", side_effect=[True, False]), \
                 mock.patch.object(desktop_shell, "_health_payload",
                                   return_value={"desktop_instance": "owned-instance"}), \
                 mock.patch.object(desktop_shell.urllib.request, "urlopen",
                                   return_value=response) as urlopen, \
                 mock.patch.object(desktop_shell.time, "sleep"):
                self.assertTrue(desktop_shell.stop_fallback_server())

            request = urlopen.call_args.args[0]
            self.assertTrue(request.full_url.endswith("/api/desktop/shutdown"))
            self.assertEqual(request.get_header("X-zhiheng-control"), "local-control-token")
            self.assertFalse(marker.exists())

    def test_temporary_health_failure_preserves_fallback_ownership(self):
        shell = desktop_shell.Shell(port=18753, tray=False)
        with tempfile.TemporaryDirectory() as tmp:
            marker = pathlib.Path(tmp) / "fallback.json"
            marker.write_text(json.dumps({
                "port": 18754, "instance": "owned-instance",
                "control_token": "owned-control-token", "pid": 1234
            }), encoding="utf-8")
            with mock.patch.object(desktop_shell, "_fallback_state_path", return_value=marker), \
                 mock.patch.object(desktop_shell, "_process_is_running", return_value=True), \
                 mock.patch.object(desktop_shell, "_health_payload",
                                   side_effect=OSError("temporary health-check failure")), \
                 mock.patch.dict(sys.modules, {"webview": None}), \
                 mock.patch.object(desktop_shell.subprocess, "Popen") as popen, \
                 mock.patch.object(desktop_shell, "_open_external") as open_external:
                self.assertEqual(shell.run(), 1)

            self.assertTrue(marker.exists())
            popen.assert_not_called()
            open_external.assert_not_called()

    def test_stop_keeps_ownership_when_health_check_temporarily_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            marker = pathlib.Path(tmp) / "fallback.json"
            marker.write_text(json.dumps({
                "port": 18755, "instance": "owned-instance",
                "control_token": "local-control-token", "pid": 2345
            }), encoding="utf-8")
            with mock.patch.object(desktop_shell, "_fallback_state_path", return_value=marker), \
                 mock.patch.object(desktop_shell, "_process_is_running", return_value=True), \
                 mock.patch.object(desktop_shell, "_health_payload",
                                   side_effect=OSError("temporary health-check failure")), \
                 mock.patch.object(desktop_shell.urllib.request, "urlopen") as urlopen:
                self.assertFalse(desktop_shell.stop_fallback_server())

            self.assertTrue(marker.exists())
            urlopen.assert_not_called()

    def test_exited_fallback_process_clears_ownership_without_health_probe(self):
        with tempfile.TemporaryDirectory() as tmp:
            marker = pathlib.Path(tmp) / "fallback.json"
            marker.write_text(json.dumps({
                "port": 18755, "instance": "owned-instance",
                "control_token": "local-control-token", "pid": 2345
            }), encoding="utf-8")
            with mock.patch.object(desktop_shell, "_fallback_state_path", return_value=marker), \
                 mock.patch.object(desktop_shell, "_process_is_running", return_value=False), \
                 mock.patch.object(desktop_shell, "_health_payload") as health:
                self.assertFalse(desktop_shell.Shell(port=18753)._reuse_fallback_server())

            self.assertFalse(marker.exists())
            health.assert_not_called()

    def test_process_liveness_probe_distinguishes_live_and_missing_pid(self):
        self.assertTrue(desktop_shell._process_is_running(os.getpid()))
        self.assertFalse(desktop_shell._process_is_running(2147483647))

    def test_stop_server_uses_authorized_graceful_shutdown_before_terminate(self):
        shell = desktop_shell.Shell(port=18753, tray=False)
        process = mock.Mock()
        process.poll.side_effect = [None, 0, 0]
        process.wait.return_value = 0
        shell.server_process = process
        shell._fallback_instance = "desktop-instance"
        shell._fallback_control_token = "desktop-control-token"
        response = mock.MagicMock()
        response.status = 200
        response.__enter__.return_value = response
        with mock.patch.object(desktop_shell.urllib.request, "urlopen",
                               return_value=response) as urlopen, \\
             mock.patch.object(desktop_shell, "_clear_fallback_state") as clear:
            shell._stop_server()

        request = urlopen.call_args.args[0]
        self.assertTrue(request.full_url.endswith("/api/desktop/shutdown"))
        self.assertEqual(request.get_header("X-zhiheng-control"),
                         "desktop-control-token")
        process.terminate.assert_not_called()
        clear.assert_called_once_with("desktop-instance")

    def test_installer_launcher_uses_bundled_desktop_shell(self):
        root = pathlib.Path(__file__).resolve().parents[1]
        installer = (root / "packaging" / "install_zhiheng.ps1").read_text(encoding="utf-8")
        self.assertIn("python\\pythonw.exe", installer)
        self.assertIn("desktop_shell.py", installer)
        self.assertNotIn("webapp.py --no-browser --db", installer)

    def test_package_builder_installs_and_verifies_desktop_dependencies(self):
        root = pathlib.Path(__file__).resolve().parents[1]
        builder = (root / "packaging" / "make_package.ps1").read_text(encoding="utf-8")
        self.assertIn("pywebview>=5.4,<7", builder)
        self.assertIn("pystray>=0.19.5,<1", builder)
        self.assertIn("Pillow>=10,<13", builder)
        self.assertIn("import webview, pystray, PIL", builder)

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
