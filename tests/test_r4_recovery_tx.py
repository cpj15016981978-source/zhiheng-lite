"""Exercise the R4 recovery unit of work with real SQLite and a test adapter."""
from dataclasses import replace
import sqlite3
import unittest

from pai.r4_plan_contract import RecoveryJob, RecoveryPlan
from pai.r4_recovery_tx import RecoveryConflict, RecoveryRead, RecoveryRequest, recover_job


class SqliteFixtureStore:
    conflict = None
    fail_event = False
    wrong_job = False

    def read_for_recovery(self, conn, req):
        assert conn.in_transaction
        row = conn.execute(
            """SELECT p.state AS plan_state, p.version AS plan_version, p.aggregate_version,
                      j.state AS job_state, j.version AS job_version, j.attempts, j.required,
                      j.eligible, a.id AS approval
               FROM jobs AS j JOIN plans AS p ON p.id=j.plan_id
               LEFT JOIN approvals AS a ON a.id=? AND a.job_id=j.id AND a.revoked=0
               WHERE p.id=? AND j.id=?""", (req.approval_id, req.plan_id, req.job_id),
        ).fetchone()
        if row is None:
            return None
        job = RecoveryJob(req.job_id, req.plan_id, row["job_state"], row["attempts"])
        if self.wrong_job:
            job = replace(job, job_id="sibling")
        return RecoveryRead(
            plan=RecoveryPlan(req.plan_id, row["plan_state"]), job=job,
            job_version=row["job_version"], plan_version=row["plan_version"],
            aggregate_input_version=row["aggregate_version"], is_required=row["required"] == 1,
            authorized=row["approval"] is not None, recovery_record_valid=row["approval"] is not None,
            ready_after_recovery=row["eligible"] == 1,
        )

    def update_selected_job(self, conn, before, new, *, approval_id):
        assert conn.in_transaction
        if self.conflict == "job":
            return False
        return conn.execute(
            """UPDATE jobs SET state=?, attempts=?, reason=?, approval_id=?, version=version+1
               WHERE id=? AND plan_id=? AND state=? AND version=?""",
            (new.status, new.attempts, new.pending_reason, approval_id, new.job_id, new.plan_id,
             before.job.status, before.job_version),
        ).rowcount == 1

    def update_plan_and_aggregate_input(self, conn, before, new):
        assert conn.in_transaction
        if self.conflict == "plan":
            return False
        return conn.execute(
            """UPDATE plans SET state=?, version=version+1, aggregate_version=aggregate_version+1
               WHERE id=? AND state=? AND version=? AND aggregate_version=?""",
            (new.status, new.plan_id, before.plan.status, before.plan_version, before.aggregate_input_version),
        ).rowcount == 1

    def append_recovery_event(self, conn, event):
        assert conn.in_transaction
        req = event.request
        conn.execute(
            "INSERT INTO events VALUES (?, ?, ?, ?, ?, ?)",
            (req.request_id, req.plan_id, req.job_id, req.approval_id, event.previous_attempts, "resumed_by_user"),
        )
        if self.fail_event:
            raise sqlite3.OperationalError("injected failure after event insert")


