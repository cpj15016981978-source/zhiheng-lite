from contextlib import closing
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
import select
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from pai import job_runner as JR
from pai.r4_expiry_process import (OwnedCooperativeProcess, VerifiedProcessDisposition,
                                    stop_owned_expiry_process)
from pai.r4_prior_execution_reviews import ApprovalBinding
from pai.r4_worker_boundary import ExecutionTicket
import test_r4_expiry_evidence as fixtures


_CHILD = """
import pathlib, sys
effect, stopped = [pathlib.Path(p) for p in sys.argv[1:3]]
mode = sys.argv[3]
effect.write_text('fixture outstanding effect')
print('ready', flush=True)
if mode == 'pre-exit':
    sys.exit(0)
if sys.stdin.buffer.readline() != b'STOP\\n':
    sys.exit(2)
if mode == 'delay':
    sys.stdin.buffer.readline()
if mode == 'cleanup':
    effect.unlink()
stopped.write_text('stop seen')
"""


@unittest.skipUnless(sys.platform == "linux", "Linux owned-child protocol")
class CooperativeStopIntegrationTest(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.ExpiryEvidenceTest()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.effect, self.stopped = directory / "effect", directory / "stopped"
        self.target = self.fixture.target
        self.ticket = ExecutionTicket(ApprovalBinding("p", "optional", 0, 3, 12), "opt-exec", 1)

    def spawn(self, mode):
        process = subprocess.Popen(
            [sys.executable, "-I", "-c", _CHILD, str(self.effect), str(self.stopped), mode],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0,
        )
        self.addCleanup(process.stdout.close)
        self.addCleanup(process.stdin.close)

        def clean_owned_test_child():
            if process.poll() is None:
                process.kill()
            process.wait(timeout=5)

        self.addCleanup(clean_owned_test_child)
        self.assertTrue(select.select([process.stdout], [], [], 5)[0], "fixture child did not get ready")
        self.assertEqual(process.stdout.readline(), b"ready\n")
        self.assertTrue(self.effect.exists())
        if mode == "pre-exit":
            process.wait(timeout=5)
        return process, OwnedCooperativeProcess(self.ticket, process)

    def request(self, child, *, target=None, verify=None, wait=5):
        with closing(JR._conn()) as db:
            return stop_owned_expiry_process(
                db, target or self.target, child, "cooperative-proof", verify or self.verify,
                wait_seconds=wait, validity_seconds=30,
            )

    def verify(self, observation):
        # The fixture child has no descendants and no external resources.
        # Check the filesystem separately from the exit code/protocol.
        if not self.stopped.is_file() or self.effect.exists():
            return None
        digest = sha256(self.stopped.read_bytes() + b" effects confirmed absent").hexdigest()
        return VerifiedProcessDisposition(observation, "fixture-effect-reviewer", digest)

    def closeout(self):
        with closing(JR._conn()) as db:
            from pai.r4_expiry_evidence import finalize_expiry_from_evidence
            return finalize_expiry_from_evidence(db, self.target.candidate_id)

    def test_running_child_stops_reconciles_and_plan_expires(self):
        process, child = self.spawn("cleanup")
        self.assertIsNone(process.poll())
        self.assertTrue(self.request(child))
        self.assertEqual(process.poll(), 0)
        self.assertTrue(self.stopped.exists())
        self.assertFalse(self.effect.exists())
        self.assertTrue(self.closeout())
        self.assertEqual(self.fixture.fixture.opt_state(), ("cancelled", 1, 2))

    def test_successful_process_exit_with_unresolved_effect_stays_cancelling(self):
        process, child = self.spawn("leave-effect")
        self.assertFalse(self.request(child))
        self.assertEqual(process.poll(), 0)
        self.assertTrue(self.effect.exists())
        self.assertFalse(self.closeout())
        self.assertEqual(self.fixture.fixture.opt_state(), ("cancel_requested", 1, 1))

    def test_wrong_generation_is_not_signalled(self):
        process, child = self.spawn("cleanup")
        self.assertFalse(self.request(child, target=replace(self.target, generation=2)))
        self.assertIsNone(process.poll())
        self.assertFalse(self.stopped.exists())
        self.assertFalse(self.closeout())

    def test_timeout_does_not_force_terminate_or_issue_evidence(self):
        process, child = self.spawn("delay")
        self.assertFalse(self.request(child, wait=0.05))
        self.assertIsNone(process.poll())
        self.assertFalse(self.closeout())

    def test_preexisting_exit_is_not_reinterpreted_as_cooperation(self):
        process, child = self.spawn("pre-exit")
        self.assertEqual(process.poll(), 0)
        self.assertFalse(self.request(child))
        self.assertFalse(self.closeout())

    def test_version_change_during_effect_verification_rejects_receipt(self):
        process, child = self.spawn("cleanup")

        def verify_after_change(observation):
            # A second connection can advance while effects are reconciled.
            with closing(JR._conn()) as db, db:
                db.execute("UPDATE r4_plan_versions SET aggregate_input_version=14 WHERE plan_id='p'")
            return self.verify(observation)

        self.assertFalse(self.request(child, verify=verify_after_change))
        self.assertEqual(process.poll(), 0)
        self.assertFalse(self.closeout())
