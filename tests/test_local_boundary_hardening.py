"""Defensive contracts. Calls use in-process doubles, not a listening server."""
import json
import os
import shutil
import subprocess
import unittest
from unittest import mock

import desktop_shell
import webapp


class LocalBoundaryTest(unittest.TestCase):
    def handler(self, path, authorization=""):
        handler = object.__new__(webapp.Handler)
        handler.path = path
        handler.headers = {"Authorization": authorization}
        handler._send = mock.Mock()
        handler._blocked_host = mock.Mock(return_value=False)
        handler._blocked_origin = mock.Mock(return_value=False)
        handler._body = mock.Mock(return_value=({"messages": [{"role": "user", "content": "fixture"}]}, 0, None))
        return handler

    def test_unavailable_credential_is_a_fail_closed_decision(self):
        handler = self.handler("")
        with mock.patch.object(webapp, "_local_api_key", return_value=""):
            self.assertFalse(handler._require_local_api_key())
        self.assertEqual(handler._send.call_args.args[0], 503)

    def test_metadata_uses_shared_guard_before_computing_details(self):
        for route in ("/v1/models", "/v1/status"):
            with self.subTest(route=route):
                handler = self.handler(route)
                handler._require_local_api_key = mock.Mock(return_value=False)
                with mock.patch.object(webapp.M10, "active_provider") as provider:
                    handler._do_GET()
                handler._require_local_api_key.assert_called_once_with()
                provider.assert_not_called()
                handler._send.assert_not_called()

    def test_metadata_with_authorization_preserves_contract(self):
        for route, required in (("/v1/models", "data"), ("/v1/status", "approval_mode")):
            with self.subTest(route=route):
                handler = self.handler(route, "Bearer synthetic-credential")
                with mock.patch.object(webapp, "_local_api_key", return_value="synthetic-credential"), \
                     mock.patch.object(webapp.M10, "active_provider", return_value="mock"):
                    handler._do_GET()
                status, body = handler._send.call_args.args
                self.assertEqual(status, 200)
                self.assertIn(required, body)

    def test_missing_or_wrong_credential_never_calls_provider(self):
        for authorization in ("", "Bearer wrong-fixture"):
            with self.subTest(authorization=authorization):
                handler = self.handler("/v1/chat/completions", authorization)
                with mock.patch.dict(os.environ, {"PAI_LOCAL_API_REQUIRE_KEY": "1"}), \
                     mock.patch.object(webapp, "_local_api_key", return_value="synthetic-credential"), \
                     mock.patch.object(webapp.M10, "complete") as complete:
                    handler.do_POST()
                complete.assert_not_called()
                self.assertEqual(handler._send.call_args.args[0], 401)

    def test_valid_chat_credential_preserves_mock_completion(self):
        handler = self.handler("/v1/chat/completions", "Bearer synthetic-credential")
        with mock.patch.dict(os.environ, {"PAI_LOCAL_API_REQUIRE_KEY": "1"}), \
             mock.patch.object(webapp, "_local_api_key", return_value="synthetic-credential"), \
             mock.patch.object(webapp.M10, "complete", return_value=[{"output": "fixture"}]) as complete, \
             mock.patch.object(webapp.MU, "record"), \
             mock.patch.object(webapp.M10, "active_provider", return_value="mock"):
            handler.do_POST()
        complete.assert_called_once()
        status, payload = handler._send.call_args.args
        self.assertEqual(status, 200)
        self.assertEqual(payload["choices"][0]["message"]["content"], "fixture")

    def test_chat_compatibility_override_does_not_apply_to_metadata(self):
        with mock.patch.dict(os.environ, {"PAI_LOCAL_API_REQUIRE_KEY": "0"}), \
             mock.patch.object(webapp, "_local_api_key", return_value=""), \
             mock.patch.object(webapp.M10, "complete", return_value=[{"output": "fixture"}]) as complete, \
             mock.patch.object(webapp.MU, "record"), \
             mock.patch.object(webapp.M10, "active_provider", return_value="mock"):
            metadata = self.handler("/v1/models")
            metadata._do_GET()
            self.assertEqual(metadata._send.call_args.args[0], 503)
            complete.assert_not_called()
            chat = self.handler("/v1/chat/completions")
            chat.do_POST()
            self.assertEqual(chat._send.call_args.args[0], 200)
            complete.assert_called_once()

    def test_health_response_is_minimal(self):
        handler = self.handler("/api/health")
        with mock.patch.object(webapp.urllib.request, "urlopen") as network, \
             mock.patch.object(webapp.M10, "active_provider") as provider:
            handler._do_GET()
        network.assert_not_called()
        provider.assert_not_called()
        status, body = handler._send.call_args.args
        self.assertEqual(status, 200)
        self.assertEqual(set(body), {"ok", "db_exists"})
        self.assertTrue(body["ok"])

    def test_native_nonce_not_serialized_in_normal_html(self):
        handler = self.handler("")
        with mock.patch.object(webapp, "UI_NONCE_FIXED", "fixture-nonce"), \
             mock.patch.object(webapp, "UI_NONCE", "fixture-nonce"), \
             mock.patch.object(webapp, "_dev_insecure", return_value=False):
            self.assertNotIn(b"fixture-nonce", handler._html(b"<head></head>"))

    def test_explicit_development_nonce_does_not_change_normal_mode(self):
        handler = self.handler("")
        with mock.patch.object(webapp, "UI_NONCE_FIXED", ""), \
             mock.patch.object(webapp, "UI_NONCE", "test-fixture-nonce"), \
             mock.patch.object(webapp, "_dev_insecure", return_value=True):
            self.assertIn(b"test-fixture-nonce", handler._html(b"<head></head>"))

    def test_native_injection_checks_exact_origin_before_assignment(self):
        shell = mock.Mock(port=8765, theme="dark", compact=False, nonce="fixture-nonce")
        desktop_shell.Shell._apply_theme(shell)
        js = shell.window.evaluate_js.call_args.args[0]
        self.assertIn("window.location.origin", js)
        self.assertLess(js.index("window.location.origin"), js.index("window.__DSH_NONCE__="))
        self.assertIn("http://127.0.0.1:8765", js)


    @unittest.skipUnless(shutil.which("node"), "Node required for simulated document origin")
    def test_native_script_applies_only_in_its_own_document(self):
        shell = mock.Mock(port=8765, theme="dark", compact=True, nonce="synthetic-nonce")
        desktop_shell.Shell._apply_theme(shell)
        script = shell.window.evaluate_js.call_args.args[0]
        for origin, expected in (("http://127.0.0.1:8765", "synthetic-nonce"),
                                 ("http://127.0.0.1:8766", None),
                                 ("https://example.test", None)):
            program = ("global.window={location:{origin:" + json.dumps(origin) + "}};"
                       "global.localStorage={setItem(){}};"
                       "global.document={documentElement:{dataset:{}},body:{style:{}}};"
                       + script +
                       "process.stdout.write(JSON.stringify(window.__DSH_NONCE__ ?? null));")
            result = subprocess.run(["node", "-e", program], capture_output=True,
                                    text=True, timeout=5, check=True)
            self.assertEqual(json.loads(result.stdout), expected)

    def test_fixed_native_nonce_stays_out_of_html_even_in_development(self):
        with mock.patch.object(webapp, "UI_NONCE_FIXED", "synthetic-native-fixture"), \
             mock.patch.object(webapp, "UI_NONCE", "synthetic-native-fixture"), \
             mock.patch.object(webapp, "_dev_insecure", return_value=True):
            self.assertNotIn(b"synthetic-native-fixture",
                             self.handler("")._html(b"<head></head>"))
