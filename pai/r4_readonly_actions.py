"""Opt-in Linux reads for a trusted, private export tree and approved snapshots.

The application must authorize the caller/recipient and every grant out of
band. No web, scheduler, default Worker or legacy fallbacks are registered.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
import hashlib
import hmac
import json
import os
import re
import stat
from subprocess import DEVNULL, PIPE, Popen, TimeoutExpired
import sys
from threading import Lock

from pai.r4_plan_expiry import _clock, _utc
from pai.r4_prior_execution_reviews import ApprovalBinding
from pai.r4_worker_boundary import ExecutionTicket, WorkerBoundary
from pai.r4_worker_process import WorkerProcessLauncher
from pai.r4_worker_settlement import AuthorizedSettlement, settle_verified_execution

_PART = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_DIGEST = re.compile(r"[0-9a-f]{64}")
_BLOCKED = frozenset(("secrets", "credentials", "passwords", "id_rsa", "id_ed25519"))
_MAX = 2048
_FRAME = b"R4-READ-v1\n"
_PROGRAM = r"""
import hashlib, json, os, re, sys
if sys.stdin.buffer.readline(16) != b'START\n':
    raise SystemExit(3)
fd, action, digest = int(sys.argv[1]), sys.argv[2], sys.argv[3]
blocked = frozenset(("secrets", "credentials", "passwords", "id_rsa", "id_ed25519"))
if action == "read_text":
    with os.fdopen(fd, "rb") as source:
        payload = source.read(2049)
    payload.decode("utf-8")
elif action == "list_dir":
    names = []
    with os.scandir(fd) as entries:
        for entry in entries:
            name = entry.name
            if (len(names) == 32 or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", name)
                    or name.split(".")[0].lower() in blocked or entry.is_symlink()):
                raise SystemExit(4)
            names.append(name)
    payload = json.dumps(sorted(names), separators=(",", ":")).encode("ascii")
else:
    raise SystemExit(4)
if len(payload) > 2048 or hashlib.sha256(payload).hexdigest() != digest:
    raise SystemExit(4)
