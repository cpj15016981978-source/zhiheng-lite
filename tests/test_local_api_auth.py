# -*- coding: utf-8 -*-
"""/v1 local API key: missing/empty key must fail closed."""
import json
import os
import pathlib
import tempfile
import unittest
import urllib.error
import urllib.request
from unittest import mock

import webapp
from pai import providers as PR


class LocalApiAuthTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = pathlib.Path(tempfile.mkdtemp())
        cls.httpd, cls.thread = webapp.start(
            port=0, db_path=str(cls.tmp / "auth.db"), quiet=True)
        cls.base = "http://127.0.0.1:%d" % cls.httpd.server_port

    @classmethod
    def tearDownClass(cls):
        webapp.stop(cls.httpd, cls.thread)

    def post(self, auth=None):
        data = json.dumps({"messages": [{"role": "user", "content": "hi"}]}).encode()
        headers = {"Content-Type": "application/json"}
        if auth is not None:
            headers["Authorization"] = auth
        req = urllib.request.Request(
            self.base + "/v1/chat/completions", data=data, method="POST",
            headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode())

    def test_empty_key_fails_closed(self):
        with mock.patch.dict(os.environ, {"PAI_LOCAL_API_REQUIRE_KEY": "1"}), \
                mock.patch.object(webapp, "_local_api_key", return_value=""), \
                mock.patch.object(webapp.M10, "complete") as complete:
            code, out = self.post()
        self.assertEqual(code, 503)
        self.assertIn("unavailable", out["error"]["message"])
        complete.assert_not_called()

    def test_missing_or_wrong_key_rejected(self):
        with mock.patch.dict(os.environ, {"PAI_LOCAL_API_REQUIRE_KEY": "1"}), \
                mock.patch.object(webapp, "_local_api_key", return_value="secret"):
            code, _ = self.post()
            wrong, _ = self.post("Bearer wrong")
        self.assertEqual(code, 401)
        self.assertEqual(wrong, 401)

    def test_valid_key_still_works(self):
        with mock.patch.dict(os.environ, {"PAI_LOCAL_API_REQUIRE_KEY": "1"}), \
                mock.patch.object(webapp, "_local_api_key", return_value="secret"), \
                mock.patch.object(webapp.M10, "complete", return_value=[{"output": "ok"}]), \
                mock.patch.object(webapp.MU, "record"):
            code, out = self.post("Bearer secret")
        self.assertEqual(code, 200)
        self.assertEqual(out["choices"][0]["message"]["content"], "ok")

    def test_explicit_opt_out_still_works(self):
        with mock.patch.dict(os.environ, {"PAI_LOCAL_API_REQUIRE_KEY": "0"}), \
                mock.patch.object(webapp, "_local_api_key", return_value=""), \
                mock.patch.object(webapp.M10, "complete", return_value=[{"output": "ok"}]), \
                mock.patch.object(webapp.MU, "record"):
            code, _ = self.post()
        self.assertEqual(code, 200)

    def test_dpapi_failure_returns_empty_not_plaintext(self):
        old = webapp.PATHS.DATA_DIR
        webapp.PATHS.DATA_DIR = pathlib.Path(tempfile.mkdtemp())
        try:
            with mock.patch.dict(os.environ, {"PAI_LOCAL_API_KEY": ""}), \
                    mock.patch.object(PR, "_protect", side_effect=RuntimeError("no dpapi")):
                self.assertEqual("", webapp._local_api_key())
        finally:
            webapp.PATHS.DATA_DIR = old


if __name__ == "__main__":
    unittest.main(verbosity=2)
