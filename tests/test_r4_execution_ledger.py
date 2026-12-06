from contextlib import closing
from dataclasses import replace
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from pai.r4_execution_ledger import (
    VerifiedExecutionEvent, append_verified_execution_event, build_ledger_verifier, prepare_execution_ledger,
)
from pai.r4_recovery_tx import recover_job
from pai.r4_source_bound_recovery import SourceBoundRecovery
import test_r4_source_bound_recovery as fixtures


class ExecutionLedgerTest(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.SourceBoundRecoveryTest()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.db = self.fixture.db
        prepare_execution_ledger(self.db)
        self.head = self.fixture.fixture.head
        self.observed = VerifiedExecutionEvent(
            "observe-1", "observed", self.head, "execution-owner", "2020-01-01T00:00:00.000Z", "a" * 64,
        )
        self.attested = replace(
            self.observed, event_id="attest-1", kind="attested", observed_at="2021-01-01T00:00:00.000Z",
            artifact_digest="b" * 64, disposition="not_dispatched", valid_until="2098-01-01T00:00:00.000Z",
        )
        self.authority = self.head
        self.verifier = build_ledger_verifier(lambda conn, binding: self.authority)
        self.service = SourceBoundRecovery(self.verifier)

    def add(self, event):
        def resolve(db, key):
            self.assertTrue(db.in_transaction)
            self.assertEqual(key, event.event_id)
            return event
        return append_verified_execution_event(self.db, event.event_id, resolve)

    def read(self, db=None):
        db = self.db if db is None else db
        db.execute("BEGIN")
        try:
            return self.verifier.read(db, self.head.binding)
        finally:
            db.rollback()

    def manual_review(self, review_id):
        self.db.execute("BEGIN")
        try:
            receipt = self.verifier.read_receipt(self.db, self.head)
        finally:
            self.db.rollback()
        self.assertIsNotNone(receipt)
        review_fixture = self.fixture.fixture
        review_fixture.gate = self.verifier
        review_fixture.receipt = receipt
        self.assertTrue(review_fixture.record(review_id))

    def issue(self):
        def resolve(conn, key):
            grant = self.fixture.resolve(conn, key)
            return replace(grant, prior_review_id="new-review")
        return self.service.record(self.db, self.fixture.request.approval_id, resolve)

    def test_persisted_receipt_binds_a_fresh_manual_review_and_is_used_in_recovery(self):
        self.assertTrue(self.add(self.observed))
        self.assertTrue(self.add(self.attested))
        self.assertIsNone(self.read())  # A prior human review with a different receipt is not valid.
        self.manual_review("new-review")
        self.assertTrue(self.issue())
        self.assertTrue(recover_job(self.db, self.service.recovery_store(), self.fixture.request))
        self.assertEqual(self.db.execute("SELECT status,attempts FROM jobs").fetchone(), ("pending", 2))

    def test_persisted_receipt_still_needs_current_authority_after_reopen(self):
        self.assertTrue(self.add(self.observed))
        self.assertTrue(self.add(self.attested))
        self.manual_review("new-review")
        with TemporaryDirectory() as td:
            path = Path(td) / "isolated.db"
            with closing(sqlite3.connect(path)) as saved:
                self.db.backup(saved)
            with closing(sqlite3.connect(path)) as reopened:
                self.assertIsNotNone(self.read(reopened))
                self.authority = None
                self.assertIsNone(self.read(reopened))

    def test_new_generation_refuses_delayed_old_attestation_even_before_new_receipt(self):
        self.assertTrue(self.add(self.observed))
        self.assertTrue(self.add(self.attested))
        self.manual_review("new-review")
        self.assertTrue(self.issue())
        newer = replace(self.head, execution_id="new-execution", generation=self.head.generation + 1)
        self.authority = newer
        self.assertIsNone(self.read())
        self.assertTrue(self.add(replace(self.observed, event_id="observe-2", execution=newer)))
        self.assertIsNone(self.read())
        self.assertFalse(self.add(replace(self.attested, event_id="attest-delayed")))
        self.assertFalse(recover_job(self.db, self.service.recovery_store(), self.fixture.request))

    def test_missing_approval_duplicate_event_and_wrong_binding_are_rejected(self):
        self.assertFalse(append_verified_execution_event(self.db, "observe-1", lambda *_: None))
        altered = replace(self.head, binding=replace(self.head.binding, job_version=91))
        self.assertFalse(self.add(replace(self.observed, execution=altered)))
        self.assertFalse(self.add(self.attested))  # No observed execution.
        self.assertTrue(self.add(self.observed))
        self.assertFalse(self.add(self.observed))
        self.assertFalse(self.add(replace(self.observed, event_id="duplicate-head")))
        self.assertFalse(self.add(replace(self.attested, artifact_digest="not-a-verified-digest")))
        self.assertEqual(self.db.execute("SELECT count(*) FROM r4_execution_ledger").fetchone(), (1,))

    def test_revoking_receipt_stops_recovery_and_cannot_be_overwritten(self):
        self.assertTrue(self.add(self.observed))
        self.assertTrue(self.add(self.attested))
        self.manual_review("new-review")
        self.assertTrue(self.issue())
        revoke = replace(self.observed, event_id="revoke-1", kind="revoked",
                         observed_at="2020-02-01T00:00:00.000Z")
        self.assertTrue(self.add(revoke))
        self.assertFalse(self.add(replace(self.attested, event_id="attest-later",
                                          observed_at="2023-01-01T00:00:00.000Z")))
        self.assertFalse(recover_job(self.db, self.service.recovery_store(), self.fixture.request))
        self.assertEqual(self.db.execute("SELECT status,attempts FROM jobs").fetchone(), ("failed", 2))
