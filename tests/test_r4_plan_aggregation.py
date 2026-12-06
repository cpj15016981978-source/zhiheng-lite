from contextlib import closing
from dataclasses import replace
import sqlite3
import unittest

from pai import job_runner as JR
from pai.r4_plan_aggregation import AggregateRequest, PendingQualification, PlanAggregator, prepare_plan_aggregation_schema
from pai.r4_plan_contract import EligibilityAuthority, EligibilitySnapshot
from pai.r4_worker_settlement import AuthorizedSettlement, prepare_worker_settlement_schema, settle_verified_execution
import test_r4_worker_boundary as fixtures


class PlanAggregationIntegrationTest(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.R4WorkerBoundaryTest()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.aggregator = PlanAggregator(lambda *_: None)
        self.boundary = replace(self.fixture.boundary, aggregator=self.aggregator)
        with closing(JR._conn()) as db:
            prepare_worker_settlement_schema(db)
            prepare_plan_aggregation_schema(db)

    def observe(self):
        with closing(JR._conn()) as db:
            p = tuple(db.execute("SELECT status,lifecycle_version,aggregate_input_version FROM plans "
                                 "JOIN r4_plan_versions ON plan_id=id WHERE id='p'").fetchone())
            j = tuple(db.execute("SELECT status,attempts FROM jobs WHERE id='j'").fetchone())
        return p, j

    def project(self, lifecycle=3, version=10, key="recompute", aggregator=None):
        with closing(JR._conn()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            return (aggregator or self.aggregator).apply(
                db, AggregateRequest("p", lifecycle, version, "test", key),
            )

    def claim(self, *, dispatch=False):
        with closing(JR._conn()) as db:
            ticket = self.boundary.claim(db, "j")
            self.assertIsNotNone(ticket)
            if dispatch:
                self.assertIsNotNone(self.boundary.record_dispatch_intent(db, ticket))
        return ticket

    def settle(self, ticket, outcome):
        grant = AuthorizedSettlement(
            "finish-1", ticket, ticket.binding, outcome, True, "owner", "a" * 64, "2099-01-01T00:00:00.000Z",
        )
        with closing(JR._conn()) as db:
            return settle_verified_execution(db, "finish-1", lambda *_: grant, aggregator=self.aggregator)

    def fake_pending(self, next_attempt_at=None, version=10, expires="2099-01-01T00:00:00.000Z", reason="never_started"):
        def read(db, binding):
            self.assertTrue(db.in_transaction)
            snapshot = EligibilitySnapshot("j", "valid", 8, 9, 10, "2020-01-01T00:00:00.000Z", expires)
            authority = EligibilityAuthority("j", 8, 9, 10, "not-the-authoritative-clock")
            return PendingQualification(replace(binding, aggregate_input_version=version),
                                        reason, snapshot, authority, next_attempt_at)
        return PlanAggregator(read)

    def test_claim_and_settlement_commit_real_plan_states_with_current_versions(self):
        with closing(JR._conn()) as db:
            self.assertIsNone(self.fixture.boundary.claim(db, "j"))  # Cannot omit the opted-in aggregator.
        ticket = self.claim(dispatch=True)
        self.assertEqual(self.observe(), (("running", 3, 11), ("running", 1)))
        self.assertTrue(self.settle(ticket, "completed"))
        self.assertEqual(self.observe(), (("succeeded", 4, 12), ("done", 1)))

    def test_failed_result_aggregates_without_requeueing_or_resetting_attempts(self):
        ticket = self.claim(dispatch=True)
        self.assertTrue(self.settle(ticket, "failed_effects_cleared"))
        self.assertEqual(self.observe(), (("failed", 4, 12), ("failed", 2)))

    def test_protected_plan_is_audited_once_and_never_overwritten(self):
        ticket = self.claim()
        self.assertTrue(self.settle(ticket, "not_dispatched"))
        self.assertIsNone(self.project(version=12))  # Old lifecycle.
        for _ in range(2):
            self.assertEqual(self.project(lifecycle=4, version=12).disposition, "protected")
        with closing(JR._conn()) as db:
            self.assertEqual(db.execute("""
                SELECT count(*) FROM r4_plan_aggregation_events WHERE kind='aggregation_skipped_protected_state'
            """).fetchone()[0], 1)
        self.assertEqual(self.observe(), (("failed", 4, 12), ("failed", 1)))

    def test_expired_mismatched_or_held_eligibility_fails_closed(self):
        out = self.project(aggregator=self.fake_pending())
        self.assertEqual((out.status, out.rule), ("waiting", "3"))  # Unknown persisted pending reason.
        with closing(JR._conn()) as db, db:
            db.execute("UPDATE r4_job_versions SET pending_reason='never_started'")
        self.assertEqual(self.project(aggregator=self.fake_pending(version=9)).rule, "3")
        self.assertEqual(self.project(aggregator=self.fake_pending(expires="2020-02-30T00:00:00.000Z")).rule, "3")
        self.assertEqual(self.project(aggregator=self.fake_pending()).rule, "4b")
        self.assertEqual(self.observe(), (("running", 3, 10), ("pending", 1)))

    def test_retry_before_due_stays_waiting_and_missing_time_cannot_be_ready(self):
        with closing(JR._conn()) as db, db:
            db.execute("UPDATE r4_job_versions SET pending_reason='retry_scheduled'")
        for due in (None, "2099-01-01T00:00:00.000Z", "bad"):
            self.assertEqual(self.project(aggregator=self.fake_pending(due, reason="retry_scheduled")).rule, "3")
        self.assertEqual(self.project(aggregator=self.fake_pending("2021-01-01T00:00:00.000Z",
                                                                  reason="retry_scheduled")).rule, "4b")

    def test_late_completion_creates_one_candidate_but_does_not_set_success(self):
        ticket = self.claim(dispatch=True)
        with closing(JR._conn()) as db, db:
            db.execute("UPDATE r4_plan_definitions SET deadline_at='2000-01-01T00:00:00.000Z'")
        self.assertTrue(self.settle(ticket, "completed"))
        self.assertEqual(self.observe(), (("running", 3, 12), ("done", 1)))
        self.assertEqual(self.project(version=12).disposition, "expiry_candidate")
        with closing(JR._conn()) as db:
            row = db.execute("SELECT count(*),status FROM r4_plan_expiry_candidates").fetchone()
            self.assertEqual(tuple(row), (1, "pending"))

    def test_candidate_write_failure_rolls_back_job_settlement_and_plan_input(self):
        ticket = self.claim(dispatch=True)
        with closing(JR._conn()) as db, db:
            db.execute("UPDATE r4_plan_definitions SET deadline_at='2000-01-01T00:00:00.000Z'")
            db.execute("""CREATE TRIGGER deny_candidate BEFORE INSERT ON r4_plan_expiry_candidates
                       BEGIN SELECT RAISE(ABORT,'fixture candidate failure'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.settle(ticket, "completed")
        self.assertEqual(self.observe(), (("running", 3, 11), ("running", 1)))
        with closing(JR._conn()) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM r4_worker_settlements").fetchone()[0], 0)

    def test_invalid_deadline_keeps_plan_and_creates_diagnostic_not_expiry(self):
        ticket = self.claim(dispatch=True)
        with closing(JR._conn()) as db, db:
            db.execute("UPDATE r4_plan_definitions SET deadline_at='bad'")
        self.assertTrue(self.settle(ticket, "completed"))
        self.assertEqual(self.observe(), (("running", 3, 12), ("done", 1)))
        with closing(JR._conn()) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM r4_plan_expiry_candidates").fetchone()[0], 0)
            self.assertEqual(db.execute("""
                SELECT count(*) FROM r4_plan_aggregation_events WHERE kind='deadline_invalid'
            """).fetchone()[0], 1)
