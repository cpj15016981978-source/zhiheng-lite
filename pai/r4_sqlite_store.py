"""SQLite R4 recovery adapter for existing jobs, plans, and job_events tables.

Explicit opt-in only. Use the same authoritative jobs.db connection. Before
production activation all participating writers must honor the R4 version
contract, and a verified evidence reader and metadata backfill are required.
This module never opens a path, auto-enrolls existing rows, or starts a Worker.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import sqlite3
from typing import Callable

from pai.r4_plan_contract import RecoveryJob, RecoveryPlan
from pai.r4_recovery_tx import RecoveryEvent, RecoveryRead, RecoveryRequest


_NOW = "strftime('%Y-%m-%dT%H:%M:%fZ', 'now')"
_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS r4_plan_versions (
        plan_id TEXT PRIMARY KEY NOT NULL REFERENCES plans(id) ON DELETE CASCADE,
        lifecycle_version INTEGER NOT NULL CHECK (lifecycle_version >= 0),
        aggregate_input_version INTEGER NOT NULL CHECK (aggregate_input_version >= 0)
    )""",
    """CREATE TABLE IF NOT EXISTS r4_job_versions (
        job_id TEXT PRIMARY KEY NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
        job_version INTEGER NOT NULL CHECK (job_version >= 0),
        is_required INTEGER NOT NULL CHECK (is_required IN (0, 1)),
        pending_reason TEXT,
        recovery_record_id TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS r4_recovery_receipts (
        request_id TEXT PRIMARY KEY NOT NULL,
        recovery_record_id TEXT NOT NULL UNIQUE
    )""",
)


def prepare_recovery_schema(conn: sqlite3.Connection) -> None:
    """Explicitly install metadata tables; do not change any existing rows."""
    if conn.in_transaction:
        raise ValueError("recovery schema requires a connection with no active transaction")
    if conn.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
        raise ValueError("recovery requires SQLite foreign keys to be enabled")
    conn.execute("BEGIN IMMEDIATE")
    try:
        # Validate the existing table shape even on connections with no Jobs.
        conn.execute("SELECT id, plan_id, status, attempts, approved, approved_by, updated_at FROM jobs LIMIT 0")
        conn.execute("SELECT id, status, updated_at FROM plans LIMIT 0")
        conn.execute("SELECT job_id, type, payload, at FROM job_events LIMIT 0")
        for statement in _SCHEMA:
            conn.execute(statement)
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


@dataclass(frozen=True)
class VerifiedRecovery:
    """Bound, read-only verification for this approval and proposed recovery."""

    recovery_record_id: str
    authorized: bool
    record_valid: bool
    ready_after_recovery: bool


# This reader must check the approval, verified recovery record and all
# readiness gates using the given transaction, including absence of an
# unverified prior side effect. No default, permissive, or network reader.
EvidenceReader = Callable[[sqlite3.Connection, RecoveryRequest], VerifiedRecovery | None]


class SqliteRecoveryStore:
    """Production table mapping; transaction ownership stays with recover_job."""

    def __init__(self, read_evidence: EvidenceReader) -> None:
        self._read_evidence = read_evidence

    def read_for_recovery(self, conn: sqlite3.Connection, request: RecoveryRequest) -> RecoveryRead | None:
        row = conn.execute(
            """SELECT p.status, pv.lifecycle_version, pv.aggregate_input_version,
                      j.status, j.attempts, jv.job_version, jv.is_required, jv.pending_reason
               FROM jobs AS j
               JOIN plans AS p ON p.id=j.plan_id
               JOIN r4_job_versions AS jv ON jv.job_id=j.id
               JOIN r4_plan_versions AS pv ON pv.plan_id=p.id
               WHERE j.id=? AND p.id=?""",
            (request.job_id, request.plan_id),
        ).fetchone()
        if row is None:
            return None  # Old rows are not on-boarded or assumed eligible.
        p_status, life, agg, j_status, attempts, version, required, pending_reason = row
        if required != 1 or p_status != "failed" or j_status != "failed":
            return None
        proof = self._read_evidence(conn, request)
        if proof is None or not isinstance(proof.recovery_record_id, str) or not proof.recovery_record_id.strip():
            return None
        return RecoveryRead(
            plan=RecoveryPlan(request.plan_id, p_status),
            job=RecoveryJob(request.job_id, request.plan_id, j_status, attempts, pending_reason),
            job_version=version,
            plan_version=life,
            aggregate_input_version=agg,
            is_required=True,
            authorized=proof.authorized,
            recovery_record_valid=proof.record_valid,
            ready_after_recovery=proof.ready_after_recovery,
            recovery_record_id=proof.recovery_record_id,
        )

    def update_selected_job(
        self, conn: sqlite3.Connection, before: RecoveryRead, new_job: RecoveryJob, *, approval_id: str,
    ) -> bool:
        if not before.recovery_record_id:
            return False
        changed = conn.execute(
            """UPDATE r4_job_versions
               SET job_version=job_version+1, pending_reason=?, recovery_record_id=?
               WHERE job_id=? AND job_version=? AND is_required=1""",
            (new_job.pending_reason, before.recovery_record_id, before.job.job_id, before.job_version),
        ).rowcount
        if changed != 1:
            return False
        # Clear the legacy execution flag, not the separately verified R4
        # recovery record. Never reset attempts or implicitly start a Job.
        return conn.execute(
            f"""UPDATE jobs SET status=?, approved=0, approved_by='', updated_at={_NOW}
                WHERE id=? AND plan_id=? AND status=? AND attempts=?""",
            (new_job.status, before.job.job_id, before.job.plan_id, before.job.status, new_job.attempts),
        ).rowcount == 1

    def update_plan_and_aggregate_input(
        self, conn: sqlite3.Connection, before: RecoveryRead, new_plan: RecoveryPlan,
    ) -> bool:
        changed = conn.execute(
            """UPDATE r4_plan_versions
               SET lifecycle_version=lifecycle_version+1, aggregate_input_version=aggregate_input_version+1
               WHERE plan_id=? AND lifecycle_version=? AND aggregate_input_version=?""",
            (before.plan.plan_id, before.plan_version, before.aggregate_input_version),
        ).rowcount
        if changed != 1:
            return False
        return conn.execute(
            f"UPDATE plans SET status=?, updated_at={_NOW} WHERE id=? AND status=?",
            (new_plan.status, before.plan.plan_id, before.plan.status),
        ).rowcount == 1

    def append_recovery_event(self, conn: sqlite3.Connection, event: RecoveryEvent) -> None:
        if not event.recovery_record_id:
            raise ValueError("verified recovery record is required")
        request = event.request
        conn.execute(
            "INSERT INTO r4_recovery_receipts(request_id, recovery_record_id) VALUES (?, ?)",
            (request.request_id, event.recovery_record_id),
        )
        payload = json.dumps({
            "plan_id": request.plan_id,
            "approval_id": request.approval_id,
            "request_id": request.request_id,
            "recovery_record_id": event.recovery_record_id,
            "attempts": event.previous_attempts,
            "pending_reason": "manually_recovered",
        })
        conn.execute(
            f"""INSERT INTO job_events(job_id, type, payload, at)
                VALUES (?, 'resumed_by_user', ?, {_NOW})""",
            (request.job_id, payload),
        )
