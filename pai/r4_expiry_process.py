"""Opt-in cooperative stop for an owned Linux child, with separate effects proof.

No PID discovery, forced termination, default startup wiring or Windows path.
Use only for a child launched by the caller with the dedicated STOP pipe, bound
to its R4 ticket at launch. An exited child does not prove its effects resolved
or that other execution instances, including descendants, cannot still act.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
import math
import os
import sqlite3
import stat
from subprocess import Popen, TimeoutExpired
import sys
from threading import Lock
from typing import Callable

from pai.r4_expiry_evidence import AuthorizedStopEvent, _current, append_expiry_stop_event
from pai.r4_expiry_finalization import StopTarget, _match, _version
from pai.r4_plan_contract import parse_utc_ms
from pai.r4_plan_expiry import _clock, _utc
from pai.r4_worker_boundary import ExecutionTicket

_START = b"START\n"
_STOP = b"STOP\n"


@dataclass(frozen=True)
class StopObservation:
    target: StopTarget
    returncode: int
    observed_at: str


@dataclass(frozen=True)
class VerifiedProcessDisposition:
    observation: StopObservation
    issuer_ref: str
    artifact_digest: str


# This verifier must separately examine evidence outside the child protocol
# (including descendants/other execution instances and effect reconciliation).
# Return None if either fact cannot be established. Do not echo the exit code.
VerifyProcessDisposition = Callable[[StopObservation], VerifiedProcessDisposition | None]


class OwnedCooperativeProcess:
    """Exact in-memory handle for a controller-owned child and its launch ticket."""

    def __init__(self, ticket: ExecutionTicket, process: Popen):
        if (sys.platform != "linux" or not isinstance(ticket, ExecutionTicket)
                or not isinstance(process, Popen) or process.stdin is None):
            raise ValueError("cooperative stop requires a Linux child with a dedicated STOP pipe")
        fd = process.stdin.fileno()
        if not stat.S_ISFIFO(os.fstat(fd).st_mode):
            raise ValueError("cooperative stop channel must be a pipe")
        self._ticket = ticket
        self._process = process
        self._fd = fd
        self._lock = Lock()
        self._requested = False
        os.set_blocking(fd, False)

    def _matches(self, target: StopTarget) -> bool:
        t = self._ticket
        return ((t.binding.plan_id, t.binding.job_id, t.execution_id, t.generation)
                == (target.plan_id, target.job_id, target.execution_id, target.generation)
                and target.status == "cancel_requested"
                and target.lifecycle_version > t.binding.lifecycle_version
                and target.aggregate_input_version > t.binding.aggregate_input_version
                and target.job_version > t.binding.job_version)

    def _start(self) -> bool:
        """Release a newly launched child only after the Worker rechecks its fence."""
        with self._lock:
            if self._requested or self._process.poll() is not None or self._process.stdin.closed:
                return False
            try:
                return os.write(self._fd, _START) == len(_START)
            except OSError:
                return False

    def _stop(self, timeout: float) -> int | None:
        with self._lock:
            # Do not reinterpret an unsolicited exit as a successful stop.
            if not self._requested:
                if self._process.poll() is not None or self._process.stdin.closed:
                    return None
                try:
                    if os.write(self._fd, _STOP) != len(_STOP):
                        return None
                except OSError:
                    return None
                self._requested = True
        try:
            return self._process.wait(timeout=timeout)
        except TimeoutExpired:
            return None


def stop_owned_expiry_process(
    conn: sqlite3.Connection, target: StopTarget, child: OwnedCooperativeProcess, event_id: str,
    verify_disposition: VerifyProcessDisposition, *, wait_seconds: float, validity_seconds: int,
) -> bool:
    """Ask this child to stop and append a verified receipt, never finalize here.

    No SQLite write lock is held during I/O or independent reconciliation.
    The append revalidates the exact live target under its own write fence.
    A timeout, stale version, pre-existing exit, or unverified effects leaves
    the cancellation pending. There is no escalation to signals.
    """
    if conn.in_transaction:
        raise ValueError("cooperative stop needs an idle database connection")
    if (not isinstance(target, StopTarget) or not _match(event_id)
            or not all(_version(n) for n in (target.candidate_id, target.lifecycle_version,
                                           target.aggregate_input_version, target.job_version, target.generation))
            or not isinstance(child, OwnedCooperativeProcess) or not child._matches(target)
            or type(wait_seconds) not in (int, float) or not 0 < wait_seconds <= 30
            or not math.isfinite(wait_seconds)
            or type(validity_seconds) is not int or not 1 <= validity_seconds <= 300):
        return False
    current = _current(conn, target)
    if current is None or parse_utc_ms(current[0]) is None:
        return False
    result = child._stop(wait_seconds)
    if result != 0:
        return False
    now_text, now = _clock(conn)
    observation = StopObservation(target, result, now_text)
    proof = verify_disposition(observation)
    if not isinstance(proof, VerifiedProcessDisposition) or proof.observation != observation:
        return False
    try:
        end = _utc(now + timedelta(seconds=validity_seconds))
    except OverflowError:
        return False
    event = AuthorizedStopEvent(event_id, target, proof.issuer_ref, "stopped_effects_resolved",
                                proof.artifact_digest, now_text, end)
    return append_expiry_stop_event(conn, event_id, lambda *_: event)