class RecoveryTransactionTest(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.addCleanup(self.conn.close)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript("""
            CREATE TABLE plans(id TEXT PRIMARY KEY, state TEXT, version INT, aggregate_version INT);
            CREATE TABLE jobs(id TEXT PRIMARY KEY, plan_id TEXT, state TEXT, attempts INT,
                              version INT, required INT, eligible INT, reason TEXT, approval_id TEXT);
            CREATE TABLE approvals(id TEXT PRIMARY KEY, job_id TEXT, revoked INT);
            CREATE TABLE events(request_id TEXT PRIMARY KEY, plan_id TEXT, job_id TEXT,
                                approval_id TEXT, previous_attempts INT, kind TEXT);
            INSERT INTO plans VALUES ('p1','failed',3,9);
            INSERT INTO jobs VALUES ('j1','p1','failed',2,4,1,1,NULL,NULL);
            INSERT INTO jobs VALUES ('sibling','p1','failed',1,6,1,1,NULL,NULL);
            INSERT INTO approvals VALUES ('a1','j1',0);
            INSERT INTO events VALUES ('old','p1','j1','previous',1,'failed');
        """)
        self.store = SqliteFixtureStore()
        self.req = RecoveryRequest("p1", "j1", "a1", "r1")

    def rows(self, name):
        return [tuple(row) for row in self.conn.execute(f"SELECT * FROM {name} ORDER BY 1")]

    def persisted(self):
        return tuple(self.rows(table) for table in ("jobs", "plans", "approvals", "events"))

    def test_success_commits_one_job_and_aggregate_input_without_erasing_history(self):
        self.assertTrue(recover_job(self.conn, self.store, self.req))
        self.assertEqual(self.rows("plans"), [("p1", "pending", 4, 10)])
        self.assertEqual(self.rows("jobs"), [
            ("j1", "p1", "pending", 2, 5, 1, 1, "manually_recovered", "a1"),
            ("sibling", "p1", "failed", 1, 6, 1, 1, None, None),
        ])
        self.assertEqual(self.rows("events"), [
            ("old", "p1", "j1", "previous", 1, "failed"),
            ("r1", "p1", "j1", "a1", 2, "resumed_by_user"),
        ])
        self.assertFalse(self.conn.in_transaction)
        state = self.persisted()
        self.assertFalse(recover_job(self.conn, self.store, self.req))
        self.assertEqual(self.persisted(), state)

    def test_storage_failure_after_audit_insert_rolls_back_every_write(self):
        state = self.persisted()
        self.store.fail_event = True
        with self.assertRaisesRegex(sqlite3.OperationalError, "injected failure"):
            recover_job(self.conn, self.store, self.req)
        self.assertEqual(self.persisted(), state)
        self.assertFalse(self.conn.in_transaction)

    def test_conditional_miss_rolls_back(self):
        state = self.persisted()
        for target in ("job", "plan"):
            with self.subTest(target=target):
                self.store.conflict = target
                with self.assertRaises(RecoveryConflict):
                    recover_job(self.conn, self.store, self.req)
                self.assertEqual(self.persisted(), state)
                self.assertFalse(self.conn.in_transaction)

    def test_revoked_approval_missing_eligibility_and_optional_job_are_denied(self):
        for field, mutation in (
            ("revoked", "UPDATE approvals SET revoked=1 WHERE id='a1'"),
            ("ineligible", "UPDATE jobs SET eligible=0 WHERE id='j1'"),
            ("optional", "UPDATE jobs SET required=0 WHERE id='j1'"),
        ):
            with self.subTest(field=field):
                self.conn.executescript(
                    f"UPDATE approvals SET revoked=0 WHERE id='a1';"
                    f"UPDATE jobs SET required=1, eligible=1 WHERE id='j1';{mutation};"
                )
                state = self.persisted()
                self.assertFalse(recover_job(self.conn, self.store, self.req))
                self.assertEqual(self.persisted(), state)

    def test_mismatched_request_and_loaded_job_are_denied(self):
        state = self.persisted()
        self.assertFalse(recover_job(self.conn, self.store, replace(self.req, job_id="sibling")))
        self.store.wrong_job = True
        self.assertFalse(recover_job(self.conn, self.store, self.req))
        self.assertEqual(self.persisted(), state)

    def test_does_not_commit_or_rollback_caller_owned_transaction(self):
        self.conn.execute("BEGIN")
        self.conn.execute("UPDATE jobs SET attempts=3 WHERE id='j1'")
        with self.assertRaisesRegex(ValueError, "no active transaction"):
            recover_job(self.conn, self.store, self.req)
        self.assertTrue(self.conn.in_transaction)
        self.conn.rollback()
        self.assertEqual(self.rows("jobs")[0][3], 2)


if __name__ == "__main__":
    unittest.main()
