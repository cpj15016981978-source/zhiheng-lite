"""Read authoritative, version-bound manual-recovery evidence from jobs.db.

This module deliberately has no approval issuer and no legacy import/backfill.
A trusted producer must record the authorized recovery and matching gate
verification in the same database, and invalidate the binding whenever a fact
changes. A legacy Job approval or a transient web token is not an R4 approval.
"""
from __future__ import annotations

import sqlite3
from typing import Callable

from pai.r4_plan_contract import parse_utc_ms
from pai.r4_prior_execution_reviews import ApprovalBinding, latest_safe_review
from pai.r4_recovery_tx import RecoveryRequest
from pai.r4_sqlite_store import VerifiedRecovery


_CREATE = """
CREATE TABLE IF NOT EXISTS r4_recovery_evidence (
    approval_id TEXT PRIMARY KEY NOT NULL,
    recovery_record_id TEXT NOT NULL UNIQUE,
    approved_by TEXT NOT NULL,
    job_id TEXT NOT NULL REFERENCES r4_job_versions(job_id) ON DELETE CASCADE,
    plan_id TEXT NOT NULL REFERENCES r4_plan_versions(plan_id) ON DELETE CASCADE,
    job_version INTEGER NOT NULL CHECK (job_version >= 0),
    lifecycle_version INTEGER NOT NULL CHECK (lifecycle_version >= 0),
    aggregate_input_version INTEGER NOT NULL CHECK (aggregate_input_version >= 0),
    approved_at TEXT NOT NULL,
    approval_expires_at TEXT NOT NULL,
    revoked_at TEXT,
    checked_at TEXT NOT NULL,
    evidence_expires_at TEXT NOT NULL,
    dependency_ok INTEGER NOT NULL CHECK (dependency_ok IN (0, 1)),
    deadline_ok INTEGER NOT NULL CHECK (deadline_ok IN (0, 1)),
    prior_execution_safe INTEGER NOT NULL CHECK (prior_execution_safe IN (0, 1)),
    attempt_limit INTEGER NOT NULL CHECK (attempt_limit >= 0)
)
"""


def prepare_recovery_evidence_schema(conn: sqlite3.Connection) -> None:
    """Explicit additive setup; never imports or manufactures approvals."""
    if conn.in_transaction:
        raise ValueError("evidence schema requires no active transaction")
    if conn.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
        raise ValueError("evidence schema requires SQLite foreign keys enabled")
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("SELECT job_id, job_version FROM r4_job_versions LIMIT 0")
        conn.execute("SELECT plan_id, lifecycle_version, aggregate_input_version FROM r4_plan_versions LIMIT 0")
        conn.execute(_CREATE)
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def evidence_window_is_current(approved: str, approval_end: str, checked: str, evidence_end: str, now: str) -> bool:
    """Use one UTC and ordering rule for both evidence issuance and reading."""
    t_approved = parse_utc_ms(approved)
    t_approval_end = parse_utc_ms(approval_end)
    t_checked = parse_utc_ms(checked)
    t_evidence_end = parse_utc_ms(evidence_end)
    t_now = parse_utc_ms(now)
    return (
        t_approved is not None
        and t_approval_end is not None
        and t_checked is not None
        and t_evidence_end is not None
        and t_now is not None
        and t_approved <= t_checked <= t_now < min(t_approval_end, t_evidence_end)
    )


def source_bound_enabled(conn: sqlite3.Connection) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='r4_recovery_source_links'"
    ).fetchone() is not None


