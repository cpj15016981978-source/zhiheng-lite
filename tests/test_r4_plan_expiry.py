from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
import sqlite3
from threading import Barrier
import unittest

from pai import job_runner as JR
from pai.r4_plan_expiry import PlanExpiryCoordinator, prepare_plan_expiry_schema
import test_r4_plan_aggregation as fixtures


class PlanExpiryTest(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.PlanAggregationIntegrationTest()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        ticket = self.fixture.claim(dispatch=True)
        with closing(JR._conn()) as db, db:
            db.execute("UPDATE r4_plan_definitions SET deadline_at='2000-01-01T00:00:00.000Z'")
        self.assertTrue(self.fixture.settle(ticket, "completed"))
        with closing(JR._conn()) as db:
            prepare_plan_expiry_schema(db)
            self.candidate = db.execute("SELECT candidate_id FROM r4_plan_expiry_candidates").fetchone()[0]
        self.coordinator = PlanExpiryCoordinator(30, 2)

    def claim(self):
        with closing(JR._conn()) as db:
            return self.coordinator.claim(db, self.candidate)

    def process(self, lease):
        with closing(JR._conn()) as db:
            return self.coordinator.process(db, lease)

    def mark_lease_expired(self):
        with closing(JR._conn()) as db, db:
            db.execute("UPDATE r4_plan_expiry_leases SET lease_until='2000-01-01T00:00:00.000Z'")

    def candidate_state(self):
        with closing(JR._conn()) as db:
            return tuple(db.execute("SELECT status,attempts,last_error_code FROM r4_plan_expiry_candidates").fetchone())

    def test_consumption_advances_lifecycle_and_records_stop_intent_but_not_expired(self):
        lease = self.claim()
        self.assertIsNotNone(lease)
        self.assertIsNone(self.claim())
        self.assertEqual(self.process(lease), "consumed")
        self.assertIsNone(self.process(lease))
        self.assertEqual(self.fixture.observe(), (("cancelling", 4, 12), ("done", 1)))
        self.assertEqual(self.candidate_state(), ("consumed", 1, None))
        with closing(JR._conn()) as db:
            self.assertEqual(tuple(db.execute(
                "SELECT cancelling_lifecycle_version,reason FROM r4_plan_expiry_intents",
            ).fetchone()), (4, "deadline_expired"))

    def test_old_lease_cannot_advance_plan_and_attempts_are_bounded(self):
        first = self.claim()
        self.mark_lease_expired()
        self.assertIsNone(self.process(first))
        current = self.claim()
        self.assertIsNotNone(current)
        self.assertNotEqual(first.token, current.token)
        self.assertIsNone(self.process(first))
        self.assertIsNone(self.process(replace(current, token="forged")))
        self.mark_lease_expired()
        self.assertIsNone(self.claim())
        self.assertEqual(self.candidate_state(), ("needs_manual_review", 2, "expiry_attempts_exhausted"))
        self.assertEqual(self.fixture.observe()[0][0], "running")

    def test_concurrent_claims_have_one_winner(self):
        b = Barrier(2)

        def take():
            b.wait(timeout=5)
            return self.claim()

        with ThreadPoolExecutor(max_workers=2) as pool:
            future = [pool.submit(take) for _ in range(2)]
            self.assertEqual(sum(f.result(timeout=10) is not None for f in future), 1)
        self.assertEqual(self.candidate_state(), ("processing", 1, None))

    def test_current_completion_and_deadline_are_rechecked_after_aggregate_change(self):
        lease = self.claim()
        with closing(JR._conn()) as db, db:
            db.execute("UPDATE r4_plan_definitions SET deadline_at='2099-01-01T00:00:00.000Z'")
            db.execute("UPDATE r4_plan_versions SET aggregate_input_version=13 WHERE plan_id='p'")
        self.assertEqual(self.process(lease), "superseded")
        self.assertEqual(self.candidate_state(), ("superseded", 1, "completion_not_late"))
        self.assertEqual(self.fixture.observe()[0], ("running", 3, 13))

    def test_current_aggregate_can_still_confirm_late_without_old_candidate_evidence(self):
        lease = self.claim()
        with closing(JR._conn()) as db, db:
            db.execute("UPDATE r4_plan_expiry_candidates SET completion_evidence_refs='{}'")
            db.execute("UPDATE r4_plan_versions SET aggregate_input_version=13 WHERE plan_id='p'")
        self.assertEqual(self.process(lease), "consumed")
        with closing(JR._conn()) as db:
            refs, version = db.execute("SELECT completion_evidence_refs,aggregate_input_version "
                                       "FROM r4_plan_expiry_candidates").fetchone()
        self.assertIn('"j"', refs)
        self.assertEqual(version, 13)
        self.assertEqual(self.fixture.observe()[0], ("cancelling", 4, 13))

    def test_protected_lifecycle_is_not_overwritten(self):
        lease = self.claim()
        with closing(JR._conn()) as db, db:
            db.execute("UPDATE plans SET status='cancelled' WHERE id='p'")
            db.execute("UPDATE r4_plan_versions SET lifecycle_version=4 WHERE plan_id='p'")
        self.assertEqual(self.process(lease), "superseded")
        self.assertEqual(self.fixture.observe()[0], ("cancelled", 4, 12))

    def test_five_minute_watchdog_escalates_once_without_mutating_plan(self):
        lease = self.claim()
        with closing(JR._conn()) as db:
            with db:
                db.execute("UPDATE r4_plan_expiry_candidates SET detected_at='2000-01-01T00:00:00.000Z'")
            scan = self.coordinator.scan_for_review(db, limit=1)
            self.assertEqual((scan.examined, scan.escalated, scan.next_cursor), (1, 1, self.candidate))
            self.assertEqual(self.coordinator.scan_for_review(db).escalated, 0)
        self.assertIsNone(self.process(lease))
        self.assertEqual(self.candidate_state(), ("needs_manual_review", 1, "expiry_review_timeout"))
        self.assertEqual(self.fixture.observe()[0], ("running", 3, 12))

    def test_stop_intent_write_failure_rolls_back_plan_candidate_and_audit(self):
        lease = self.claim()
        with closing(JR._conn()) as db, db:
            db.execute("""CREATE TRIGGER deny_intent BEFORE INSERT ON r4_plan_expiry_intents
                       BEGIN SELECT RAISE(ABORT,'fixture failure'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.process(lease)
        self.assertEqual(self.fixture.observe()[0], ("running", 3, 12))
        self.assertEqual(self.candidate_state(), ("processing", 1, None))
        with closing(JR._conn()) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM r4_plan_expiry_leases").fetchone()[0], 1)
            self.assertEqual(db.execute(
                "SELECT count(*) FROM r4_plan_aggregation_events WHERE kind='expiry_consumed'",
            ).fetchone()[0], 0)
