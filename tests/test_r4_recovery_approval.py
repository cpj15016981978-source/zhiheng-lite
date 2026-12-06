from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
import sqlite3
import unittest

from pai.r4_recovery_approval import (
    ConfirmedRecoveryApproval, RECOVERY_APPROVAL_ACTION, record_recovery_approval,
)
from pai.r4_recovery_evidence import prepare_recovery_evidence_schema, read_recovery_evidence
from pai.r4_recovery_tx import RecoveryRequest, recover_job
from pai.r4_sqlite_store import SqliteRecoveryStore, prepare_recovery_schema
from test_r4_sqlite_store import apply_existing_jobs_ddl


class RecoveryApprovalTest(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.addCleanup(self.conn.close)
        self.conn.execute("PRAGMA foreign_keys=ON")
        apply_existing_jobs_ddl(self.conn)
        prepare_recovery_schema(self.conn)
        prepare_recovery_evidence_schema(self.conn)
        self.conn.executescript("""
            INSERT INTO plans(id,goal,status,created_at,updated_at)
                VALUES ('p1','test','failed','before','before');
            INSERT INTO jobs(id,title,status,expires_at,plan_id,approved,attempts,created_at,updated_at)
                VALUES ('j1','test','failed','later','p1',0,2,'before','before');
            INSERT INTO r4_plan_versions VALUES ('p1',3,10);
            INSERT INTO r4_job_versions VALUES ('j1',4,1,NULL,NULL);
        """)
        now = datetime.now(timezone.utc)

        def stamp(seconds):
            return (now + timedelta(seconds=seconds)).isoformat(timespec="milliseconds").replace("+00:00", "Z")

        self.grant = ConfirmedRecoveryApproval(
            approval_id="a1", action=RECOVERY_APPROVAL_ACTION, approved_by="operator-1",
            job_id="j1", plan_id="p1", recovery_record_id="rec-1",
            job_version=4, lifecycle_version=3, aggregate_input_version=10,
            approved_at=stamp(-60), approval_expires_at=stamp(500),
            checked_at=stamp(-1), evidence_expires_at=stamp(100),
            dependency_ok=True, deadline_ok=True, prior_execution_safe=True, attempt_limit=4,
        )

    def record(self, grant, approval_id="a1"):
        def resolve(conn, approval):
            self.assertIs(conn, self.conn)
            self.assertTrue(conn.in_transaction)
            self.assertEqual(approval, approval_id)
            return grant
        return record_recovery_approval(self.conn, approval_id, resolve)

    def count(self, table):
        return self.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]

    def test_authorized_record_and_event_committed_then_read_by_recovery(self):
        self.assertTrue(self.record(self.grant))
        event = self.conn.execute("SELECT type,payload FROM job_events").fetchone()
        self.assertEqual(event[0], "r4_recovery_approved")
        self.assertEqual(json.loads(event[1])["approved_by"], "operator-1")
        self.assertEqual(self.conn.execute("SELECT status,attempts,approved FROM jobs").fetchone(), ("failed", 2, 0))
        req = RecoveryRequest("p1", "j1", "a1", "req-1")
        self.assertTrue(recover_job(self.conn, SqliteRecoveryStore(read_recovery_evidence), req))
        self.assertEqual(self.conn.execute("SELECT status,attempts FROM jobs").fetchone(), ("pending", 2))

    def test_no_confirmation_or_wrong_action_is_denied_without_writes(self):
        for grant in (None, replace(self.grant, action="job.approve"), replace(self.grant, approved_by=" ")):
            with self.subTest(grant=grant):
                self.assertFalse(self.record(grant))
        self.assertFalse(self.record(self.grant, approval_id="other"))
        self.assertEqual(self.count("job_events"), 0)
        self.assertEqual(self.count("r4_recovery_evidence"), 0)

    def test_stale_or_mismatched_state_is_denied(self):
        for change in (
            {"job_id": "other"}, {"plan_id": "other"}, {"job_version": 3},
            {"lifecycle_version": 2}, {"aggregate_input_version": 11},
        ):
            with self.subTest(change=change):
                self.assertFalse(self.record(replace(self.grant, **change)))
        self.assertEqual(self.count("r4_recovery_evidence"), 0)

    def test_failed_gate_expiration_or_exhausted_budget_is_denied(self):
        for change in (
            {"dependency_ok": False}, {"deadline_ok": False}, {"prior_execution_safe": False},
            {"attempt_limit": 2}, {"evidence_expires_at": self.grant.checked_at},
        ):
            with self.subTest(change=change):
                self.assertFalse(self.record(replace(self.grant, **change)))
        self.assertEqual(self.count("job_events"), 0)

    def test_audit_failure_rolls_back_evidence(self):
        self.conn.executescript("""
            CREATE TRIGGER reject_approval BEFORE INSERT ON job_events
            WHEN NEW.type='r4_recovery_approved'
            BEGIN SELECT RAISE(ABORT,'audit refused'); END;
        """)
        with self.assertRaisesRegex(sqlite3.IntegrityError, "audit refused"):
            self.record(self.grant)
        self.assertEqual(self.count("r4_recovery_evidence"), 0)
        self.assertFalse(self.conn.in_transaction)

    def test_replay_is_denied_without_second_event(self):
        self.assertTrue(self.record(self.grant))
        self.assertFalse(self.record(self.grant))
        self.assertFalse(self.record(replace(self.grant, approval_id="a2"), approval_id="a2"))
        self.assertEqual(self.count("job_events"), 1)
        self.assertEqual(self.count("r4_recovery_evidence"), 1)


if __name__ == "__main__":
    unittest.main()
