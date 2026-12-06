from contextlib import closing
from dataclasses import replace
import sqlite3
import unittest

from pai import job_runner as JR
from pai.r4_eligibility_store import (
    EligibilityContext, EligibilityEvaluator, EvaluationDecision, prepare_eligibility_schema, scan_eligibility,
)
from pai.r4_plan_aggregation import PlanAggregator
import test_r4_plan_aggregation as fixtures


class EligibilityStoreTest(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.PlanAggregationIntegrationTest()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.version = 9
        self.rule = 10
        self.reason = "never_started"
        self.next_attempt_at = None
        self.decision = EvaluationDecision(True, "2099-01-01T00:00:00.000Z")
        self.evaluator = EligibilityEvaluator(self.read_context, self.evaluate)
        with closing(JR._conn()) as db, db:
            prepare_eligibility_schema(db)
            db.execute("UPDATE r4_job_versions SET pending_reason='never_started'")

    def evaluate(self, db, context, now):
        self.assertTrue(db.in_transaction)
        self.assertEqual(context.binding.job_id, "j")
        return self.decision

    def read_context(self, db, binding):
        self.assertTrue(db.in_transaction)
        return EligibilityContext(binding, self.version, self.rule, self.reason, self.next_attempt_at)

    def recheck(self, version):
        with closing(JR._conn()) as db:
            return self.evaluator.recheck(db, "j", version)

    def scan(self, **kwargs):
        with closing(JR._conn()) as db:
            return scan_eligibility(db, **kwargs)

    def read(self):
        with closing(JR._conn()) as db:
            row = db.execute("SELECT snapshot_version,state,hold_reason FROM r4_eligibility_snapshots").fetchone()
            return tuple(row) if row else None

    def test_recheck_routes_waiting_to_running_after_fresh_proof_only(self):
        with closing(JR._conn()) as db, db:
            db.execute("UPDATE plans SET status='waiting' WHERE id='p'")
        self.assertEqual(self.recheck(0), 1)
        self.assertEqual(self.read(), (1, "valid", None))
        self.assertEqual(self.fixture.observe(), (("running", 3, 10), ("pending", 1)))
        self.assertIsNone(self.recheck(0))
        self.assertEqual(self.recheck(1), 2)
        self.assertEqual(self.read(), (2, "valid", None))

    def test_scan_marks_invalid_date_null_and_expired_rows_stale_with_one_wake(self):
        version = 0
        for malformed in ("2099-02-30T00:00:00.000Z", None, "2000-01-01T00:00:00.000Z"):
            self.assertEqual(self.recheck(version), version + 1)
            version += 1
            with closing(JR._conn()) as db, db:
                db.execute("UPDATE r4_eligibility_snapshots SET valid_until=?", (malformed,))
            self.assertEqual(self.scan(limit=1).next_cursor, "j")
            self.assertEqual(self.scan(after_job_id="j").examined, 0)
            self.assertEqual(self.read(), (version, "stale", "snapshot_expired_or_invalid"))
            self.assertEqual(self.scan().new_wakes, 0)
        with closing(JR._conn()) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM r4_eligibility_wakes").fetchone()[0], 3)
            self.assertEqual(db.execute("SELECT count(*) FROM r4_eligibility_wakes WHERE acknowledged_at IS NULL").fetchone()[0],
                             1)

    def test_live_authority_change_invalidates_old_snapshot_before_scan(self):
        self.assertEqual(self.recheck(0), 1)
        self.version += 1
        result = self.fixture.project(aggregator=PlanAggregator(self.evaluator.read_pending))
        self.assertEqual((result.status, result.rule), ("waiting", "3"))
        self.assertEqual(self.recheck(1), 2)
        self.assertEqual(self.fixture.observe()[0][0], "running")

    def test_changed_job_binding_requires_new_context_version(self):
        self.assertEqual(self.recheck(0), 1)
        with closing(JR._conn()) as db, db:
            db.execute("UPDATE r4_job_versions SET job_version=5 WHERE job_id='j'")
        self.assertIsNone(self.recheck(1))
        self.version += 1
        self.assertEqual(self.recheck(1), 2)

    def test_due_retry_wakes_but_does_not_authorize_or_loop_after_denial(self):
        self.reason = "retry_scheduled"
        self.next_attempt_at = "2098-01-01T00:00:00.000Z"
        with closing(JR._conn()) as db, db:
            db.execute("UPDATE r4_job_versions SET pending_reason='retry_scheduled'")
        self.assertEqual(self.recheck(0), 1)
        self.assertEqual(self.read(), (1, "recheck_due", "not_due"))
        self.assertEqual(self.scan().new_wakes, 0)
        with closing(JR._conn()) as db:
            db.create_function("strftime", -1, lambda *args: "2098-01-01T00:00:00.000Z")
            self.assertEqual(scan_eligibility(db).new_wakes, 1)
            self.assertEqual(scan_eligibility(db).new_wakes, 0)
            self.decision = EvaluationDecision(False, hold_reason="approval_missing")
            self.assertEqual(self.evaluator.recheck(db, "j", 1), 2)
            self.assertEqual(scan_eligibility(db).new_wakes, 0)
        self.assertEqual(self.read(), (2, "recheck_due", "approval_missing"))
        self.assertEqual(self.fixture.observe(), (("waiting", 3, 10), ("pending", 1)))

    def test_recheck_aggregation_failure_leaves_no_fresh_snapshot(self):
        with closing(JR._conn()) as db, db:
            db.execute("UPDATE plans SET status='waiting' WHERE id='p'")
            db.execute("""CREATE TRIGGER deny_projection BEFORE INSERT ON r4_plan_aggregation_events
                BEGIN SELECT RAISE(ABORT,'fixture aggregation failure'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.recheck(0)
        self.assertIsNone(self.read())
        self.assertEqual(self.fixture.observe(), (("waiting", 3, 10), ("pending", 1)))

    def test_wake_failure_rolls_back_invalid_date_stale_mark_and_audit(self):
        self.assertEqual(self.recheck(0), 1)
        with closing(JR._conn()) as db, db:
            db.execute("UPDATE r4_eligibility_snapshots SET valid_until='bad'")
            db.execute("""CREATE TRIGGER deny_wake BEFORE INSERT ON r4_eligibility_wakes
                BEGIN SELECT RAISE(ABORT,'fixture wake failure'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.scan()
        self.assertEqual(self.read(), (1, "valid", None))
        self.assertNotIn("r4_eligibility_stale", [event["type"] for event in JR.events("j")])