sys.stdout.buffer.write(b'R4-READ-v1\n' + payload)
sys.stdout.buffer.flush()
"""


@dataclass(frozen=True)
class ReadGrant:
    job_id: str
    action: str
    relative_path: str
    sha256: str


@dataclass
class _OwnedRead:
    ticket: ExecutionTicket
    grant: ReadGrant
    process: Popen
    payload: bytes | None = None


def _parts(path):
    if not isinstance(path, str) or len(path) > 240:
        return None
    parts = path.split("/")
    if len(parts) > 8 or any(_PART.fullmatch(p) is None or p.split(".")[0].lower() in _BLOCKED for p in parts):
        return None
    return parts


def _open_granted(root_fd: int, grant: ReadGrant) -> int:
    """Open by descriptor, never follow symlinks or open devices for I/O.

    The trusted root is a private export tree, not an OS/home/workspace root.
    It must not contain same-device bind mounts. Content must also match the
    independently approved digest, even if a name is replaced.
    """
    parts = _parts(grant.relative_path)
    if not parts:
        raise ValueError("not an approved relative path")
    device = os.fstat(root_fd).st_dev
    with_fds = [os.dup(root_fd)]
    try:
        for index, part in enumerate(parts):
            flags = os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC
            if index < len(parts) - 1 or grant.action == "list_dir":
                flags |= os.O_DIRECTORY
            fd = os.open(part, flags, dir_fd=with_fds[-1])
            with_fds.append(fd)
            if os.fstat(fd).st_dev != device:
                raise ValueError("read grant crosses a device boundary")
        st = os.fstat(with_fds[-1])
        wanted = stat.S_ISREG(st.st_mode) if grant.action == "read_text" else stat.S_ISDIR(st.st_mode)
        if not wanted or (grant.action == "read_text" and (st.st_nlink != 1 or st.st_size > _MAX)):
            raise ValueError("read grant is not a supported export")
        return os.open(f"/proc/self/fd/{with_fds[-1]}", os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
    finally:
        for fd in reversed(with_fds):
            os.close(fd)


class ReadonlyActionRuntime:
    """Managed read and durable completion; plaintext stays in the trusted caller."""

    def __init__(self, boundary: WorkerBoundary, root_fd: int, grants: tuple[ReadGrant, ...]):
        if sys.platform != "linux" or not isinstance(boundary, WorkerBoundary):
            raise ValueError("Linux and R4 authorizers are required")
        if not stat.S_ISDIR(os.fstat(root_fd).st_mode):
            raise ValueError("explicit export directory descriptor required")
        self._grants = {}
        for g in grants:
            if (not isinstance(g, ReadGrant) or not isinstance(g.job_id, str) or not g.job_id
                    or g.job_id in self._grants or g.action not in ("read_text", "list_dir")
                    or not _parts(g.relative_path) or not isinstance(g.sha256, str)
                    or _DIGEST.fullmatch(g.sha256) is None):
                raise ValueError("invalid or duplicate read grant")
            self._grants[g.job_id] = g
        self._root = os.dup(root_fd)
        self._boundary = boundary
        self._lock = Lock()
        self._owned: dict[str, _OwnedRead] = {}
        self._launcher = WorkerProcessLauncher(self._spawn)

    def close(self) -> None:
        """Retire this controller's root; existing owned executions are not killed."""
        with self._lock:
            if self._root is not None:
                os.close(self._root)
                self._root = None

    def _grant_for(self, job):
        g = self._grants.get(job["id"]) if isinstance(job, dict) and "id" in job else None
        return g if (g is not None and job.get("action_type") == g.action
                     and job.get("action_payload") == {"path": g.relative_path}) else None

    def _spawn(self, ticket: ExecutionTicket, job: dict) -> Popen:
        grant = self._grant_for(job)
        if grant is None or grant.job_id != ticket.binding.job_id:
            raise ValueError("no exact read grant")
        with self._lock:
            if self._root is None:
                raise ValueError("export controller is closed")
            fd = _open_granted(self._root, grant)
        try:
            child = Popen([sys.executable, "-I", "-S", "-c", _PROGRAM, str(fd), grant.action, grant.sha256],
                          pass_fds=(fd,), stdin=PIPE, stdout=PIPE, stderr=DEVNULL,
                          env={}, close_fds=True, bufsize=0)
        finally:
            os.close(fd)
        with self._lock:
            self._owned[ticket.execution_id] = _OwnedRead(ticket, grant, child)
        return child

    def start(self, job_id: str, *, claim_request=None) -> dict:
        from pai import job_runner, job_worker

        if self._root is None or self._grant_for(job_runner.get(job_id)) is None:
            return {"ok": False, "claimed": 0, "mode": "r4", "error": "R4 exact read grant unavailable"}
        return job_worker.run_once(dry_run=False, job_id=job_id, r4_boundary=self._boundary,
                                   r4_launcher=self._launcher, r4_claim_request=claim_request)

    def finish(self, conn, execution_id: str, *, wait_seconds: float) -> bytes | None:
        """Return approved contents only to the in-process caller after settlement."""
        if conn.in_transaction:
            raise ValueError("R4 read finish requires an idle database connection")
        if (not isinstance(execution_id, str) or type(wait_seconds) not in (int, float)
                or not 0 < wait_seconds <= 30):
            return None
        with self._lock:
            owned = self._owned.get(execution_id)
            if owned is None:
                return None
            if owned.payload is None:
                try:
                    code = owned.process.wait(timeout=wait_seconds)
                except TimeoutExpired:
                    return None
                with owned.process.stdout as out:
                    frame = out.read(len(_FRAME) + _MAX + 1)
                owned.process.stdin.close()
                payload = frame[len(_FRAME):]
                if (code != 0 or not frame.startswith(_FRAME) or len(payload) > _MAX
                        or not hmac.compare_digest(hashlib.sha256(payload).hexdigest(), owned.grant.sha256)):
                    del self._owned[execution_id]
                    return None
                owned.payload = payload
        ticket, g = owned.ticket, owned.grant
        b = ticket.binding
        key = "builtin-read:" + execution_id
        scope = ["r4-read-v1", b.plan_id, b.job_id, b.job_version, b.lifecycle_version,
                 b.aggregate_input_version, execution_id, ticket.generation, g.action, g.relative_path, g.sha256]
        digest = hashlib.sha256(json.dumps(scope, separators=(",", ":")).encode()).hexdigest()

        def authorize(db, identifier):
            row = db.execute("""
                SELECT j.action_type,j.action_payload,pv.aggregate_input_version
                FROM jobs j JOIN r4_plan_versions pv ON pv.plan_id=j.plan_id
                JOIN r4_worker_process_launches l ON l.execution_id=?
                WHERE j.id=? AND j.plan_id=? AND j.approved=1 AND j.status='running'
            """, (execution_id, b.job_id, b.plan_id)).fetchone()
            if identifier != key or row is None or row[0] != g.action:
                return None
            try:
                if json.loads(row[1]) != {"path": g.relative_path}:
                    return None
                valid = _utc(_clock(db)[1] + timedelta(seconds=10))
            except (TypeError, ValueError, OverflowError, RecursionError):
                return None
            live = ApprovalBinding(b.plan_id, b.job_id, b.job_version, b.lifecycle_version, row[2])
            return AuthorizedSettlement(key, ticket, live, "completed", True, "r4.builtin-read", digest, valid)

        if not settle_verified_execution(conn, key, authorize, aggregator=self._boundary.aggregator):
            return None
        with self._lock:
            self._owned.pop(execution_id, None)
        self._launcher.forget_settled(ticket)
        return owned.payload
