from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
import json
import sqlite3
import unittest

from pai import job_runner as JR
from pai.r4_expiry_finalization import VerifiedStop, finalize_expired_plan, request_expiry_job_stops
import test_r4_plan_expiry as fixtures


class ExpiryFinalizationTest(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.PlanExpiryTest()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.candidate = self.fixture.candidate

    def expire_intent(self):
        self.assertEqual(self.fixture.process(self.fixture.claim()), "consumed")

    def optional(self, status, *, execution=False, intent=False):
        with closing(JR._conn()) as db, db:
            db.execute("""INSERT INTO jobs(id,title,status,plan_id,attempts,expires_at,created_at,updated_at)
                          SELECT 'optional',title,?,plan_id,?,expires_at,created_at,updated_at
                          FROM jobs WHERE id='j'""", (status, int(intent)))
            db.execute("INSERT INTO r4_job_versions VALUES ('optional',0,0,NULL,NULL)")
            db.execute("""UPDATE r4_plan_definitions SET graph_json='{"j":[],"optional":[]}'""")
            if execution:
                db.execute("""INSERT INTO r4_worker_executions
                    (job_id,generation,execution_id,plan_id,job_version,lifecycle_version,
                     aggregate_input_version,claimed_at,dispatch_intent_at)
                    VALUES ('optional',1,'opt-exec','p',0,3,12,'2020-01-01T00:00:00.000Z',?)""",
                           ("2020-01-01T00:00:01.000Z" if intent else None,))

    def final(self, resolve=lambda *_: None):
        with closing(JR._conn()) as db:
            return finalize_expired_plan(db, self.candidate, resolve)

    def request(self):
        with closing(JR._conn()) as db:
            return request_expiry_job_stops(db, self.candidate)

    def proof(self, db, target, outcome="stopped_effects_resolved"):
        self.assertTrue(db.in_transaction)
        return VerifiedStop(target, outcome, "fixture-authority", "a" * 64, "2099-01-01T00:00:00.000Z")

    def opt_state(self):
        with closing(JR._conn()) as db:
            return tuple(db.execute("""SELECT status,attempts,job_version FROM jobs
                JOIN r4_job_versions ON job_id=id WHERE id='optional'""").fetchone())

    def test_completed_jobs_are_preserved_and_expiry_audited_once(self):
        self.expire_intent()
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sum(pool.map(lambda _: self.final(), range(2))), 1)
        self.assertEqual(self.fixture.fixture.observe(), (("expired", 5, 12), ("done", 1)))
        with closing(JR._conn()) as db:
            [event] = db.execute("SELECT payload FROM r4_plan_aggregation_events WHERE kind='expiry_finalized'")
        self.assertIn("j", json.loads(event[0])["completed"])

    def test_running_optional_blocks_until_request_and_current_exact_stop_proof(self):
        self.optional("running", execution=True, intent=True)
        self.expire_intent()
        self.assertFalse(self.final(self.proof))
        self.assertEqual(self.request(), 1)
        self.assertEqual(self.request(), 0)
        self.assertEqual(self.opt_state(), ("cancel_requested", 1, 1))
        self.assertFalse(self.final())
        self.assertFalse(self.final(lambda db, t: self.proof(db, replace(t, generation=0))))
        self.assertFalse(self.final(lambda db, t: self.proof(db, replace(t, aggregate_input_version=12))))
        self.assertFalse(self.final(lambda db, t: self.proof(db, t, "not_dispatched")))
        self.assertFalse(self.final(lambda db, t: self.proof(db, t, "unknown_effects")))
        self.assertFalse(self.final(lambda db, t: replace(self.proof(db, t),
                                                         valid_until="2001-01-01T00:00:00.000Z")))
        self.assertEqual(self.fixture.fixture.observe()[0], ("cancelling", 4, 13))
        self.assertTrue(self.final(self.proof))
        self.assertEqual(self.opt_state(), ("cancelled", 1, 2))
        self.assertEqual(self.fixture.fixture.observe()[0], ("expired", 5, 14))

    def test_pending_optional_requires_positive_never_dispatched_proof(self):
        self.optional("pending")
        self.expire_intent()
        self.assertFalse(self.final())
        self.assertFalse(self.final(self.proof))
        self.assertTrue(self.final(lambda db, t: self.proof(db, t, "not_dispatched")))
        self.assertEqual(self.opt_state(), ("cancelled", 0, 1))

    def test_terminal_optional_is_preserved_but_needs_verified_disposition(self):
        self.optional("failed", execution=True, intent=True)
        self.expire_intent()
        self.assertFalse(self.final())
        self.assertTrue(self.final(self.proof))
        self.assertEqual(self.opt_state(), ("failed", 1, 0))

    def test_missing_completion_or_unknown_optional_inventory_holds(self):
        self.expire_intent()
        with closing(JR._conn()) as db, db:
            db.execute("DELETE FROM r4_worker_settlements")
        self.assertFalse(self.final())
        self.optional("pending")  # Add a completely unregistered child.
        with closing(JR._conn()) as db, db:
            db.execute("DELETE FROM r4_job_versions WHERE job_id='optional'")
        self.assertFalse(self.final(self.proof))
        self.assertEqual(self.fixture.fixture.observe()[0], ("cancelling", 4, 12))

    def test_other_cancellation_lifecycle_is_not_overwritten(self):
        self.expire_intent()
        with closing(JR._conn()) as db, db:
            db.execute("UPDATE r4_plan_versions SET lifecycle_version=5")
        self.assertEqual(self.request(), 0)
        self.assertFalse(self.final())
        self.assertEqual(self.fixture.fixture.observe()[0], ("cancelling", 5, 12))

    def test_untracked_active_job_cannot_be_closed_by_an_unbound_grant(self):
        self.optional("running")
        self.expire_intent()
        self.assertEqual(self.request(), 1)
        self.assertFalse(self.final(self.proof))
        self.assertFalse(self.final(lambda db, t: self.proof(db, t, "not_dispatched")))
        self.assertEqual(self.opt_state(), ("cancel_requested", 0, 1))

    def test_request_audit_failure_rolls_back_job_and_aggregate_change(self):
        self.optional("running", execution=True, intent=True)
        self.expire_intent()
        with closing(JR._conn()) as db, db:
            db.execute("""CREATE TRIGGER deny_request BEFORE INSERT ON job_events
                WHEN NEW.type='expiry_job_cancel_requested'
                BEGIN SELECT RAISE(ABORT,'fixture'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.request()
        self.assertEqual(self.opt_state(), ("running", 1, 0))
        self.assertEqual(self.fixture.fixture.observe()[0], ("cancelling", 4, 12))

    def test_plan_audit_failure_rolls_back_jobs_plan_and_versions(self):
        self.optional("pending")
        self.expire_intent()
        with closing(JR._conn()) as db, db:
            db.execute("""CREATE TRIGGER deny_expiry BEFORE INSERT ON r4_plan_aggregation_events
                WHEN NEW.kind='expiry_finalized' BEGIN SELECT RAISE(ABORT,'fixture'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.final(lambda db, t: self.proof(db, t, "not_dispatched"))
        self.assertEqual(self.opt_state(), ("pending", 0, 0))
        self.assertEqual(self.fixture.fixture.observe()[0], ("cancelling", 4, 12))
        with closing(JR._conn()) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM job_events WHERE type='expiry_job_cancelled'").fetchone()[0], 0)
