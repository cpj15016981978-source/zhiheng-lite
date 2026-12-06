"""Exercise the concrete adapter against actual legacy DDL, only in memory."""
import ast
import json
from pathlib import Path
import sqlite3
import unittest

from pai.r4_recovery_tx import RecoveryRequest, recover_job
from pai.r4_sqlite_store import SqliteRecoveryStore, VerifiedRecovery, prepare_recovery_schema


def apply_existing_jobs_ddl(conn):
    # Extract the actual static CREATE script without importing job_runner,
    # so tests can never connect to its configured database path.
    path = Path(__file__).resolve().parents[1] / "pai" / "job_runner.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    scripts = [
        node.value for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
        and "CREATE TABLE IF NOT EXISTS jobs (" in node.value
        and "CREATE TABLE IF NOT EXISTS job_events (" in node.value
    ]
    if len(scripts) != 1:
        raise AssertionError("expected the current jobs/plans/events schema")
    conn.executescript(scripts[0])


class SqliteRecoveryStoreTest(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.addCleanup(self.conn.close)
        self.conn.execute("PRAGMA foreign_keys=ON")
        apply_existing_jobs_ddl(self.conn)
        self.conn.executescript("""
            INSERT INTO plans(id, goal, status, created_at, updated_at)
                VALUES ('p1','test','failed','before','before');
            INSERT INTO jobs(id,title,status,expires_at,plan_id,approved,approved_by,attempts,created_at,updated_at)
                VALUES ('j1','selected','failed','later','p1',1,'legacy',2,'before','before'),
                       ('j2','sibling','failed','later','p1',1,'legacy',1,'before','before');
            INSERT INTO job_events(job_id,type,payload,at) VALUES ('j1','failed','{}','before');
        """)
        self.req = RecoveryRequest("p1", "j1", "a1", "r1")
        self.seen = []

        def evidence(conn, request):
            self.assertIs(conn, self.conn)
            self.assertTrue(conn.in_transaction)
            self.seen.append(request)
            return VerifiedRecovery("record-1", True, True, True) if request == self.req else None

        self.store = SqliteRecoveryStore(evidence)
        prepare_recovery_schema(self.conn)

    def register_fixture_metadata(self):
        self.conn.executescript("""
            INSERT INTO r4_plan_versions VALUES ('p1',3,10);
            INSERT INTO r4_job_versions VALUES ('j1',4,1,NULL,NULL), ('j2',2,1,NULL,NULL);
        """)

    def rows(self, table):
        return self.conn.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall()

    def test_explicit_schema_is_idempotent_and_does_not_enroll_existing_rows(self):
        before = self.rows("jobs")
        prepare_recovery_schema(self.conn)
        self.assertEqual(before, self.rows("jobs"))
        self.assertEqual(self.rows("r4_job_versions"), [])
        self.assertFalse(recover_job(self.conn, self.store, self.req))
        self.assertEqual(self.seen, [])

    def test_recovers_in_actual_tables_preserving_attempts_and_old_event(self):
        self.register_fixture_metadata()
        sibling = self.rows("jobs")[1]
        self.assertTrue(recover_job(self.conn, self.store, self.req))
        self.assertEqual(self.conn.execute(
            "SELECT status,approved,approved_by,attempts FROM jobs WHERE id='j1'"
        ).fetchone(), ("pending", 0, "", 2))
        self.assertEqual(self.rows("jobs")[1], sibling)
        self.assertEqual(self.conn.execute("SELECT status FROM plans").fetchone(), ("pending",))
        self.assertEqual(self.rows("r4_plan_versions"), [("p1", 4, 11)])
        self.assertEqual(self.rows("r4_job_versions")[0], ("j1", 5, 1, "manually_recovered", "record-1"))
        self.assertEqual(self.rows("r4_recovery_receipts"), [("r1", "record-1")])
        history = self.rows("job_events")
        self.assertEqual([r[2] for r in history], ["failed", "resumed_by_user"])
        self.assertEqual(json.loads(history[1][3])["recovery_record_id"], "record-1")
        self.assertFalse(recover_job(self.conn, self.store, self.req))

    def test_missing_or_unverified_proof_fails_closed(self):
        self.register_fixture_metadata()
        before = self.rows("jobs")
        self.assertFalse(recover_job(self.conn, self.store, RecoveryRequest("p1", "j1", "a2", "r2")))
        for invalid in (
            VerifiedRecovery("", True, True, True),
            VerifiedRecovery("record-1", False, True, True),
            VerifiedRecovery("record-1", True, False, True),
            VerifiedRecovery("record-1", True, True, False),
        ):
            with self.subTest(proof=invalid):
                self.assertFalse(recover_job(self.conn, SqliteRecoveryStore(lambda c, r: invalid), self.req))
        self.assertEqual(before, self.rows("jobs"))
        self.assertEqual(len(self.rows("job_events")), 1)

    def test_event_insert_failure_rolls_back_actual_tables_metadata_and_receipt(self):
        self.register_fixture_metadata()
        names = ("jobs", "plans", "job_events", "r4_job_versions", "r4_plan_versions", "r4_recovery_receipts")
        before = [self.rows(t) for t in names]
        self.conn.executescript("""
            CREATE TRIGGER reject_resume BEFORE INSERT ON job_events
            WHEN NEW.type='resumed_by_user' BEGIN SELECT RAISE(ABORT,'event unavailable'); END;
        """)
        with self.assertRaisesRegex(sqlite3.IntegrityError, "event unavailable"):
            recover_job(self.conn, self.store, self.req)
        self.assertEqual(before, [self.rows(t) for t in names])
        self.assertFalse(self.conn.in_transaction)

    def test_existing_recovery_receipt_rejects_reuse_and_rolls_back(self):
        self.register_fixture_metadata()
        self.conn.executescript("INSERT INTO r4_recovery_receipts VALUES ('prior','record-1');")
        before = self.rows("jobs")
        with self.assertRaises(sqlite3.IntegrityError):
            recover_job(self.conn, self.store, self.req)
        self.assertEqual(self.rows("jobs"), before)
        self.assertEqual(self.rows("r4_plan_versions"), [("p1", 3, 10)])
        self.assertEqual(len(self.rows("job_events")), 1)


if __name__ == "__main__":
    unittest.main()
