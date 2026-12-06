from dataclasses import replace
import sqlite3
import unittest

from pai.r4_attempt_policy import AuthorizedPolicyChange, apply_authorized_policy_change, prepare_attempt_policy_schema
from pai.r4_execution_evidence import ExecutionEvidenceVerifier, ExecutionReceipt, LatestExecution
from pai.r4_plan_definition import (
    JobDependencies, PlanDefinition, prepare_plan_definition_schema,
    register_new_plan_definition, registered_plan_definition_digest,
)
from pai.r4_prior_execution_reviews import (
    ApprovalBinding, PriorExecutionReview, prepare_prior_execution_schema, record_prior_execution_review,
)
from pai.r4_recovery_evidence import prepare_recovery_evidence_schema
from pai.r4_sqlite_store import prepare_recovery_schema
from test_r4_sqlite_store import apply_existing_jobs_ddl


class ExecutionEvidenceTest(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.execute("PRAGMA foreign_keys=ON")
        apply_existing_jobs_ddl(self.db)
        prepare_recovery_schema(self.db)
        prepare_recovery_evidence_schema(self.db)
        prepare_prior_execution_schema(self.db)
        prepare_plan_definition_schema(self.db)
        prepare_attempt_policy_schema(self.db)
        self.binding = ApprovalBinding("p", "j", 4, 3, 10)
        self.head = LatestExecution(self.binding, "last-exec", 2)
        self.end = "2099-01-01T00:00:00.000Z"
        self.receipt = ExecutionReceipt(
            self.head, "a" * 64, "not_dispatched", "2020-01-01T00:00:00.000Z", "2098-01-01T00:00:00.000Z",
        )
        self.gate = ExecutionEvidenceVerifier(self.read_head, self.read_receipt)
        self.assertTrue(register_new_plan_definition(
            self.db, PlanDefinition("p", self.end, "v1", (JobDependencies("j", ()),)),
        ))
        self.db.execute("BEGIN")
        digest = registered_plan_definition_digest(self.db, "p", "v1")
        self.db.rollback()
        self.approval = AuthorizedPolicyChange("a1", "approve", "p", "v1", digest, "test-owner", self.end, 4)
        self.assertTrue(apply_authorized_policy_change(self.db, "a1", lambda *_: self.approval))
        with self.db:
            self.db.execute("INSERT INTO plans(id,goal,status,created_at,updated_at) VALUES ('p','fixture','failed','t','t')")
            self.db.execute("INSERT INTO jobs(id,title,status,attempts,expires_at,plan_id,created_at,updated_at) "
                            "VALUES ('j','fixture','failed',2,'legacy','p','t','t')")
            self.db.execute("INSERT INTO r4_plan_versions VALUES ('p',3,10)")
            self.db.execute("INSERT INTO r4_job_versions VALUES ('j',4,1,NULL,NULL)")

    def read_head(self, conn, binding):
        self.assertIs(conn, self.db)
        self.assertTrue(conn.in_transaction)
        return self.head

    def read_receipt(self, conn, execution):
        self.assertIs(conn, self.db)
        self.assertTrue(conn.in_transaction)
        self.assertEqual(execution, self.head)
        return self.receipt

    def record(self, review_id="review-1", verdict="safe_to_retry", evidence_ref=None):
        return record_prior_execution_review(
            self.db,
            PriorExecutionReview(review_id, self.binding, "test-reviewer",
                                 evidence_ref or self.receipt.reference, verdict, self.end),
            confirm_reviewer=lambda _: True,  # Only the fixture simulates human approval.
            verify_evidence_reference=self.gate.verify_review_reference,
        )

    def read(self):
        self.db.execute("BEGIN")
        try:
            return self.gate.read_recovery_inputs(self.db, self.binding)
        finally:
            self.db.rollback()

    def test_matching_safe_review_and_policy_are_required_in_one_transaction(self):
        self.assertIsNone(self.read())
        self.assertTrue(self.record())
        inputs = self.read()
        self.assertEqual(inputs.prior_execution.execution, self.head)
        self.assertEqual(inputs.prior_execution.review_id, "review-1")
        self.assertEqual(inputs.attempt_policy.limit, 4)
        self.assertEqual(inputs.valid_until, self.receipt.valid_until)
        self.assertEqual(self.db.execute("SELECT status,attempts FROM jobs").fetchone(), ("failed", 2))
        with self.assertRaises(ValueError):
            self.gate.read(self.db, self.binding)

    def test_missing_execution_or_receipt_cannot_be_replaced_by_a_legacy_event(self):
        self.assertTrue(self.record())
        with self.db:
            self.db.execute("INSERT INTO job_events(job_id,type,payload,at) VALUES ('j','failed','{}','t')")
        old = self.head
        self.head = None
        self.assertIsNone(self.read())
        self.head = old
        self.receipt = None
        self.assertIsNone(self.read())

    def test_execution_generation_or_digest_change_invalidates_old_human_review(self):
        self.assertTrue(self.record())
        self.head = replace(self.head, generation=3)
        self.assertIsNone(self.read())  # An old execution receipt is rejected.
        self.receipt = replace(self.receipt, execution=self.head)
        self.assertIsNone(self.read())  # Even the new receipt needs a new human review.
        self.assertTrue(self.record("review-2"))
        self.assertIsNotNone(self.read())
        self.receipt = replace(self.receipt, digest="b" * 64)
        self.assertIsNone(self.read())

    def test_unknown_unsafe_and_wrong_reference_do_not_become_safe(self):
        self.assertFalse(self.record(evidence_ref="exec:lookalike"))
        for disposition in ("unsafe", "unknown", "invented"):
            with self.subTest(disposition=disposition):
                self.receipt = replace(self.receipt, disposition=disposition)
                self.assertFalse(self.record())
        self.receipt = replace(self.receipt, disposition="effects_cleared")
        self.assertTrue(self.record())
        self.assertTrue(self.record("review-newer", verdict="unknown"))
        self.assertIsNone(self.read())

    def test_future_observation_and_expired_receipt_fail_closed(self):
        original = self.receipt
        for receipt in (
            replace(original, valid_until="2000-01-01T00:00:00.000Z"),
            replace(original, observed_at="2097-01-01T00:00:00.000Z"),
            replace(original, observed_at="2020-02-31T00:00:00.000Z"),
        ):
            self.receipt = receipt
            self.assertFalse(self.record())
        self.receipt = original
        self.assertTrue(self.record())
        self.receipt = replace(original, valid_until="2000-01-01T00:00:00.000Z")
        self.assertIsNone(self.read())

    def test_policy_revocation_blocks_even_with_valid_human_and_execution_proof(self):
        self.assertTrue(self.record())
        revoke = replace(self.approval, authorization_id="r1", limit=None, action="revoke")
        self.assertTrue(apply_authorized_policy_change(self.db, "r1", lambda *_: revoke))
        self.assertIsNone(self.read())
