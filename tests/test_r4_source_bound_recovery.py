from contextlib import closing
from dataclasses import replace
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from pai.r4_attempt_policy import apply_authorized_policy_change
from pai.r4_execution_evidence import ExecutionEvidenceVerifier
from pai.r4_recovery_approval import ConfirmedRecoveryApproval, RECOVERY_APPROVAL_ACTION, record_recovery_approval
from pai.r4_recovery_evidence import read_review_bound_recovery_evidence
from pai.r4_sqlite_store import SqliteRecoveryStore
from pai.r4_recovery_tx import RecoveryRequest, recover_job
from pai.r4_source_bound_recovery import SourceBoundRecovery, prepare_recovery_source_links
from pai.r4_web_approval import ApprovalIngress, RecoveryAssessment
import test_r4_execution_evidence as fixtures


class SourceBoundRecoveryTest(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.ExecutionEvidenceTest()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.db = self.fixture.db
        self.assertTrue(self.fixture.record())
        self.service = SourceBoundRecovery(self.fixture.gate)
        prepare_recovery_source_links(self.db)
        self.request = RecoveryRequest("p", "j", "approval", "request")

    def resolve(self, conn, key):
        self.assertTrue(conn.in_transaction)
        now = conn.execute("SELECT strftime('%Y-%m-%dT%H:%M:%fZ','now')").fetchone()[0]
        return ConfirmedRecoveryApproval(
            key, RECOVERY_APPROVAL_ACTION, "test-reviewer", "j", "p", "recover",
            4, 3, 10, now, self.fixture.end, now, self.fixture.end, True, True, True, 4, "review-1",
        )

    def issue(self):
        return self.service.record(self.db, "approval", self.resolve)

    def recover(self):
        return recover_job(self.db, self.service.recovery_store(), self.request)

    def test_issue_then_consume_caps_expiry_stores_stamp_and_preserves_attempts(self):
        self.assertTrue(self.issue())
        self.assertEqual(self.db.execute(
            "SELECT approval_expires_at,evidence_expires_at FROM r4_recovery_evidence",
        ).fetchone(), (self.fixture.receipt.valid_until,) * 2)
        self.assertEqual(self.db.execute(
            "SELECT policy_approval_id,execution_evidence_ref FROM r4_recovery_source_links",
        ).fetchone(), ("a1", self.fixture.receipt.reference))
        self.assertEqual(self.db.execute("SELECT status,attempts FROM jobs").fetchone(), ("failed", 2))
        self.assertTrue(self.recover())
        self.assertEqual(self.db.execute("SELECT status,attempts,approved FROM jobs").fetchone(), ("pending", 2, 0))
        self.assertFalse(self.recover())

    def test_missing_source_at_write_does_not_create_any_approval(self):
        self.fixture.receipt = None
        self.assertFalse(self.issue())
        for table in ("r4_recovery_evidence", "r4_recovery_review_links", "r4_recovery_source_links"):
            self.assertEqual(self.db.execute(f"SELECT count(*) FROM {table}").fetchone(), (0,))

    def test_revocation_or_new_execution_after_write_blocks_consume(self):
        self.assertTrue(self.issue())
        old = self.fixture.head
        self.fixture.head = replace(old, generation=old.generation + 1)
        self.assertFalse(self.recover())
        self.fixture.head = old
        revoke = replace(self.fixture.approval, authorization_id="r1", action="revoke", limit=None)
        self.assertTrue(apply_authorized_policy_change(self.db, "r1", lambda *_: revoke))
        self.assertFalse(self.recover())
        self.assertEqual(self.db.execute("SELECT status,attempts FROM jobs").fetchone(), ("failed", 2))
        self.assertEqual(self.db.execute("SELECT count(*) FROM r4_recovery_receipts").fetchone(), (0,))

    def test_old_approval_missing_the_source_link_cannot_be_consumed(self):
        self.assertFalse(record_recovery_approval(self.db, "approval", self.resolve))
        # All mutations are to this test fixture. Simulate a pre-cutover approval.
        self.db.execute("DROP TABLE r4_recovery_source_links")
        self.assertTrue(record_recovery_approval(self.db, "approval", self.resolve))
        prepare_recovery_source_links(self.db)
        self.assertFalse(self.recover())

    def test_configured_database_cannot_downgrade_to_the_legacy_reader(self):
        self.assertTrue(self.issue())
        legacy = SqliteRecoveryStore(read_review_bound_recovery_evidence)
        self.assertFalse(recover_job(self.db, legacy, self.request))
        self.assertTrue(self.recover())

    def test_source_stamp_failure_rolls_back_links_approval_and_audit(self):
        self.db.execute("""CREATE TRIGGER deny_stamp BEFORE INSERT ON r4_recovery_source_links
                           BEGIN SELECT RAISE(ABORT,'denied stamp'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.issue()
        for table in ("r4_recovery_evidence", "r4_recovery_review_links", "r4_recovery_source_links"):
            self.assertEqual(self.db.execute(f"SELECT count(*) FROM {table}").fetchone(), (0,))
        self.assertEqual(self.db.execute(
            "SELECT count(*) FROM job_events WHERE type='r4_recovery_approved'",
        ).fetchone(), (0,))

    def test_web_ingress_uses_strict_writer_without_skipping_human_confirmation(self):
        with TemporaryDirectory() as td:
            path = Path(td) / "isolated.db"
            with closing(sqlite3.connect(path)) as file_db:
                self.db.backup(file_db)

            def connect():
                db = sqlite3.connect(path)
                db.execute("PRAGMA foreign_keys=ON")
                return db

            source = SourceBoundRecovery(ExecutionEvidenceVerifier(
                lambda conn, binding: self.fixture.head, lambda conn, head: self.fixture.receipt,
            ))
            ingress = source.bind_web_ingress(ApprovalIngress(
                connect, lambda headers: "operator",
                lambda *_: RecoveryAssessment(self.fixture.end, self.fixture.end, True, True, True, 4),
                lambda actor, title, detail: actor == "operator",
            ))
            body = {"plan_id": "p", "job_id": "j"}
            self.assertEqual(ingress.approve(body, {}, lambda *_: False)[0], 403)
            receipt = self.fixture.receipt
            self.fixture.receipt = None
            self.assertEqual(ingress.approve(body, {}, lambda *_: True)[0], 409)
            self.fixture.receipt = receipt
            code, result = ingress.approve(body, {}, lambda *_: True)
            self.assertEqual(code, 201)
            with closing(connect()) as file_db:
                self.assertEqual(file_db.execute("SELECT approval_id FROM r4_recovery_source_links").fetchall(),
                                 [(result["approval_id"],)])
