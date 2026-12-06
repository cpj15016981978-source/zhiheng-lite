"""Trusted application-service boundary for an R4 human recovery approval.

The resolver is server-owned: it must independently verify the authenticated
operator's explicit approval bound to the exact action, IDs and versions, and
recheck the evidence against the database transaction. Never deserialize a
client body into a grant. This module is not an HTTP handler, does not consume
legacy tokens, and never starts or recovers a Job on its own.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import sqlite3
from typing import Callable

from pai.r4_recovery_evidence import evidence_window_is_current, source_bound_enabled
from pai.r4_prior_execution_reviews import ApprovalBinding, latest_safe_review


RECOVERY_APPROVAL_ACTION = "r4.recovery.approve"


@dataclass(frozen=True)
class RecoverySourceStamp:
    plan_definition_digest: str
    policy_approval_id: str
    execution_evidence_ref: str


@dataclass(frozen=True)
class ConfirmedRecoveryApproval:
    approval_id: str
    action: str
    approved_by: str
    job_id: str
    plan_id: str
    recovery_record_id: str
    job_version: int
    lifecycle_version: int
    aggregate_input_version: int
    approved_at: str
    approval_expires_at: str
    checked_at: str
    evidence_expires_at: str
    dependency_ok: bool
    deadline_ok: bool
    prior_execution_safe: bool
    attempt_limit: int
    prior_review_id: str | None = None
    source_stamp: RecoverySourceStamp | None = None


# Required, authenticated and read-only. A lookup miss, wrong scope or
# unverifiable proof produces None. Approval IDs are references, not secrets.
ResolveConfirmedApproval = Callable[[sqlite3.Connection, str], ConfirmedRecoveryApproval | None]


def _nonempty(*values: str) -> bool:
    return all(isinstance(value, str) and value.strip() for value in values)


def record_recovery_approval(
    conn: sqlite3.Connection, approval_id: str, resolve_confirmed: ResolveConfirmedApproval,
) -> bool:
    """Persist a verified approval and its audit event in one SQLite transaction.

    Rejected, invalid and already-recorded approvals return False, with no
    state changes. SQL failures roll back and propagate. This does not change
    legacy Job approval flags, Job/Plan status or attempts.
    """
    if not _nonempty(approval_id):
        raise ValueError("approval reference is required")
    if conn.in_transaction:
        raise ValueError("approval requires a connection with no active transaction")
    conn.execute("BEGIN IMMEDIATE")
    try:
        grant = resolve_confirmed(conn, approval_id)
        if not isinstance(grant, ConfirmedRecoveryApproval):
            conn.execute("ROLLBACK")
            return False
        if (
            source_bound_enabled(conn) != (grant.source_stamp is not None)
            or grant.approval_id != approval_id or grant.action != RECOVERY_APPROVAL_ACTION
            or not _nonempty(grant.approved_by, grant.job_id, grant.plan_id, grant.recovery_record_id)
            or any(type(value) is not int or value < 0 for value in (
                grant.job_version, grant.lifecycle_version, grant.aggregate_input_version, grant.attempt_limit,
            ))
            or any(flag is not True for flag in (grant.dependency_ok, grant.deadline_ok, grant.prior_execution_safe))
        ):
            conn.execute("ROLLBACK")
            return False

        row = conn.execute(
            """SELECT j.attempts, strftime('%Y-%m-%dT%H:%M:%fZ','now')
               FROM jobs AS j JOIN plans AS p ON p.id=j.plan_id
               JOIN r4_job_versions AS jv ON jv.job_id=j.id
               JOIN r4_plan_versions AS pv ON pv.plan_id=p.id
               WHERE j.id=? AND p.id=? AND j.status='failed' AND p.status='failed'
                 AND jv.is_required=1 AND jv.job_version=?
                 AND pv.lifecycle_version=? AND pv.aggregate_input_version=?
                 AND NOT EXISTS (
                     SELECT 1 FROM r4_recovery_evidence AS e
                     WHERE e.approval_id=? OR e.recovery_record_id=?
                 )
                 AND NOT EXISTS (
                     SELECT 1 FROM r4_recovery_receipts AS r WHERE r.recovery_record_id=?
                 )""",
            (grant.job_id, grant.plan_id, grant.job_version, grant.lifecycle_version, grant.aggregate_input_version,
             grant.approval_id, grant.recovery_record_id, grant.recovery_record_id),
        ).fetchone()
        if row is None:
            conn.execute("ROLLBACK")
            return False
        attempts, db_now = row
        if (
            type(attempts) is not int or not 0 <= attempts < grant.attempt_limit
            or not evidence_window_is_current(
                grant.approved_at, grant.approval_expires_at, grant.checked_at, grant.evidence_expires_at, db_now,
            )
        ):
            conn.execute("ROLLBACK")
            return False

        if grant.prior_review_id is not None:
            binding = ApprovalBinding(grant.plan_id, grant.job_id, grant.job_version,
                                      grant.lifecycle_version, grant.aggregate_input_version)
            review = latest_safe_review(conn, binding, db_now)
            if review is None or grant.prior_review_id != review[0] or grant.evidence_expires_at > review[1]:
                conn.execute("ROLLBACK")
                return False

        conn.execute(
            """INSERT INTO r4_recovery_evidence (
                 approval_id,recovery_record_id,approved_by,job_id,plan_id,
                 job_version,lifecycle_version,aggregate_input_version,approved_at,
                 approval_expires_at,checked_at,evidence_expires_at,dependency_ok,
                 deadline_ok,prior_execution_safe,attempt_limit)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,1,1,1,?)""",
            (grant.approval_id, grant.recovery_record_id, grant.approved_by, grant.job_id, grant.plan_id,
             grant.job_version, grant.lifecycle_version, grant.aggregate_input_version, grant.approved_at,
             grant.approval_expires_at, grant.checked_at, grant.evidence_expires_at, grant.attempt_limit),
        )
        if grant.prior_review_id is not None:
            conn.execute("INSERT INTO r4_recovery_review_links(approval_id,review_id) VALUES (?,?)",
                         (grant.approval_id, grant.prior_review_id))
        if grant.source_stamp is not None:
            stamp = grant.source_stamp
            if (not isinstance(stamp, RecoverySourceStamp) or not grant.prior_review_id
                    or not _nonempty(stamp.plan_definition_digest, stamp.policy_approval_id,
                                     stamp.execution_evidence_ref)):
                conn.execute("ROLLBACK")
                return False
            conn.execute(
                """INSERT INTO r4_recovery_source_links
                   (approval_id,plan_definition_digest,policy_approval_id,execution_evidence_ref)
                   VALUES (?,?,?,?)""",
                (grant.approval_id, stamp.plan_definition_digest, stamp.policy_approval_id,
                 stamp.execution_evidence_ref),
            )
        audit_data = {
            "approval_id": grant.approval_id,
            "recovery_record_id": grant.recovery_record_id,
            "approved_by": grant.approved_by,
            "plan_id": grant.plan_id,
        }
        if grant.prior_review_id is not None:
            audit_data["prior_review_id"] = grant.prior_review_id
        payload = json.dumps(audit_data)
        conn.execute(
            """INSERT INTO job_events(job_id,type,payload,at)
               VALUES (?, 'r4_recovery_approved', ?, ?)""",
            (grant.job_id, payload, db_now),
        )
        conn.execute("COMMIT")
        return True
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
