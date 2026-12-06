from contextlib import closing
import sys
import unittest
from unittest.mock import patch

from pai import job_runner as JR, job_worker
from pai.r4_builtin_actions import BuiltinNoopRuntime
from pai.r4_worker_process import prepare_worker_process_schema
import test_r4_plan_aggregation as fixtures


@unittest.skipUnless(sys.platform == "linux", "Linux managed action allowlist")
class BuiltinNoopTest(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.PlanAggregationIntegrationTest()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        with closing(JR._conn()) as db:
            prepare_worker_process_schema(db)
        self.runtime = BuiltinNoopRuntime(self.fixture.boundary)

    def finish(self, execution_id, runtime=None):
        with closing(JR._conn()) as db:
            return (runtime or self.runtime).finish(db, execution_id, wait_seconds=5)

    def test_shipped_noop_starts_and_commits_job_and_plan(self):
        with patch.object(job_worker, "_execute") as legacy:
            result = self.runtime.start("j")
        legacy.assert_not_called()
        self.assertTrue(result["process_started"])
        self.assertEqual(self.fixture.observe(), (("running", 3, 11), ("running", 1)))
        self.assertTrue(self.finish(result["execution_id"]))
        self.assertFalse(self.finish(result["execution_id"]))
        self.assertEqual(self.fixture.observe(), (("succeeded", 4, 12), ("done", 1)))
        with closing(JR._conn()) as db:
            self.assertEqual(tuple(db.execute(
                "SELECT issuer_ref,outcome FROM r4_worker_settlements").fetchone()), ("r4.builtin-noop", "completed"))

    def test_does_not_claim_or_read_unsupported_action_or_payload(self):
        for action, payload in (("read_text", '{"path":"unused"}'), ("agent_step", "{}"),
                                ("noop", '{"unexpected":true}'), ("unknown", "{}")):
            with self.subTest(action=action, payload=payload):
                with closing(JR._conn()) as db, db:
                    db.execute("UPDATE jobs SET action_type=?,action_payload=? WHERE id='j'", (action, payload))
                self.assertEqual(self.runtime.start("j")["claimed"], 0)
                self.assertEqual(self.fixture.observe(), (("pending", 3, 10), ("pending", 1)))

    def test_success_exit_without_exact_application_frame_does_not_settle(self):
        with patch("pai.r4_builtin_actions._PROGRAM", "import sys; sys.stdin.buffer.readline()"):
            result = self.runtime.start("j")
            self.assertTrue(result["process_started"])
            self.assertFalse(self.finish(result["execution_id"]))
        self.assertEqual(self.fixture.observe(), (("running", 3, 11), ("running", 1)))

    def test_new_runtime_and_stale_lifecycle_fail_closed(self):
        result = self.runtime.start("j")
        self.assertTrue(result["process_started"])
        self.assertFalse(self.finish(result["execution_id"], BuiltinNoopRuntime(self.fixture.boundary)))
        with closing(JR._conn()) as db, db:
            db.execute("UPDATE plans SET status='cancelling' WHERE id='p'")
            db.execute("UPDATE r4_plan_versions SET lifecycle_version=4 WHERE plan_id='p'")
        self.assertFalse(self.finish(result["execution_id"]))
        self.assertEqual(self.fixture.observe(), (("cancelling", 4, 11), ("running", 1)))
