from contextlib import closing
from dataclasses import replace
import unittest

from pai import job_runner as JR
from pai.r4_expiry_evidence import (AuthorizedStopEvent, append_expiry_stop_event,
                                     finalize_expiry_from_evidence, issue_expiry_stop_from_settlement,
                                     prepare_expiry_evidence_schema)
from pai.r4_expiry_finalization import StopTarget
from pai.r4_plan_aggregation import AggregateRequest, PlanAggregator, prepare_plan_aggregation_schema
from pai.r4_plan_expiry import PlanExpiryCoordinator, prepare_plan_expiry_schema
from pai.r4_worker_boundary import WorkerBoundary
from pai.r4_worker_settlement import AuthorizedSettlement, settle_verified_execution
import test_r4_worker_settlement as fixtures


class SettlementIssuerIntegrationTest(unittest.TestCase):
    def setup_expiry(self, *, dispatched):
        self.fixture = fixtures.WorkerSettlementTest()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        if dispatched:
            self.assertIsNotNone(self.fixture.dispatch())
        outcome = "failed_effects_cleared" if dispatched else "not_dispatched"
        self.assertTrue(self.fixture.settle(replace(self.fixture.grant, outcome=outcome)))
        with closing(JR._conn()) as db, db:
            # Fixture: j is an optional member, k is the required member.
            # The independently verified settlement of j remains unmodified.
            db.execute("UPDATE r4_job_versions SET is_required=0 WHERE job_id='j'")
            db.execute("""UPDATE r4_plan_definitions SET graph_json='{"j":[],"k":[]}'""")
            db.execute("""INSERT INTO jobs(id,title,status,plan_id,attempts,approved,expires_at,created_at,updated_at)
                          SELECT 'k',title,'pending',plan_id,0,1,expires_at,created_at,updated_at
                          FROM jobs WHERE id='j'""")
            db.execute("INSERT INTO r4_job_versions VALUES ('k',0,1,NULL,NULL)")
        boundary = WorkerBoundary(lambda *_: True, lambda *_: True)
        with closing(JR._conn()) as db:
            ticket = boundary.claim(db, "k")
            self.assertIsNotNone(ticket)
            self.assertIsNotNone(boundary.record_dispatch_intent(db, ticket))
            grant = AuthorizedSettlement("complete-k", ticket, ticket.binding, "completed",
                                         True, "fixture-k", "b" * 64, "2099-01-01T00:00:00.000Z")
            self.assertTrue(settle_verified_execution(db, grant.authorization_id, lambda *_: grant))
            with db:
                db.execute("UPDATE r4_plan_definitions SET deadline_at='2000-01-01T00:00:00.000Z'")
                db.execute("UPDATE plans SET status='running'")
            prepare_plan_aggregation_schema(db)
            prepare_plan_expiry_schema(db)
            prepare_expiry_evidence_schema(db)
            with db:
                db.execute("BEGIN IMMEDIATE")
                result = PlanAggregator(lambda *_: None).apply(db, AggregateRequest("p", 3, 14, "test", "k"))
                self.assertEqual(result.disposition, "expiry_candidate")
            candidate = db.execute("SELECT candidate_id FROM r4_plan_expiry_candidates").fetchone()[0]
            coordinator = PlanExpiryCoordinator(30, 2)
            self.assertEqual(coordinator.process(db, coordinator.claim(db, candidate)), "consumed")
        self.target = StopTarget(candidate, "p", 4, 14, "j", 6, "failed", self.fixture.ticket.execution_id, 1)

    def issue(self, *, event="from-settlement", target=None):
        with closing(JR._conn()) as db:
            return issue_expiry_stop_from_settlement(db, event, target or self.target, validity_seconds=30)

    def closeout(self):
        with closing(JR._conn()) as db:
            return finalize_expiry_from_evidence(db, self.target.candidate_id)

    def test_never_dispatched_integration_preserves_original_failed_job(self):
        self.setup_expiry(dispatched=False)
        self.assertFalse(self.closeout())
        self.assertTrue(self.issue())
        self.assertTrue(self.closeout())
        with closing(JR._conn()) as db:
            self.assertEqual(db.execute("SELECT status FROM plans").fetchone()[0], "expired")
            self.assertEqual(tuple(db.execute("SELECT status,attempts FROM jobs WHERE id='j'").fetchone()),
                             ("failed", 1))

    def test_verified_effects_cleared_integration(self):
        self.setup_expiry(dispatched=True)
        self.assertTrue(self.issue())
        with closing(JR._conn()) as db:
            self.assertEqual(db.execute("SELECT outcome FROM r4_expiry_stop_events").fetchone()[0],
                             "stopped_effects_resolved")
        self.assertTrue(self.closeout())

    def test_stale_generation_or_disappearing_settlement_holds(self):
        self.setup_expiry(dispatched=False)
        self.assertFalse(self.issue(target=replace(self.target, generation=2)))
        self.assertTrue(self.issue())
        with closing(JR._conn()) as db, db:
            db.execute("DELETE FROM r4_worker_settlements WHERE execution_id=?", (self.target.execution_id,))
        self.assertFalse(self.closeout())

    def test_reserved_issuer_and_revocation(self):
        self.setup_expiry(dispatched=True)
        with closing(JR._conn()) as db:
            now = db.execute("SELECT strftime('%Y-%m-%dT%H:%M:%fZ','now')").fetchone()[0]
            fake = AuthorizedStopEvent("fake", self.target, "r4.worker-settlement",
                                       "stopped_effects_resolved", "a" * 64, now, "2099-01-01T00:00:00.000Z")
            self.assertFalse(append_expiry_stop_event(db, "fake", lambda *_: fake))
        self.assertTrue(self.issue())
        with closing(JR._conn()) as db:
            now = db.execute("SELECT strftime('%Y-%m-%dT%H:%M:%fZ','now')").fetchone()[0]
            revoke = AuthorizedStopEvent("revoke", self.target, "fixture-reviewer",
                                         "revoked", "e" * 64, now, None)
            self.assertTrue(append_expiry_stop_event(db, "revoke", lambda *_: revoke))
        self.assertFalse(self.issue(event="try-again"))
        self.assertFalse(self.closeout())
