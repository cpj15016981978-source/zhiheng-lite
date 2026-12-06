"""Own the SQLite transaction for the R4 one-job manual recovery command.

No implicit claim, production schema changes, or connection discovery.
A persistence adapter supplies authoritative checks and writes using only the
connection provided by this module. See Issue #6, comment 7451199807, §7.4.
"""
from __future__ import annotations

from dataclasses import dataclass
import sqlite3
from typing import Protocol

from pai.r4_plan_contract import RecoveryJob, RecoveryPlan, prepare_manual_recovery


@dataclass(frozen=True)
class RecoveryRequest:
    plan_id: str
    job_id: str
    approval_id: str
    request_id: str


@dataclass(frozen=True)
class RecoveryRead:
    plan: RecoveryPlan
    job: RecoveryJob
    job_version: int
    plan_version: int
    aggregate_input_version: int
    is_required: bool
    authorized: bool
    recovery_record_valid: bool
    ready_after_recovery: bool
    recovery_record_id: str | None = None


@dataclass(frozen=True)
class RecoveryEvent:
    request: RecoveryRequest
    previous_attempts: int
    recovery_record_id: str | None = None


class RecoveryStore(Protocol):
    """Map the R4 transaction onto actual storage without owning the transaction.

    read_for_recovery must be read-only and verify the requested approval,
    recovery record, dependency/approval/budget/deadline and post-recovery
    eligibility evidence from the authoritative database. Mark missing or
    unverifiable evidence false. Writes must use this connection only, never
    commit, open a second connection, or mutate another Job. Return True only
    when exactly one expected row was conditionally updated.
    """

    def read_for_recovery(self, conn: sqlite3.Connection, request: RecoveryRequest) -> RecoveryRead | None: ...

    def update_selected_job(
        self, conn: sqlite3.Connection, before: RecoveryRead, new_job: RecoveryJob, *, approval_id: str,
    ) -> bool: ...

    def update_plan_and_aggregate_input(
        self, conn: sqlite3.Connection, before: RecoveryRead, new_plan: RecoveryPlan,
    ) -> bool: ...

    def append_recovery_event(self, conn: sqlite3.Connection, event: RecoveryEvent) -> None: ...


class RecoveryConflict(RuntimeError):
    """A conditional write missed; caller must reread before any new attempt."""


def recover_job(conn: sqlite3.Connection, store: RecoveryStore, request: RecoveryRequest) -> bool:
    """Commit exactly one authorized Job recovery, or leave the database unchanged.

    A False return means the operation was denied. A missed conditional update
    or storage failure raises after rollback. Success does not authorize a claim.
    """
    if any(not isinstance(value, str) or not value.strip() for value in (
        request.plan_id, request.job_id, request.approval_id, request.request_id,
    )):
        raise ValueError("recovery requires nonempty plan, job, approval and request IDs")
    if conn.in_transaction:
        raise ValueError("recovery requires a connection with no active transaction")
    conn.execute("BEGIN IMMEDIATE")
    try:
        before = store.read_for_recovery(conn, request)
        if (
            before is None
            or before.is_required is not True
            or before.plan.plan_id != request.plan_id
            or before.job.plan_id != request.plan_id
            or before.job.job_id != request.job_id
        ):
            conn.execute("ROLLBACK")
            return False
        decision = prepare_manual_recovery(
            before.plan,
            before.job,
            authorized=before.authorized,
            recovery_record_valid=before.recovery_record_valid,
            ready=before.ready_after_recovery,
        )
        if decision is None:
            conn.execute("ROLLBACK")
            return False
        if store.update_selected_job(conn, before, decision.job, approval_id=request.approval_id) is not True:
            raise RecoveryConflict("selected Job changed")
        if store.update_plan_and_aggregate_input(conn, before, decision.plan) is not True:
            raise RecoveryConflict("Plan or aggregate input changed")
        store.append_recovery_event(
            conn, RecoveryEvent(request, before.job.attempts, before.recovery_record_id),
        )
        conn.execute("COMMIT")
        return True
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
