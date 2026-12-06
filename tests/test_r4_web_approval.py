"""Verify the actual HTTP handler and the approval path without product startup."""
import ast
from contextlib import closing
from datetime import datetime, timedelta
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
from types import SimpleNamespace
import unittest

from pai import r4_web_approval as R4
from pai.r4_recovery_evidence import prepare_recovery_evidence_schema, read_recovery_evidence
from pai.r4_prior_execution_reviews import (
    PriorExecutionReview, prepare_prior_execution_schema, record_prior_execution_review,
)
from pai.r4_recovery_tx import RecoveryRequest, recover_job
from pai.r4_sqlite_store import SqliteRecoveryStore
from pai.r4_sqlite_store import prepare_recovery_schema
from test_r4_sqlite_store import apply_existing_jobs_ddl


def load_r4_handler():
    # Importing webapp normally initializes user-data helpers and starting it
    # spawns background Workers. Exercise its real Handler without either.
    path = Path(__file__).resolve().parents[1] / "webapp.py"
    keep = {"_native_confirm", "_dev_insecure", "_local_host", "Handler"}
    body = [node for node in ast.parse(path.read_text(encoding="utf-8")).body if getattr(node, "name", "") in keep]
    config = {
        "__file__": str(path), "Path": Path, "BaseHTTPRequestHandler": BaseHTTPRequestHandler,
        "json": json, "os": SimpleNamespace(environ={}, name="posix"),
        "MAX_BODY": 4096, "GATED_PREFIXES": (), "UI_NONCE": "test-nonce", "R4_APPROVAL": R4,
    }
    exec(compile(ast.Module(body=body, type_ignores=[]), str(path), "exec"), config)
    return config


