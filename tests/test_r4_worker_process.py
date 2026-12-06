from contextlib import closing
from hashlib import sha256
from pathlib import Path
import select
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from pai import job_runner as JR, job_worker as Worker
from pai.r4_expiry_evidence import finalize_expiry_from_evidence, prepare_expiry_evidence_schema
from pai.r4_expiry_finalization import StopTarget, request_expiry_job_stops
from pai.r4_expiry_process import VerifiedProcessDisposition, stop_owned_expiry_process
from pai.r4_plan_aggregation import AggregateRequest, PlanAggregator, prepare_plan_aggregation_schema
from pai.r4_plan_expiry import PlanExpiryCoordinator, prepare_plan_expiry_schema
from pai.r4_worker_boundary import WorkerBoundary
from pai.r4_worker_process import WorkerProcessLauncher, prepare_worker_process_schema
from pai.r4_worker_settlement import AuthorizedSettlement, prepare_worker_settlement_schema, settle_verified_execution
import test_r4_worker_boundary as fixtures


_PROGRAM = """
import pathlib, sys
effect = pathlib.Path(sys.argv[1])
if sys.stdin.buffer.readline() != b'START\\n':
    sys.exit(3)
effect.write_text('managed test effect')
print('ready', flush=True)
if sys.stdin.buffer.readline() != b'STOP\\n':
    sys.exit(4)
effect.unlink()
"""


