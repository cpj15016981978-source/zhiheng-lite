from contextlib import closing
from dataclasses import replace
import json
import sys
import unittest

from pai import job_runner as JR
from pai.r4_claim_modes import ClaimModeAuthority, ClaimRequest, RecoveryClaimProof, RetryProof, prepare_claim_modes_schema
from pai.r4_plan_aggregation import PendingQualification
from pai.r4_plan_contract import EligibilityAuthority, EligibilitySnapshot
from pai.r4_recovery_evidence import prepare_recovery_evidence_schema
import test_r4_plan_aggregation as fixtures


class StrictClaimModesTest(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.PlanAggregationIntegrationTest()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        with closing(JR._conn()) as db:
            prepare_claim_modes_schema(db)
            prepare_recovery_evidence_schema(db)
        self.pending = "never_started"
        self.due = None
        self.record = None
        self.snapshot_expiry = "2099-01-01T00:00:00.000Z"
        self.events = []
        self.authority = ClaimModeAuthority(
            self.read_pending, lambda *_: 3,
            lambda db,b: RetryProof(b, "prior", 1, "effects_cleared"),
            lambda db,b: RecoveryClaimProof(b, "rec1", "approval1", "failure1",
                                           "verified recovery", 1, "prior", 1, "effects_cleared"),
            lambda *args: self.events.append(args))
        self.boundary = replace(self.fixture.boundary, allow_claim=lambda *_: True,
                                allow_dispatch=lambda *_: True, claim_authority=self.authority)

    def read_pending(self, db, binding):
        self.assertTrue(db.in_transaction)
        snapshot = EligibilitySnapshot("j", "valid", 2, 3, 4, "2020-01-01T00:00:00.000Z", self.snapshot_expiry)
        return PendingQualification(binding, self.pending, snapshot, EligibilityAuthority("j", 2, 3, 4, ""),
                                    self.due, self.record)

    def update(self, *statements):
        with closing(JR._conn()) as db, db:
            for stmt in statements:
                db.execute(stmt)

    def claim(self, mode, request_id="req1", boundary=None):
        with closing(JR._conn()) as db:
            return (boundary or self.boundary).claim(db, "j", ClaimRequest(mode, request_id))

    def previously_attempted(self, mode, *, recovery=False):
        self.pending = mode
        self.due = "2020-01-01T00:00:00.000Z"
        self.record = "rec1" if recovery else None
        self.update(
            f"UPDATE r4_job_versions SET pending_reason='{mode}'",
            """INSERT INTO r4_worker_executions(job_id,generation,execution_id,plan_id,job_version,
                     lifecycle_version,aggregate_input_version,claimed_at,settled_at)
                VALUES ('j',1,'prior','p',2,1,7,'2020-01-01T00:00:00.000Z','2020-01-01T00:01:00.000Z')""",
        )
        if recovery:
            self.update(
                "UPDATE r4_job_versions SET recovery_record_id='rec1'",
                "UPDATE jobs SET approved=0",
                """INSERT INTO r4_recovery_evidence VALUES ('approval1','rec1','owner','j','p',3,2,9,
                '2020-01-01T00:00:00.000Z','2099-01-01T00:00:00.000Z',NULL,
                '2020-01-01T00:00:00.000Z','2099-01-01T00:00:00.000Z',1,1,1,3)""",
                "INSERT INTO r4_recovery_receipts VALUES ('resume1','rec1')",
                """INSERT INTO job_events(job_id,type,payload,at) VALUES ('j','resumed_by_user',
                '{"recovery_record_id":"rec1","approval_id":"approval1","request_id":"resume1","attempts":1}',
                '2020-01-01T00:00:00.000Z')""",
            )

    def test_first_requires_no_attempts_or_prior_history_and_blocks_compatibility(self):
        self.update("UPDATE r4_job_versions SET pending_reason='never_started'")
        self.assertIsNone(self.claim("first_start"))
        self.update("UPDATE jobs SET attempts=0")
        self.assertIsNone(self.claim("first_start", boundary=self.fixture.boundary))
        self.assertIsNone(self.claim("retry_start"))
        ticket = self.claim("first_start")
        self.assertEqual(ticket.generation, 1)
        self.assertEqual(self.fixture.observe(), (("running", 3, 11), ("running", 0)))

    @unittest.skipUnless(sys.platform == "linux", "Linux strict managed Worker path")
    def test_strict_first_applies_to_real_builtin_process_and_settlement(self):
        from pai.r4_builtin_actions import BuiltinNoopRuntime
        from pai.r4_worker_process import prepare_worker_process_schema

        self.update("UPDATE r4_job_versions SET pending_reason='never_started'",
                    "UPDATE jobs SET attempts=0")
        with closing(JR._conn()) as db:
            prepare_worker_process_schema(db)
        runtime = BuiltinNoopRuntime(self.boundary)
        r = runtime.start("j", claim_request=ClaimRequest("first_start", "e2e-first"))
        self.assertTrue(r["process_started"])
        with closing(JR._conn()) as db:
            self.assertTrue(runtime.finish(db, r["execution_id"], wait_seconds=5))
        self.assertEqual(self.fixture.observe(), (("succeeded", 4, 12), ("done", 0)))

    def test_retry_requires_current_snapshot_time_and_exact_resolved_attempt(self):
        self.previously_attempted("retry_scheduled")
        self.due = "2099-01-01T00:00:00.000Z"
        self.assertIsNone(self.claim("retry_start"))
        self.due = "2020-01-01T00:00:00.000Z"
        self.snapshot_expiry = "2000-01-01T00:00:00.000Z"
        self.assertIsNone(self.claim("retry_start"))
        self.snapshot_expiry = "2099-01-01T00:00:00.000Z"
        wrong = replace(self.authority, read_retry=lambda db,b: RetryProof(b, "prior", 2, "effects_cleared"))
        self.assertIsNone(self.claim("retry_start", boundary=replace(self.boundary, claim_authority=wrong)))
        self.assertEqual(self.claim("retry_start").generation, 2)
        self.assertEqual(self.fixture.observe()[1], ("running", 1))

    def test_recovery_requires_own_mode_receipt_and_nonrevoked_authority(self):
        self.previously_attempted("manually_recovered", recovery=True)
        self.assertIsNone(self.claim("first_start", "wrong1"))
        self.assertIsNone(self.claim("retry_start", "wrong2"))
        self.assertIsNone(self.claim("first_start", "wrong1"))
        with closing(JR._conn()) as db:
            entries = db.execute("SELECT payload FROM job_events WHERE type='claim_rejected_wrong_mode'").fetchall()
        self.assertEqual({json.loads(row[0])["request_id"] for row in entries}, {"wrong1", "wrong2"})
        self.assertTrue(all(json.loads(row[0])["recovery_record_id"] == "rec1" for row in entries))
        self.update("UPDATE r4_recovery_evidence SET revoked_at='2020-01-01T00:00:00.000Z'")
        self.assertIsNone(self.claim("recovery_resume"))
        self.update("UPDATE r4_recovery_evidence SET revoked_at=NULL")
        ticket = self.claim("recovery_resume")
        self.assertEqual(ticket.generation, 2)
        with closing(JR._conn()) as db:
            self.assertIsNotNone(self.boundary.record_dispatch_intent(db, ticket))
            data = db.execute("SELECT payload FROM job_events WHERE type='recovery_resume_claimed'").fetchone()
            self.assertEqual(json.loads(data[0])["approval_id"], "approval1")
        self.assertEqual(self.fixture.observe()[1], ("running", 1))
        self.assertEqual(JR.get("j")["approved"], 0)

    def test_audit_failure_never_claims_and_has_explicit_escalation(self):
        self.previously_attempted("manually_recovered")
        self.update("""CREATE TRIGGER deny_wrong BEFORE INSERT ON job_events
                      WHEN NEW.type='claim_rejected_wrong_mode' BEGIN SELECT RAISE(ABORT,'fixture'); END""")
        self.assertIsNone(self.claim("first_start", "incident"))
        self.assertEqual(self.events, [("j", "incident", True)])
        self.assertEqual(self.fixture.observe()[1], ("pending", 1))
        self.update("""CREATE TRIGGER deny_incident BEFORE INSERT ON r4_claim_audit_incidents
                      BEGIN SELECT RAISE(ABORT,'fixture'); END""")
        self.assertIsNone(self.claim("retry_start", "alert-only"))
        self.assertEqual(self.events[-1], ("j", "alert-only", False))

    def test_missing_recovery_id_still_leaves_correct_denial_event(self):
        self.previously_attempted("manually_recovered")
        self.assertIsNone(self.claim("first_start"))
        with closing(JR._conn()) as db:
            data = db.execute("SELECT payload FROM job_events WHERE type='claim_rejected_wrong_mode'").fetchone()
        self.assertIsNone(json.loads(data[0])["recovery_record_id"])