def read_recovery_evidence(
    conn: sqlite3.Connection, request: RecoveryRequest, *, require_prior_review: bool = False,
    verify_source_binding: Callable[[sqlite3.Connection, RecoveryRequest], bool] | None = None,
) -> VerifiedRecovery | None:
    """Fail closed if evidence is missing, stale, revoked or not for this Job.

    Use as the evidence reader for SqliteRecoveryStore. All authority and time
    values come from the recovery transaction, not from a Worker or a token.
    """
    if not conn.in_transaction:
        raise ValueError("read recovery evidence inside the recovery transaction")
    # Installing the strict schema is an opt-in cutover for this database.
    # Do not let another reader downgrade an approval, even if a link is missing.
    if source_bound_enabled(conn) != (verify_source_binding is not None):
        return None
    row = conn.execute(
        """SELECT e.recovery_record_id,e.approved_by,e.approved_at,e.approval_expires_at,
                  e.checked_at,e.evidence_expires_at,e.dependency_ok,e.deadline_ok,
                  e.prior_execution_safe,e.attempt_limit,j.attempts,
                  strftime('%Y-%m-%dT%H:%M:%fZ','now')
           FROM r4_recovery_evidence AS e
           JOIN jobs AS j ON j.id=e.job_id AND j.plan_id=e.plan_id
           JOIN plans AS p ON p.id=e.plan_id
           JOIN r4_job_versions AS jv ON jv.job_id=j.id AND jv.job_version=e.job_version
           JOIN r4_plan_versions AS pv ON pv.plan_id=p.id
             AND pv.lifecycle_version=e.lifecycle_version
             AND pv.aggregate_input_version=e.aggregate_input_version
           WHERE e.approval_id=? AND e.job_id=? AND e.plan_id=?
             AND e.revoked_at IS NULL AND jv.is_required=1
             AND j.status='failed' AND p.status='failed'
             AND NOT EXISTS (
                 SELECT 1 FROM r4_recovery_receipts AS r
                 WHERE r.request_id=? OR r.recovery_record_id=e.recovery_record_id
             )""",
        (request.approval_id, request.job_id, request.plan_id, request.request_id),
    ).fetchone()
    if row is None:
        return None
    (record_id, approved_by, approved, approval_end, checked, evidence_end,
     dep_ok, deadline_ok, safe, attempt_limit, attempts, now) = row
    if not all(isinstance(v, str) and v.strip() for v in (record_id, approved_by)):
        return None
    if not evidence_window_is_current(approved, approval_end, checked, evidence_end, now):
        return None
    ready = (
        dep_ok == deadline_ok == safe == 1
        and type(attempts) is int
        and type(attempt_limit) is int
        and 0 <= attempts < attempt_limit
    )
    if not _prior_review_is_current(conn, request, now, required=require_prior_review):
        return None
    if verify_source_binding is not None:
        if not ready or verify_source_binding(conn, request) is not True:
            return None
        final_now = conn.execute("SELECT strftime('%Y-%m-%dT%H:%M:%fZ','now')").fetchone()[0]
        if not evidence_window_is_current(approved, approval_end, checked, evidence_end, final_now):
            return None
    return VerifiedRecovery(record_id, authorized=True, record_valid=True, ready_after_recovery=ready)


def _prior_review_is_current(
    conn: sqlite3.Connection, request: RecoveryRequest, db_now: str, *, required: bool,
) -> bool:
    if not conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='r4_recovery_review_links'"
    ).fetchone():
        return not required
    row = conn.execute(
        """SELECT l.review_id,e.job_version,e.lifecycle_version,e.aggregate_input_version
           FROM r4_recovery_evidence AS e
           JOIN r4_recovery_review_links AS l ON l.approval_id=e.approval_id
           WHERE e.approval_id=?""",
        (request.approval_id,),
    ).fetchone()
    if row is None:
        return not required
    binding = ApprovalBinding(request.plan_id, request.job_id, *row[1:4])
    review = latest_safe_review(conn, binding, db_now)
    return review is not None and review[0] == row[0]


def read_review_bound_recovery_evidence(
    conn: sqlite3.Connection, request: RecoveryRequest,
) -> VerifiedRecovery | None:
    """Review-bound legacy adapter; never handles the strict source-bound schema."""
    return read_recovery_evidence(conn, request, require_prior_review=True)