@unittest.skipUnless(sys.platform == "linux", "Linux Worker process integration")
class WorkerProcessIntegrationTest(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.R4WorkerBoundaryTest()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.effect = Path(self.enterContext(TemporaryDirectory())) / "effect"
        self.spawned = []
        self.launcher = WorkerProcessLauncher(self.spawn)
        with closing(JR._conn()) as db:
            prepare_worker_settlement_schema(db)
            prepare_worker_process_schema(db)

    def spawn(self, ticket, job):
        self.assertEqual(ticket.binding.job_id, job["id"])
        with closing(JR._conn()) as db:
            self.assertIsNotNone(db.execute("""
                SELECT reserved_at FROM r4_worker_process_launches WHERE execution_id=?
            """, (ticket.execution_id,)).fetchone())
        process = subprocess.Popen([sys.executable, "-I", "-c", _PROGRAM, str(self.effect)],
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0)
        self.spawned.append((ticket, process))
        self.addCleanup(process.stdout.close)
        self.addCleanup(process.stdin.close)

        def clean_child():
            if process.poll() is None:
                process.kill()
            process.wait(timeout=5)

        self.addCleanup(clean_child)
        return process

    def worker(self, launcher=None, boundary=None):
        with patch.object(Worker, "_execute", side_effect=AssertionError("unexpected inline dispatch")) as inline:
            result = Worker.run_once(dry_run=False, job_id="j",
                                     r4_boundary=boundary or self.fixture.boundary,
                                     r4_launcher=launcher or self.launcher)
        inline.assert_not_called()
        return result

    def test_end_to_end_worker_started_child_cooperatively_stops_and_expires(self):
        result = self.worker()
        self.assertTrue(result["process_started"])
        self.assertTrue(result["requires_reconciliation"])
        [(ticket, process)] = self.spawned
        self.assertTrue(select.select([process.stdout], [], [], 5)[0])
        self.assertEqual(process.stdout.readline(), b"ready\n")
        self.assertTrue(self.effect.exists())
        self.assertIsNone(process.poll())
        with closing(JR._conn()) as db:
            self.assertFalse(self.launcher.launch(db, ticket, {"id": "j"}, lambda *_: True))
            with db:
                # j was launched through the real R4 Worker path. For the
                # expiry fixture it is now optional, so late completion of k
                # can initiate Plan expiry while j is still running.
                db.execute("UPDATE r4_job_versions SET is_required=0 WHERE job_id='j'")
                db.execute("""UPDATE r4_plan_definitions SET graph_json='{"j":[],"k":[]}'""")
                db.execute("""INSERT INTO jobs(id,title,status,plan_id,approved,expires_at,created_at,updated_at)
                    SELECT 'k',title,'pending',plan_id,1,expires_at,created_at,updated_at FROM jobs WHERE id='j'""")
                db.execute("INSERT INTO r4_job_versions VALUES ('k',0,1,NULL,NULL)")
            boundary = WorkerBoundary(lambda *_: True, lambda *_: True)
            other = boundary.claim(db, "k")
            self.assertIsNotNone(boundary.record_dispatch_intent(db, other))
            grant = AuthorizedSettlement("complete-k", other, other.binding, "completed",
                                         True, "fixture", "b" * 64, "2099-01-01T00:00:00.000Z")
            self.assertTrue(settle_verified_execution(db, "complete-k", lambda *_: grant))
            with db:
                db.execute("UPDATE r4_plan_definitions SET deadline_at='2000-01-01T00:00:00.000Z'")
                db.execute("UPDATE plans SET status='running'")
            prepare_plan_aggregation_schema(db)
            prepare_plan_expiry_schema(db)
            prepare_expiry_evidence_schema(db)
            with db:
                db.execute("BEGIN IMMEDIATE")
                result = PlanAggregator(lambda *_: None).apply(db, AggregateRequest("p", 3, 13, "test", "k"))
                self.assertEqual(result.disposition, "expiry_candidate")
            candidate = db.execute("SELECT candidate_id FROM r4_plan_expiry_candidates").fetchone()[0]
            coordinator = PlanExpiryCoordinator(30, 2)
            self.assertEqual(coordinator.process(db, coordinator.claim(db, candidate)), "consumed")
            self.assertEqual(request_expiry_job_stops(db, candidate), 1)
            t = StopTarget(candidate, "p", 4, 14, "j", 6, "cancel_requested", ticket.execution_id, 1)
            child = self.launcher.owned(t)
            self.assertIsNotNone(child)
            self.assertFalse(finalize_expiry_from_evidence(db, candidate))

            def verify(observation):
                if self.effect.exists():  # Independently inspect this fixture's only effect.
                    return None
                return VerifiedProcessDisposition(observation, "fixture", sha256(b"effect absent").hexdigest())

            self.assertTrue(stop_owned_expiry_process(db, t, child, "managed-stop", verify,
                                                     wait_seconds=5, validity_seconds=30))
            self.assertTrue(finalize_expiry_from_evidence(db, candidate))
            self.assertEqual(db.execute("SELECT status FROM plans").fetchone()[0], "expired")
            self.assertEqual(db.execute("SELECT status FROM jobs WHERE id='j'").fetchone()[0], "cancelled")

    def test_cancellation_during_spawn_does_not_release_start_gate(self):
        def race(ticket, job):
            proc = self.spawn(ticket, job)
            with closing(JR._conn()) as db, db:
                db.execute("UPDATE plans SET status='cancelling' WHERE id='p'")
                db.execute("UPDATE r4_plan_versions SET lifecycle_version=lifecycle_version+1 WHERE plan_id='p'")
            return proc

        result = self.worker(launcher=WorkerProcessLauncher(race))
        self.assertFalse(result.get("process_started", False))
        self.assertTrue(result["requires_reconciliation"])
        [(_, proc)] = self.spawned
        self.assertEqual(proc.wait(timeout=5), 3)
        self.assertFalse(self.effect.exists())

    def test_no_spawn_on_dry_run_or_without_r4_authorizers(self):
        self.assertEqual(Worker.run_once(job_id="j", r4_boundary=self.fixture.boundary,
                                         r4_launcher=self.launcher)["claimed"], 0)
        self.assertEqual(Worker.run_once(dry_run=False, job_id="j",
                                         r4_launcher=self.launcher)["claimed"], 0)
        self.assertEqual(self.spawned, [])
