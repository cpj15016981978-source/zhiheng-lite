from contextlib import closing
from dataclasses import replace
import sqlite3
import unittest

from pai import job_runner as JR
from pai.r4_prior_execution_reviews import ApprovalBinding
from pai.r4_worker_settlement import (
    AuthorizedSettlement, prepare_worker_settlement_schema,
    read_settled_failed_execution, settle_verified_execution,
)
import test_r4_worker_boundary as fixtures


class WorkerSettlementTest(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.R4WorkerBoundaryTest()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        with closing(JR._conn()) as db:
            prepare_worker_settlement_schema(db)
            self.ticket = self.fixture.boundary.claim(db, "j")
        self.assertIsNotNone(self.ticket)
        self.grant = AuthorizedSettlement(
            "settle-1", self.ticket, self.ticket.binding, "not_dispatched", True,
            "verified-owner", "a" * 64, "2099-01-01T00:00:00.000Z",
        )

    def settle(self, grant=None):
        grant = grant or self.grant

        def resolve(db, key):
            self.assertTrue(db.in_transaction)
            self.assertEqual(key, grant.authorization_id)
            return grant

        with closing(JR._conn()) as db:
            return settle_verified_execution(db, grant.authorization_id, resolve)

    def dispatch(self):
        with closing(JR._conn()) as db:
            return self.fixture.boundary.record_dispatch_intent(db, self.ticket)

    def read_for_recovery(self, binding):
        with closing(JR._conn()) as db, db:
            db.execute("BEGIN")
            return read_settled_failed_execution(db, binding)

    def test_verified_not_dispatched_is_fenced_without_consuming_an_attempt(self):
        self.assertTrue(self.settle())
        self.assertFalse(self.settle())
        self.assertFalse(self.settle(replace(self.grant, authorization_id="settle-2")))
        self.assertIsNone(self.dispatch())
        state, versions, _ = self.fixture.state()
        self.assertEqual((state, versions), (("failed", 1), (6, 12)))
        self.assertEqual(JR.get("j")["approved"], 0)
        self.assertEqual([x["type"] for x in JR.events("j")], ["r4_execution_claimed", "r4_execution_settled"])

    def test_verified_post_dispatch_failure_counts_once_and_is_never_requeued(self):
        self.assertIsNotNone(self.dispatch())
        self.assertFalse(self.settle())  # Intent means absence of dispatch cannot be inferred.
        failed = replace(self.grant, outcome="failed_effects_cleared")
        self.assertTrue(self.settle(failed))
        self.assertFalse(self.settle(failed))
        self.assertEqual(self.fixture.state()[0], ("failed", 2))

    def test_completed_requires_dispatch_intent_and_has_no_failure_proof(self):
        completed = replace(self.grant, outcome="completed")
        self.assertFalse(self.settle(completed))
        self.assertIsNotNone(self.dispatch())
        self.assertTrue(self.settle(completed))
        self.assertEqual(self.fixture.state()[0], ("done", 1))
        self.assertIsNone(self.read_for_recovery(ApprovalBinding("p", "j", 6, 3, 12)))

    def test_unknown_stale_unscoped_or_expired_settlement_does_not_mutate(self):
        with closing(JR._conn()) as db:
            self.assertFalse(settle_verified_execution(db, "unverified", lambda *_: None))
        for delta in (
            {"outcome": "unknown"}, {"execution_quiesced": False}, {"artifact_digest": ""},
            {"valid_until": "2000-01-01T00:00:00.000Z"},
            {"ticket": replace(self.ticket, execution_id="not-this-ticket")},
            {"ticket": replace(self.ticket, generation=2)},
            {"current_binding": replace(self.ticket.binding, job_version=4)},
        ):
            with self.subTest(delta=delta):
                self.assertFalse(self.settle(replace(self.grant, **delta)))
        self.assertEqual(self.fixture.state(), (("running", 1), (5, 11), [(1, None)]))

    def test_live_aggregate_version_must_match_even_for_same_job_execution(self):
        with closing(JR._conn()) as db, db:
            db.execute("UPDATE r4_plan_versions SET aggregate_input_version=12 WHERE plan_id='p'")
        self.assertFalse(self.settle())
        current = replace(self.grant, current_binding=replace(self.ticket.binding, aggregate_input_version=12))
        self.assertTrue(self.settle(current))
        self.assertEqual(self.fixture.state()[1], (6, 13))

    def test_failed_execution_source_waits_for_authoritative_plan_aggregation(self):
        self.assertTrue(self.settle())
        self.assertIsNone(self.read_for_recovery(ApprovalBinding("p", "j", 6, 3, 12)))
        with closing(JR._conn()) as db, db:
            # Emulate a separately authorized aggregate transition, not part of settlement.
            db.execute("UPDATE plans SET status='failed' WHERE id='p'")
            db.execute("UPDATE r4_plan_versions SET lifecycle_version=4 WHERE plan_id='p'")
        current = ApprovalBinding("p", "j", 6, 4, 12)
        evidence = self.read_for_recovery(current)
        self.assertEqual(evidence.disposition, "not_dispatched")
        self.assertEqual(evidence.execution.binding, current)
        self.assertEqual(evidence.execution.execution_id, self.ticket.execution_id)
        self.assertIsNone(self.read_for_recovery(replace(current, job_version=5)))

    def test_audit_error_rolls_back_settlement_fence_and_all_versions(self):
        self.fixture.deny_audit_event("r4_execution_settled")
        with self.assertRaises(sqlite3.IntegrityError):
            self.settle()
        self.assertEqual(self.fixture.state(), (("running", 1), (5, 11), [(1, None)]))
        with closing(JR._conn()) as db:
            self.assertIsNone(db.execute("SELECT settled_at FROM r4_worker_executions").fetchone()[0])
            self.assertEqual(db.execute("SELECT count(*) FROM r4_worker_settlements").fetchone()[0], 0)
