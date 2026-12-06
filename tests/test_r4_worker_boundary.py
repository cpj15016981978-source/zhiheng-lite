from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
import os
import sqlite3
import unittest
from threading import Barrier
from unittest.mock import patch

from pai import job_runner as JR, job_worker as Worker
from pai.r4_plan_definition import JobDependencies, PlanDefinition, prepare_plan_definition_schema, register_new_plan_definition
from pai.r4_sqlite_store import prepare_recovery_schema
from pai.r4_worker_boundary import WorkerBoundary, prepare_worker_boundary_schema


class R4WorkerBoundaryTest(unittest.TestCase):
    def setUp(self):
        td = TemporaryDirectory()
        self.addCleanup(td.cleanup)
        path_patcher = patch.object(JR, "DB_PATH", Path(td.name) / "jobs.db")
        path_patcher.start()
        self.addCleanup(path_patcher.stop)
        env_patcher = patch.dict(os.environ, {"PAI_JOB_RUNNER": "on", "PAI_JOB_WORKER": "on"})
        env_patcher.start()
        self.addCleanup(env_patcher.stop)
        with closing(JR._conn()) as db:
            prepare_recovery_schema(db)
            prepare_plan_definition_schema(db)
            prepare_worker_boundary_schema(db)
            self.assertTrue(register_new_plan_definition(
                db, PlanDefinition("p", "2099-01-01T00:00:00.000Z", "r4-policy", (JobDependencies("j", ()),)),
            ))
            with db:
                db.execute("INSERT INTO plans(id,goal,status,created_at,updated_at) VALUES ('p','fixture','pending','t','t')")
                db.execute("INSERT INTO jobs(id,title,status,expires_at,plan_id,approved,attempts,created_at,updated_at) "
                           "VALUES ('j','fixture','pending','later','p',1,1,'t','t')")
                db.execute("INSERT INTO r4_plan_versions VALUES ('p',3,10)")
                db.execute("INSERT INTO r4_job_versions VALUES ('j',4,1,NULL,NULL)")
        self.boundary = WorkerBoundary(self.allow_claim, self.allow_dispatch)

    def allow_claim(self, db, binding):
        self.assertTrue(db.in_transaction)
        self.assertEqual((binding.plan_id, binding.job_id, binding.job_version, binding.aggregate_input_version),
                         ("p", "j", 4, 10))
        return True

    def allow_dispatch(self, db, ticket):
        self.assertTrue(db.in_transaction)
        self.assertEqual((ticket.binding.job_version, ticket.binding.aggregate_input_version, ticket.generation),
                         (5, 11, 1))
        return True

    def state(self):
        with closing(JR._conn()) as db:
            job = tuple(db.execute("SELECT status,attempts FROM jobs WHERE id='j'").fetchone())
            versions = tuple(db.execute("SELECT job_version,aggregate_input_version FROM r4_job_versions,r4_plan_versions").fetchone())
            rows = [tuple(r) for r in db.execute("SELECT generation,dispatch_intent_at FROM r4_worker_executions")]
        return job, versions, rows

    def execute(self):
        return Worker.run_once(dry_run=False, job_id="j", r4_boundary=self.boundary)

    def deny_audit_event(self, event):
        with closing(JR._conn()) as db, db:
            db.execute(f"""CREATE TRIGGER fixture_deny BEFORE INSERT ON job_events
                WHEN NEW.type='{event}' BEGIN SELECT RAISE(ABORT,'test audit failure'); END""")

    def test_generation_and_intent_are_durable_before_real_worker_dispatch_boundary(self):
        def simulated_action(job):
            state, versions, rows = self.state()  # A separate connection observes committed intent.
            self.assertEqual(state, ("running", 1))
            self.assertEqual(versions, (5, 11))
            self.assertEqual(rows[0][0], 1)
            self.assertIsNotNone(rows[0][1])
            self.assertEqual(job["id"], "j")
            return {"ok": True}

        with patch.object(Worker, "_execute", side_effect=simulated_action) as dispatch:
            result = self.execute()
            dispatch.assert_called_once()
        self.assertTrue(result["requires_reconciliation"])
        self.assertTrue(result["dispatch_intent"])
        self.assertEqual(self.state()[0], ("running", 1))
        self.assertEqual([e["type"] for e in JR.events("j")],
                         ["r4_execution_claimed", "r4_execution_dispatch_intent"])

    def test_claim_audit_failure_leaves_no_claim_generation_or_dispatch(self):
        self.deny_audit_event("r4_execution_claimed")
        with patch.object(Worker, "_execute") as dispatch:
            with self.assertRaises(sqlite3.IntegrityError):
                self.execute()
            dispatch.assert_not_called()
        self.assertEqual(self.state(), (("pending", 1), (4, 10), []))

    def test_intent_audit_failure_never_calls_action_and_does_not_retry(self):
        self.deny_audit_event("r4_execution_dispatch_intent")
        with patch.object(Worker, "_execute") as dispatch:
            with self.assertRaises(sqlite3.IntegrityError):
                self.execute()
            self.assertEqual(self.execute()["claimed"], 0)
            dispatch.assert_not_called()
        self.assertEqual(self.state(), (("running", 1), (5, 11), [(1, None)]))

    def test_error_after_intent_never_retries_or_attests_a_safe_outcome(self):
        with patch.object(Worker, "_execute", side_effect=RuntimeError("fixture interruption")) as dispatch:
            result = self.execute()
            self.assertEqual(self.execute()["claimed"], 0)
            self.assertEqual(Worker.run_once(dry_run=False, job_id="j")["claimed"], 0)
            dispatch.assert_called_once()
        self.assertTrue(result["requires_reconciliation"])
        self.assertTrue(result["dispatch_intent"])
        self.assertEqual(self.state()[0], ("running", 1))
        self.assertNotIn("retry", [e["type"] for e in JR.events("j")])

    def test_legacy_paths_skip_registered_job_but_keep_ordinary_execution(self):
        ordinary = JR.create("scenario")
        JR.approve(ordinary["id"])
        with self.assertRaises(ValueError):
            JR.start("j")
        self.assertEqual(Worker.run_once(dry_run=False, job_id="j")["claimed"], 0)
        with closing(JR._conn()) as db, db:
            db.execute("UPDATE jobs SET status='waiting' WHERE id='j'")
        with self.assertRaises(ValueError):
            JR.resume("j")
        with patch.object(Worker, "_execute", return_value={"ok": True}) as dispatch:
            result = Worker.run_once(dry_run=False)
            self.assertEqual(result["job_id"], ordinary["id"])
            dispatch.assert_called_once()
        self.assertEqual(JR.get(ordinary["id"])["status"], "done")

    def test_wrong_mode_and_unparseable_deadline_do_not_dispatch(self):
        with closing(JR._conn()) as db, db:
            db.execute("UPDATE r4_job_versions SET pending_reason='manually_recovered' WHERE job_id='j'")
        with patch.object(Worker, "_execute") as dispatch:
            self.assertEqual(self.execute()["claimed"], 0)
            self.assertEqual([e["type"] for e in JR.events("j")], ["claim_rejected_wrong_mode"])
            with closing(JR._conn()) as db, db:
                db.execute("UPDATE r4_job_versions SET pending_reason=NULL WHERE job_id='j'")
                db.execute("UPDATE r4_plan_definitions SET deadline_at='2099-02-30T00:00:00.000Z'")
            self.assertEqual(self.execute()["claimed"], 0)
            dispatch.assert_not_called()
        self.assertEqual(self.state(), (("pending", 1), (4, 10), []))


    def test_two_worker_connections_can_claim_and_commit_dispatch_intent_only_once(self):
        race = Barrier(2)

        def compete(operation):
            with closing(JR._conn()) as db:
                race.wait(timeout=5)
                return operation(db)

        with ThreadPoolExecutor(max_workers=2) as pool:
            candidates = [pool.submit(compete, lambda db: self.boundary.claim(db, "j")) for _ in range(2)]
            tickets = [attempt.result(timeout=10) for attempt in candidates]
            winners = [ticket for ticket in tickets if ticket is not None]
            self.assertEqual(len(winners), 1)
            intents = [pool.submit(compete, lambda db: self.boundary.record_dispatch_intent(db, winners[0]))
                       for _ in range(2)]
            self.assertEqual(sum(intent.result(timeout=10) is not None for intent in intents), 1)
        self.assertEqual([e["type"] for e in JR.events("j")],
                         ["r4_execution_claimed", "r4_execution_dispatch_intent"])

    def test_dispatch_rechecks_versions_and_scope_after_claim(self):
        def stale_permission():
            initial = original_get("j")
            with closing(JR._conn()) as db, db:
                db.execute("UPDATE r4_plan_versions SET aggregate_input_version=99 WHERE plan_id='p'")
            return initial

        original_get = JR.get
        with patch.object(JR, "get", side_effect=lambda *_: stale_permission()), patch.object(Worker, "_execute") as dispatch:
            outcome = self.execute()
            dispatch.assert_not_called()
        self.assertTrue(outcome["requires_reconciliation"])
        self.assertFalse(outcome["dispatch_intent"])
        self.assertEqual(self.state(), (("running", 1), (5, 99), [(1, None)]))
