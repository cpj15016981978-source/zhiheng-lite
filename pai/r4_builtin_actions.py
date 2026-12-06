"""First-party R4 managed action allowlist: payload-free noop on Linux only.

Not registered with startup, the API, the Scheduler, or legacy Worker routes.
No command, executable, working directory, or environment comes from the Job.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
import hashlib
import json
from subprocess import DEVNULL, PIPE, Popen, TimeoutExpired
import sys
from threading import Lock

from pai.r4_plan_expiry import _clock, _utc
from pai.r4_prior_execution_reviews import ApprovalBinding
from pai.r4_worker_boundary import ExecutionTicket, WorkerBoundary
from pai.r4_worker_process import WorkerProcessLauncher
from pai.r4_worker_settlement import AuthorizedSettlement, settle_verified_execution

_DONE = b"R4-NOOP-DONE-v1\n"
_PROGRAM = (
    "import sys\n"
    "if sys.stdin.buffer.readline(16) != b'START\\n':\n"
    "    raise SystemExit(3)\n"
    "sys.stdout.buffer.write(b'R4-NOOP-DONE-v1\\n')\n"
    "sys.stdout.buffer.flush()\n"
)


@dataclass
class _OwnedNoop:
    ticket: ExecutionTicket
    process: Popen
    confirmed: bool = False


def _is_noop(job) -> bool:
    return (isinstance(job, dict) and job.get("action_type") == "noop"
            and job.get("action_payload") == {})


class BuiltinNoopRuntime:
    """Start and settle the exact bundled no-op child, with no outcome fallback."""

    def __init__(self, boundary: WorkerBoundary):
        if not isinstance(boundary, WorkerBoundary):
            raise ValueError("R4 authorizers are required")
        self._boundary = boundary
        self._children: dict[str, _OwnedNoop] = {}
        self._lock = Lock()
        self._launcher = WorkerProcessLauncher(self._spawn)

    def _spawn(self, ticket: ExecutionTicket, job: dict) -> Popen:
        if not _is_noop(job):
            raise ValueError("R4 built-in launcher only accepts payload-free noop")
        child = Popen([sys.executable, "-I", "-S", "-c", _PROGRAM],
                      stdin=PIPE, stdout=PIPE, stderr=DEVNULL, env={}, close_fds=True, bufsize=0)
        with self._lock:
            self._children[ticket.execution_id] = _OwnedNoop(ticket, child)
        return child

    def start(self, job_id: str, *, claim_request=None) -> dict:
        """Use the explicit Worker route; unsupported work never falls back inline."""
        from pai import job_runner, job_worker

        if not _is_noop(job_runner.get(job_id)):
            return {"ok": False, "claimed": 0, "mode": "r4", "error": "R4 built-in action not supported"}
        return job_worker.run_once(dry_run=False, job_id=job_id, r4_boundary=self._boundary,
                                   r4_launcher=self._launcher, r4_claim_request=claim_request)

    def finish(self, conn, execution_id: str, *, wait_seconds: float) -> bool:
        """Verify the in-process child's exact frame, then commit normal R4 settlement.

        No EOF, code zero, arbitrary process ID or legacy log is enough. If the
        execution or lifecycle changed, ordinary settlement refuses it. Timeout,
        controller restart or malformed output requires separate reconciliation.
        """
        if conn.in_transaction:
            raise ValueError("R4 built-in finish requires an idle database connection")
        if (not isinstance(execution_id, str) or type(wait_seconds) not in (int, float)
                or not 0 < wait_seconds <= 30):
            return False
        with self._lock:
            owned = self._children.get(execution_id)
            if owned is None:
                return False
            if not owned.confirmed:
                try:
                    code = owned.process.wait(timeout=wait_seconds)
                except TimeoutExpired:
                    return False
                with owned.process.stdout as out:
                    frame = out.read(len(_DONE) + 1)
                owned.process.stdin.close()
                if code != 0 or frame != _DONE:
                    del self._children[execution_id]
                    return False
                owned.confirmed = True
        # The dedicated process reservation and exact current Job are checked
        # within the settlement transaction. Retain the frame on a DB error.
        ticket = owned.ticket
        binding = ticket.binding
        key = "builtin-noop:" + execution_id
        digested = ["r4-builtin-noop-v1", _PROGRAM, _DONE.decode("ascii"), binding.plan_id,
                    binding.job_id, binding.job_version, binding.lifecycle_version,
                    binding.aggregate_input_version, execution_id, ticket.generation]
        digest = hashlib.sha256(json.dumps(digested, separators=(",", ":")).encode()).hexdigest()

        def authorize(db, authorization_id):
            current = db.execute("""
                SELECT pv.aggregate_input_version
                FROM jobs j JOIN r4_plan_versions pv ON pv.plan_id=j.plan_id
                JOIN r4_worker_process_launches l ON l.execution_id=?
                WHERE j.id=? AND j.plan_id=? AND j.action_type='noop' AND j.action_payload='{}'
                  AND j.approved=1 AND j.status='running'
            """, (execution_id, binding.job_id, binding.plan_id)).fetchone()
            if authorization_id != key or current is None:
                return None
            live = ApprovalBinding(binding.plan_id, binding.job_id, binding.job_version,
                                   binding.lifecycle_version, current[0])
            now = _clock(db)[1]
            try:
                valid = _utc(now + timedelta(seconds=10))
            except OverflowError:
                return None
            return AuthorizedSettlement(key, ticket, live, "completed", True, "r4.builtin-noop", digest, valid)

        if not settle_verified_execution(conn, key, authorize, aggregator=self._boundary.aggregator):
            return False
        with self._lock:
            self._children.pop(execution_id, None)
        self._launcher.forget_settled(ticket)
        return True
