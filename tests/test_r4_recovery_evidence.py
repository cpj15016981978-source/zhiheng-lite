"""R4 evidence checks on existing jobs schema; no product data or loose stubs."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import sqlite3
import unittest

from pai.r4_recovery_evidence import prepare_recovery_evidence_schema, read_recovery_evidence
from pai.r4_recovery_tx import RecoveryRequest, recover_job
from pai.r4_sqlite_store import SqliteRecoveryStore, prepare_recovery_schema
from test_r4_sqlite_store import apply_existing_jobs_ddl


class RecoveryEvidenceTest(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.addCleanup(self.conn.close)
        self.conn.execute("PRAGMA foreign_keys=ON")
        apply_existing_jobs_ddl(self.conn)
        prepare_recovery_schema(self.conn)
        prepare_recovery_evidence_schema(self.conn)
        self.conn.executescript("""
            INSERT INTO plans(id,goal,status,created_at,updated_at)
                VALUES ('p1','one','failed','before','before'),
                       ('p2','two','failed','before','before');
            INSERT INTO jobs(id,title,status,expires_at,plan_id,approved,approved_by,attempts,created_at,updated_at)
                VALUES ('j1','one','failed','later','p1',1,'legacy',2,'before','before'),
                       ('j2','two','failed','later','p1',0,'',1,'before','before');
            INSERT INTO r4_plan_versions VALUES ('p1',3,10),('p2',3,10);
            INSERT INTO r4_job_versions VALUES ('j1',4,1,NULL,NULL),('j2',4,1,NULL,NULL);
        """)
        self.request = RecoveryRequest("p1", "j1", "a1", "r1")
        self.store = SqliteRecoveryStore(read_recovery_evidence)
        self.now = datetime.now(timezone.utc)

    def stamp(self, seconds):
        return (self.now + timedelta(seconds=seconds)).isoformat(timespec="milliseconds").replace("+00:00", "Z")

    def proof(self, **overrides):
        row = dict(
            approval_id="a1", recovery_record_id="recovery-1", approved_by="operator",
            job_id="j1", plan_id="p1", job_version=4, lifecycle_version=3, aggregate_input_version=10,
            approved_at=self.stamp(-60), approval_expires_at=self.stamp(600), revoked_at=None,
            checked_at=self.stamp(-1), evidence_expires_at=self.stamp(120),
            dependency_ok=1, deadline_ok=1, prior_execution_safe=1, attempt_limit=3,
        )
        row.update(overrides)
        with self.conn:
            self.conn.execute("DELETE FROM r4_recovery_evidence")
            self.conn.execute(
                f"INSERT INTO r4_recovery_evidence ({','.join(row)}) VALUES ({','.join('?' for _ in row)})",
                tuple(row.values()),
            )

    def assert_denied(self, req=None):
        self.assertFalse(recover_job(self.conn, self.store, req or self.request))
        self.assertEqual(self.conn.execute("SELECT status,attempts FROM jobs ORDER BY id").fetchall(),
                         [("failed", 2), ("failed", 1)])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM r4_recovery_receipts").fetchone()[0], 0)

    def test_legacy_approved_bit_is_not_a_recovery_approval(self):
        self.assert_denied()
        self.conn.executescript("INSERT INTO job_events(job_id,type,payload,at) VALUES('j1','approved','{}','before');")
        self.assert_denied()

    def test_valid_evidence_runs_end_to_end_and_consumes_record(self):
        self.proof()
        self.assertTrue(recover_job(self.conn, self.store, self.request))
        self.assertEqual(self.conn.execute("SELECT status,attempts FROM jobs ORDER BY id").fetchall(),
                         [("pending", 2), ("failed", 1)])
        self.assertEqual(self.conn.execute("SELECT status FROM plans WHERE id='p1'").fetchone(), ("pending",))
        self.assertEqual(self.conn.execute("SELECT * FROM r4_recovery_receipts").fetchall(), [("r1", "recovery-1")])
        self.assertFalse(recover_job(self.conn, self.store, self.request))

    def test_mismatched_bindings_and_versions_fail_closed(self):
        self.proof()
        for override in ({"job_id": "j2"}, {"plan_id": "p2"}, {"approval_id": "a2"}):
            with self.subTest(override=override):
                self.assert_denied(replace(self.request, **override))
        for override in ({"job_version": 3}, {"lifecycle_version": 2}, {"aggregate_input_version": 9}):
            with self.subTest(override=override):
                self.proof(**override)
                self.assert_denied()

    def test_revoked_expired_malformed_or_future_evidence_cannot_recover(self):
        for override in (
            {"revoked_at": self.stamp(-1)}, {"approval_expires_at": self.stamp(-2)},
            {"evidence_expires_at": self.stamp(-2)}, {"checked_at": self.stamp(5)},
            {"checked_at": self.stamp(-120)}, {"approved_at": "2026-02-30T00:00:00.000Z"},
            {"approved_by": " "}, {"recovery_record_id": ""},
        ):
            with self.subTest(override=override):
                self.proof(**override)
                self.assert_denied()

    def test_missing_safety_gates_or_exhausted_budget_cannot_recover(self):
        for field in ("dependency_ok", "deadline_ok", "prior_execution_safe", "attempt_limit"):
            with self.subTest(field=field):
                self.proof(**{field: 2 if field == "attempt_limit" else 0})
                self.assert_denied()

    def test_consumed_receipt_cannot_be_replayed_even_with_matching_versions(self):
        self.proof()
        with self.conn:
            self.conn.execute("INSERT INTO r4_recovery_receipts VALUES ('earlier','recovery-1')")
        self.assertFalse(recover_job(self.conn, self.store, self.request))
        self.assertEqual(self.conn.execute("SELECT status FROM jobs WHERE id='j1'").fetchone(), ("failed",))

    def test_requires_transaction(self):
        with self.assertRaisesRegex(ValueError, "inside the recovery transaction"):
            read_recovery_evidence(self.conn, self.request)


if __name__ == "__main__":
    unittest.main()
