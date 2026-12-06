from dataclasses import replace
import sqlite3
import unittest

from pai.r4_attempt_policy import (
    AuthorizedPolicyChange, apply_authorized_policy_change, prepare_attempt_policy_schema,
    read_attempt_policy_evidence,
)
from pai.r4_plan_definition import (
    JobDependencies, PlanDefinition, prepare_plan_definition_schema,
    register_new_plan_definition, registered_plan_definition_digest,
)
from pai.r4_prior_execution_reviews import ApprovalBinding
from pai.r4_sqlite_store import prepare_recovery_schema
from test_r4_sqlite_store import apply_existing_jobs_ddl


class AttemptPolicyTest(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.execute("PRAGMA foreign_keys=ON")
        apply_existing_jobs_ddl(self.db)
        prepare_recovery_schema(self.db)
        prepare_plan_definition_schema(self.db)
        prepare_attempt_policy_schema(self.db)
        self.end = "2099-01-01T00:00:00.000Z"
        self.assertTrue(register_new_plan_definition(
            self.db, PlanDefinition("p", self.end, "v1", (JobDependencies("j", ()),)),
        ))
        self.db.execute("BEGIN")
        digest = registered_plan_definition_digest(self.db, "p", "v1")
        self.db.rollback()
        self.grant = AuthorizedPolicyChange("approve-1", "approve", "p", "v1", digest, "owner:1", self.end, 4)
        self.binding = ApprovalBinding("p", "j", 4, 3, 10)
        with self.db:
            self.db.execute("INSERT INTO plans(id,goal,status,created_at,updated_at) VALUES ('p','fixture','failed','t','t')")
            self.db.execute("INSERT INTO jobs(id,title,status,attempts,expires_at,plan_id,created_at,updated_at) "
                            "VALUES ('j','fixture','failed',3,'legacy','p','t','t')")
            self.db.execute("INSERT INTO r4_plan_versions VALUES ('p',3,10)")
            self.db.execute("INSERT INTO r4_job_versions VALUES ('j',4,1,NULL,NULL)")

    def apply(self, grant):
        def resolve(conn, key):
            self.assertIs(conn, self.db)
            self.assertTrue(conn.in_transaction)
            return grant
        return apply_authorized_policy_change(self.db, grant.authorization_id, resolve)

    def read(self, binding=None):
        self.db.execute("BEGIN")
        try:
            return read_attempt_policy_evidence(self.db, binding or self.binding)
        finally:
            self.db.rollback()

    def test_no_policy_and_no_authorization_fail_closed(self):
        self.assertFalse(apply_authorized_policy_change(self.db, "approve-1", lambda conn, key: None))
        self.assertIsNone(self.read())  # Do not assume legacy 3 or grant an extra attempt.
        with self.assertRaises(ValueError):
            read_attempt_policy_evidence(self.db, self.binding)

    def test_approved_limit_and_actual_attempts_are_used_without_mutation(self):
        self.assertTrue(self.apply(self.grant))
        proof = self.read()
        self.assertEqual((proof.limit, proof.attempts, proof.policy_approval_id), (4, 3, "approve-1"))
        with self.db:
            self.db.execute("UPDATE jobs SET attempts=4")
        self.assertIsNone(self.read())
        self.assertEqual(self.db.execute("SELECT attempts,status FROM jobs").fetchone(), (4, "failed"))

    def test_rejects_wrong_scope_expiration_and_bad_integer(self):
        for change in (
            {"plan_id": "other"}, {"revision": "older"}, {"definition_digest": "0" * 64},
            {"valid_until": "2000-01-01T00:00:00.000Z"}, {"approver_ref": ""},
            {"limit": True}, {"limit": -1}, {"limit": 1 << 63},
        ):
            with self.subTest(change=change):
                self.assertFalse(self.apply(replace(self.grant, **change)))
        self.assertEqual(self.db.execute("SELECT count(*) FROM r4_attempt_policy_events").fetchone(), (0,))
        self.assertTrue(self.apply(self.grant))

    def test_replay_replacement_and_revoked_policy_all_fail_closed(self):
        self.assertTrue(self.apply(self.grant))
        self.assertFalse(self.apply(self.grant))
        self.assertFalse(self.apply(replace(self.grant, authorization_id="approve-2", limit=99)))
        revoke = replace(self.grant, authorization_id="revoke-1", action="revoke", limit=None)
        self.assertFalse(self.apply(replace(revoke, definition_digest="0" * 64)))
        self.assertTrue(self.apply(revoke))
        self.assertIsNone(self.read())
        self.assertFalse(self.apply(replace(self.grant, authorization_id="approve-3")))
        self.assertEqual(self.db.execute("SELECT action,attempt_limit FROM r4_attempt_policy_events ORDER BY rowid").fetchall(),
                         [("approve", 4), ("revoke", None)])

    def test_missing_or_changed_definition_and_policy_are_rechecked(self):
        self.assertTrue(self.apply(self.grant))
        self.assertIsNone(self.read(replace(self.binding, job_version=3)))
        with self.db:
            self.db.execute("UPDATE r4_attempt_policies SET attempt_limit=9")
        self.assertIsNone(self.read())  # Stored limit must still match the approved audit.
        with self.db:
            self.db.execute("UPDATE r4_attempt_policies SET attempt_limit=4")
            self.db.execute("UPDATE r4_plan_definitions SET deadline_at='2098-01-01T00:00:00.000Z'")
        self.assertIsNone(self.read())  # A different definition can't borrow the old grant.

    def test_audit_failure_rolls_back_approval(self):
        self.db.execute("""CREATE TRIGGER refuse_audit BEFORE INSERT ON r4_attempt_policy_events
                           BEGIN SELECT RAISE(ABORT,'test-audit-denied'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.apply(self.grant)
        self.assertFalse(self.db.in_transaction)
        self.assertEqual(self.db.execute("SELECT count(*) FROM r4_attempt_policies").fetchone(), (0,))
        self.assertIsNone(self.read())
