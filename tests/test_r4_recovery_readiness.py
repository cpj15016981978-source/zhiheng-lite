"""Readiness guard checks against the existing jobs.db schema."""
from dataclasses import replace
import sqlite3
import unittest

from pai.r4_recovery_readiness import RecoveryReadiness, VersionedRecoveryProof
from pai.r4_sqlite_store import prepare_recovery_schema
from pai.r4_web_approval import ApprovalBinding
from test_r4_sqlite_store import apply_existing_jobs_ddl


NOW = "2026-12-06T05:11:00.000Z"
DEADLINE = "2026-12-06T05:12:00.000Z"


class RecoveryReadinessTest(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.addCleanup(self.conn.close)
        self.conn.execute("PRAGMA foreign_keys=ON")
        apply_existing_jobs_ddl(self.conn)
        prepare_recovery_schema(self.conn)
        self.conn.executescript("""
            INSERT INTO plans(id,goal,status,created_at,updated_at)
                VALUES ('p1','test','failed','before','before'),
                       ('other','test','failed','before','before');
            INSERT INTO jobs(id,title,status,expires_at,plan_id,approved,attempts,created_at,updated_at)
                VALUES ('j1','test','failed','later','p1',1,2,'before','before'),
                       ('dep','dep','done','later','p1',0,1,'before','before'),
                       ('foreign','other','done','later','other',0,0,'before','before');
            INSERT INTO r4_plan_versions VALUES ('p1',3,10);
            INSERT INTO r4_job_versions VALUES ('j1',4,1,NULL,NULL);
        """)
        self.binding = ApprovalBinding("p1", "j1", 4, 3, 10)
        self.proof = VersionedRecoveryProof(
            self.binding, DEADLINE, "2026-12-06T05:15:00.000Z", "2026-12-06T05:14:00.000Z",
            True, True, 3,
        )

    def assess(self, proof, *, binding=None, now=NOW):
        def read(conn, actual_binding, actual_now):
            self.assertIs(conn, self.conn)
            self.assertTrue(conn.in_transaction)
            self.assertEqual(actual_binding, binding or self.binding)
            self.assertEqual(actual_now, now)
            return proof

        with self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            return RecoveryReadiness(read)(self.conn, binding or self.binding, now)

    def test_verified_proof_plus_real_rows_allows_assessment_and_caps_evidence(self):
        self.conn.executescript("UPDATE jobs SET depends_on='dep' WHERE id='j1';")
        result = self.assess(self.proof)
        self.assertTrue(result.dependency_ok and result.deadline_ok and result.prior_execution_safe)
        self.assertEqual(result.evidence_expires_at, DEADLINE)
        self.assertEqual(result.attempt_limit, 3)

    def test_empty_legacy_dependency_and_approval_do_not_replace_verified_proof(self):
        self.assertIsNone(self.assess(None))
        self.assertIsNone(self.assess(replace(self.proof, dependency_graph_verified=False)))
        self.assertIsNone(self.assess(replace(self.proof, prior_execution_safe=False)))

    def test_blocked_missing_wrong_plan_and_self_dependencies_are_denied(self):
        for dependency in ("missing", "foreign", "j1", "dep"):
            with self.subTest(dependency=dependency):
                with self.conn:
                    self.conn.execute("UPDATE jobs SET depends_on=? WHERE id='j1'", (dependency,))
                    self.conn.execute("UPDATE jobs SET status='waiting' WHERE id='dep'")
                self.assertIsNone(self.assess(self.proof))

    def test_budget_invalid_deadline_and_stale_proof_are_denied(self):
        for proof in (
            replace(self.proof, attempt_limit=2),
            replace(self.proof, plan_deadline_at=NOW),
            replace(self.proof, plan_deadline_at="2026-02-30T05:12:00.000Z"),
            replace(self.proof, binding=replace(self.binding, aggregate_input_version=9)),
            replace(self.proof, approval_expires_at=NOW),
            replace(self.proof, evidence_expires_at=NOW),
        ):
            with self.subTest(proof=proof):
                self.assertIsNone(self.assess(proof))
        self.assertIsNone(self.assess(self.proof, binding=replace(self.binding, job_version=3)))

    def test_requires_transaction(self):
        with self.assertRaisesRegex(ValueError, "in the approval transaction"):
            RecoveryReadiness(lambda *a: self.proof)(self.conn, self.binding, NOW)


if __name__ == "__main__":
    unittest.main()
