from dataclasses import replace
import sqlite3
import unittest

from pai.r4_plan_definition import (
    JobDependencies, PlanDefinition, prepare_plan_definition_schema,
    read_plan_gate_evidence, register_new_plan_definition,
)
from pai.r4_prior_execution_reviews import ApprovalBinding
from pai.r4_sqlite_store import prepare_recovery_schema
from test_r4_sqlite_store import apply_existing_jobs_ddl


class PlanDefinitionTest(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.execute("PRAGMA foreign_keys=ON")
        apply_existing_jobs_ddl(self.db)
        prepare_recovery_schema(self.db)
        prepare_plan_definition_schema(self.db)
        self.definition = PlanDefinition(
            "plan", "2099-01-01T00:00:00.000Z", "policy:r3",
            (JobDependencies("a", ()), JobDependencies("b", ()),
             JobDependencies("selected", ("b", "a"))),
        )
        self.binding = ApprovalBinding("plan", "selected", 4, 3, 10)

    def start_plan(self):
        with self.db:
            self.db.execute("INSERT INTO plans(id,goal,status,created_at,updated_at) "
                            "VALUES ('plan','fixture','failed','t','t')")
            for job, state in (("a", "done"), ("b", "done"), ("selected", "failed")):
                self.db.execute("INSERT INTO jobs(id,title,status,expires_at,plan_id,created_at,updated_at) "
                                "VALUES (?,?,?,'legacy','plan','t','t')", (job, job, state))
            self.db.execute("INSERT INTO r4_plan_versions VALUES ('plan',3,10)")
            self.db.execute("INSERT INTO r4_job_versions VALUES ('selected',4,1,NULL,NULL)")

    def proof(self, binding=None):
        self.db.execute("BEGIN")
        try:
            return read_plan_gate_evidence(self.db, binding or self.binding)
        finally:
            self.db.rollback()

    def test_registration_is_explicit_and_does_not_create_plan_or_job(self):
        self.assertTrue(register_new_plan_definition(self.db, self.definition))
        self.assertFalse(register_new_plan_definition(
            self.db, replace(self.definition, attempt_policy_revision="policy:other"),
        ))
        self.assertEqual(self.db.execute("SELECT count(*) FROM plans").fetchone(), (0,))
        self.assertEqual(self.db.execute("SELECT count(*) FROM jobs").fetchone(), (0,))
        self.assertIsNone(self.proof())
        self.start_plan()
        evidence = self.proof()
        self.assertEqual(evidence.binding, self.binding)
        self.assertEqual(evidence.deadline_at, self.definition.deadline_at)
        self.assertEqual(evidence.attempt_policy_revision, self.definition.attempt_policy_revision)
        self.assertRegex(evidence.definition_digest, "^[a-f0-9]{64}$")

    def test_legacy_plan_cannot_be_enrolled_even_if_its_rows_have_r4_versions(self):
        self.start_plan()
        self.assertFalse(register_new_plan_definition(self.db, self.definition))
        self.assertIsNone(self.proof())

    def test_rejects_bad_deadlines_missing_policy_and_invalid_graphs(self):
        for candidate in (
            replace(self.definition, deadline_at="2000-01-01T00:00:00.000Z"),
            replace(self.definition, deadline_at="2099-02-30T00:00:00.000Z"),
            replace(self.definition, deadline_at="2099-01-01T00:00:00Z"),
            replace(self.definition, attempt_policy_revision=""),
            replace(self.definition, graph=()),
            replace(self.definition, graph=(JobDependencies("a", ("foreign",)),)),
            replace(self.definition, graph=(JobDependencies("a", ()), JobDependencies("a", ()))),
            replace(self.definition, graph=(JobDependencies("a", ("a",)),)),
            replace(self.definition, graph=(
                JobDependencies("a", ("b",)), JobDependencies("b", ("a",)),
                JobDependencies("selected", ()),
            )),
            replace(self.definition, graph=(JobDependencies("a", ()), JobDependencies("b", ("a", "a")))),
        ):
            with self.subTest(candidate=candidate):
                self.assertFalse(register_new_plan_definition(self.db, candidate))
        self.assertEqual(self.db.execute("SELECT count(*) FROM r4_plan_definitions").fetchone(), (0,))

    def test_second_dependency_and_graph_membership_are_not_inferred_from_legacy_pointer(self):
        self.assertTrue(register_new_plan_definition(self.db, self.definition))
        self.start_plan()
        with self.db:
            self.db.execute("UPDATE jobs SET depends_on='a' WHERE id='selected'")
            self.db.execute("UPDATE jobs SET status='waiting' WHERE id='b'")
        self.assertIsNone(self.proof())
        with self.db:
            self.db.execute("UPDATE jobs SET status='done' WHERE id='b'")
        self.assertIsNotNone(self.proof())
        with self.db:
            self.db.execute("UPDATE jobs SET plan_id='foreign' WHERE id='b'")
        self.assertIsNone(self.proof())

    def test_version_expiry_and_malformed_persisted_graph_fail_closed(self):
        self.assertTrue(register_new_plan_definition(self.db, self.definition))
        self.start_plan()
        for key in ("job_version", "lifecycle_version", "aggregate_input_version"):
            self.assertIsNone(self.proof(replace(self.binding, **{key: 99})))
        with self.db:
            self.db.execute("UPDATE r4_plan_definitions SET deadline_at=strftime('%Y-%m-%dT%H:%M:%fZ','now')")
        self.assertIsNone(self.proof())
        with self.db:
            self.db.execute("UPDATE r4_plan_definitions SET deadline_at=?,graph_json=?",
                            (self.definition.deadline_at, '{"a":[],"a":[],"b":[],"selected":["a","b"]}'))
        self.assertIsNone(self.proof())

    def test_gate_read_requires_transaction(self):
        with self.assertRaises(ValueError):
            read_plan_gate_evidence(self.db, self.binding)