class WebRecoveryApprovalTest(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.db = Path(td.name) / "jobs.db"
        with closing(self.connect()) as conn:
            apply_existing_jobs_ddl(conn)
            prepare_recovery_schema(conn)
            prepare_recovery_evidence_schema(conn)
            prepare_prior_execution_schema(conn)
            conn.executescript("""
                INSERT INTO plans(id,goal,status,created_at,updated_at)
                    VALUES ('p1','test','failed','before','before');
                INSERT INTO jobs(id,title,status,expires_at,plan_id,approved,attempts,created_at,updated_at)
                    VALUES ('j1','test','failed','later','p1',0,2,'before','before');
                INSERT INTO r4_plan_versions VALUES ('p1',3,10);
                INSERT INTO r4_job_versions VALUES ('j1',4,1,NULL,NULL);
            """)
        self.record_review("safe_to_retry", "review-1")
        self.config = load_r4_handler()
        self.assertFalse(self.config["_native_confirm"]("title", "message", require_native=True))
        self.prompts = []
        self.config["_native_confirm"] = self.confirm
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self.config["Handler"])
        self.server.r4_recovery_approval = R4.ApprovalIngress(
            self.connect, lambda headers: "server-operator" if headers.get("X-Test-Session") == "test" else None,
            self.assess, lambda actor, title, detail: actor == "server-operator",
        )
        thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def record_review(self, verdict, review_id):
        with closing(self.connect()) as conn:
            now = conn.execute("SELECT strftime('%Y-%m-%dT%H:%M:%fZ','now')").fetchone()[0]
            end = (datetime.fromisoformat(now) + timedelta(minutes=3)).isoformat(
                timespec="milliseconds",
            ).replace("+00:00", "Z")
            self.assertTrue(record_prior_execution_review(
                conn, PriorExecutionReview(review_id, R4.ApprovalBinding("p1", "j1", 4, 3, 10),
                                           "S-1-5-21-1234", "evidence:log-1", verdict, end),
                confirm_reviewer=lambda review: True,
                verify_evidence_reference=lambda db, review: review.evidence_ref == "evidence:log-1",
            ))

    def connect(self):
        conn = sqlite3.connect(self.db)
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def confirm(self, title, detail, *, require_native=False):
        self.assertTrue(require_native)
        self.prompts.append((title, detail))
        return True

    def assess(self, conn, binding, now):
        self.assertTrue(conn.in_transaction)
        self.assertEqual((binding.plan_id, binding.job_id, binding.job_version), ("p1", "j1", 4))
        end = (datetime.fromisoformat(now) + timedelta(minutes=2)).isoformat(
            timespec="milliseconds",
        ).replace("+00:00", "Z")
        return R4.RecoveryAssessment(end, end, True, True, True, 3)

    def call(self, *, nonce=True, session=True, payload=None, origin=None):
        headers = {"Origin": origin or "http://127.0.0.1"}
        if nonce:
            headers["X-DSH-Nonce"] = "test-nonce"
        if session:
            headers["X-Test-Session"] = "test"
        if payload is None:
            payload = {"plan_id": "p1", "job_id": "j1"}
        with closing(http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)) as conn:
            conn.request("POST", R4.API_PATH, body=json.dumps(payload), headers=headers)
            response = conn.getresponse()
            return response.status, json.loads(response.read())

    def evidence_count(self):
        with closing(self.connect()) as conn:
            return conn.execute("SELECT COUNT(*) FROM r4_recovery_evidence").fetchone()[0]

    def test_ui_gate_operator_and_client_supplied_proof(self):
        self.assertEqual(self.call(nonce=False)[0], 403)
        self.assertEqual(self.call(session=False)[0], 403)
        self.assertEqual(self.call(origin="https://external.invalid")[0], 403)
        self.assertEqual(self.call(payload={"plan_id": "p1", "job_id": "j1", "approved_by": "Boss"})[0], 400)
        self.assertEqual(self.call(payload={"plan_id": "p1", "job_id": "j1\n骗取确认"})[0], 400)
        self.assertEqual(self.prompts, [])
        self.assertEqual(self.evidence_count(), 0)

    def test_default_disabled_and_development_nonce_bypass_disabled(self):
        active = self.server.r4_recovery_approval
        self.server.r4_recovery_approval = None
        self.assertEqual(self.call()[0], 503)
        self.server.r4_recovery_approval = active
        self.config["os"].environ["PAI_DEV_INSECURE"] = "1"
        self.assertEqual(self.call()[0], 503)
        self.assertEqual(self.prompts, [])
        self.assertEqual(self.evidence_count(), 0)

    def test_native_denial_does_not_persist(self):
        self.config["_native_confirm"] = lambda *args, **kw: False
        self.assertEqual(self.call()[0], 403)
        self.assertEqual(self.evidence_count(), 0)

    def test_version_change_during_dialog_requires_fresh_confirmation(self):
        def confirm_then_change(*args, **kwargs):
            with closing(self.connect()) as conn, conn:
                conn.execute("UPDATE r4_job_versions SET job_version=5 WHERE job_id='j1'")
            return self.confirm(*args, **kwargs)

        self.config["_native_confirm"] = confirm_then_change
        self.assertEqual(self.call()[0], 409)
        self.assertIn("4 / 3 / 10", self.prompts[0][1])
        self.assertEqual(self.evidence_count(), 0)

    def test_authenticated_native_confirmation_records_only_approval(self):
        status, body = self.call()
        self.assertEqual(status, 201)
        self.assertIn("Job: j1", self.prompts[0][1])
        with closing(self.connect()) as conn:
            self.assertEqual(conn.execute(
                "SELECT approval_id, approved_by, plan_id, job_id, job_version FROM r4_recovery_evidence"
            ).fetchone(), (body["approval_id"], "server-operator", "p1", "j1", 4))
            self.assertEqual(conn.execute("SELECT status,attempts,approved FROM jobs").fetchone(), ("failed", 2, 0))
            self.assertEqual(conn.execute("SELECT status FROM plans").fetchone(), ("failed",))
            self.assertEqual(conn.execute("SELECT type FROM job_events ORDER BY seq DESC LIMIT 1").fetchone(),
                             ("r4_recovery_approved",))
            self.assertEqual(conn.execute("SELECT review_id FROM r4_recovery_review_links").fetchone(),
                             ("review-1",))

    def test_missing_review_blocks_even_after_both_confirmations(self):
        with closing(self.connect()) as conn, conn:
            conn.execute("DELETE FROM r4_prior_execution_reviews")
        self.assertEqual(self.call()[0], 409)
        self.assertEqual(self.evidence_count(), 0)

    def test_unverified_manual_evidence_is_not_recorded(self):
        with closing(self.connect()) as conn:
            review = PriorExecutionReview(
                "review-unverified", R4.ApprovalBinding("p1", "j1", 4, 3, 10),
                "S-1-5-21-1234", "evidence:missing", "safe_to_retry", "2099-01-01T00:00:00.000Z",
            )
            self.assertFalse(record_prior_execution_review(
                conn, review, confirm_reviewer=lambda x: True,
                verify_evidence_reference=lambda db, x: False,
            ))
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM r4_prior_execution_reviews").fetchone(), (1,))

    def test_reauthentication_failure_does_not_persist(self):
        from dataclasses import replace
        self.server.r4_recovery_approval = replace(
            self.server.r4_recovery_approval, reauthenticate_operator=lambda *args: False,
        )
        self.assertEqual(self.call()[0], 403)
        self.assertEqual(self.evidence_count(), 0)

    def test_newer_unsafe_review_blocks_linked_approval_at_recovery(self):
        status, body = self.call()
        self.assertEqual(status, 201)
        self.record_review("unsafe", "review-2")
        self.assertEqual(self.call()[0], 409)
        with closing(self.connect()) as conn:
            self.assertFalse(recover_job(
                conn, SqliteRecoveryStore(read_recovery_evidence),
                RecoveryRequest("p1", "j1", body["approval_id"], "req-1"),
            ))
            self.assertEqual(conn.execute("SELECT status FROM jobs").fetchone(), ("failed",))



if __name__ == "__main__":
    unittest.main()
