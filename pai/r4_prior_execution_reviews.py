"""Version-bound, audited human review of a prior Job's side effects."""
from __future__ import annotations

from dataclasses import dataclass
import json
import sqlite3
from typing import Callable

from pai.r4_plan_contract import parse_utc_ms


@dataclass(frozen=True)
class ApprovalBinding:
    plan_id: str
    job_id: str
    job_version: int
    lifecycle_version: int
    aggregate_input_version: int


@dataclass(frozen=True)
class PriorExecutionReview:
    review_id: str
    binding: ApprovalBinding
    reviewer_sid: str
    evidence_ref: str
    verdict: str
    valid_until: str


def prepare_prior_execution_schema(conn: sqlite3.Connection) -> None:
    """Explicit additive setup. No production connection or backfill is opened."""
    if conn.in_transaction or conn.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
        raise ValueError("review setup needs foreign keys and no active transaction")
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("SELECT approval_id FROM r4_recovery_evidence LIMIT 0")
        conn.execute("""CREATE TABLE IF NOT EXISTS r4_prior_execution_reviews (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            review_id TEXT NOT NULL UNIQUE,
            job_id TEXT NOT NULL REFERENCES r4_job_versions(job_id),
            plan_id TEXT NOT NULL REFERENCES r4_plan_versions(plan_id),
            job_version INTEGER NOT NULL, lifecycle_version INTEGER NOT NULL,
            aggregate_input_version INTEGER NOT NULL, reviewer_sid TEXT NOT NULL,
            evidence_ref TEXT NOT NULL, verdict TEXT NOT NULL
                CHECK (verdict IN ('safe_to_retry','unsafe','unknown')),
            reviewed_at TEXT NOT NULL, valid_until TEXT NOT NULL
        )""")
        conn.execute("""CREATE INDEX IF NOT EXISTS r4_review_binding_seq
          ON r4_prior_execution_reviews(job_id,plan_id,job_version,lifecycle_version,aggregate_input_version,seq)""")
        conn.execute("""CREATE TABLE IF NOT EXISTS r4_recovery_review_links (
            approval_id TEXT PRIMARY KEY NOT NULL REFERENCES r4_recovery_evidence(approval_id),
            review_id TEXT NOT NULL REFERENCES r4_prior_execution_reviews(review_id)
        )""")
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def _values(binding: ApprovalBinding) -> tuple:
    return (binding.job_id, binding.plan_id, binding.job_version,
            binding.lifecycle_version, binding.aggregate_input_version)


def record_prior_execution_review(
    conn: sqlite3.Connection,
    review: PriorExecutionReview,
    *,
    confirm_reviewer: Callable[[PriorExecutionReview], bool],
    verify_evidence_reference: Callable[[sqlite3.Connection, PriorExecutionReview], bool],
) -> bool:
    """Trusted control-plane service; not an HTTP endpoint.

    The confirmation callback must independently authenticate and authorize
    this reviewer and display the exact binding, evidence reference and verdict.
    The evidence verifier is a server-owned, read-only lookup of authorized
    evidence in the same transaction, not a client checkbox or arbitrary path.
    """
    if conn.in_transaction:
        raise ValueError("manual review requires no active transaction")
    if review.verdict not in {"safe_to_retry", "unsafe", "unknown"} or not all(
        isinstance(value, str) and value.strip()
        for value in (review.review_id, review.reviewer_sid, review.evidence_ref)
    ):
        return False
    if confirm_reviewer(review) is not True:
        return False
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute(
            """SELECT strftime('%Y-%m-%dT%H:%M:%fZ','now') FROM jobs AS j
               JOIN plans AS p ON p.id=j.plan_id
               JOIN r4_job_versions AS jv ON jv.job_id=j.id
               JOIN r4_plan_versions AS pv ON pv.plan_id=p.id
               WHERE j.id=? AND p.id=? AND jv.job_version=? AND pv.lifecycle_version=?
                 AND pv.aggregate_input_version=? AND j.status='failed'
                 AND p.status='failed' AND jv.is_required=1""",
            _values(review.binding),
        ).fetchone()
        now = parse_utc_ms(row[0]) if row else None
        until = parse_utc_ms(review.valid_until)
        if now is None or until is None or until <= now or verify_evidence_reference(conn, review) is not True:
            conn.execute("ROLLBACK")
            return False
        conn.execute(
            """INSERT INTO r4_prior_execution_reviews(
                   review_id,job_id,plan_id,job_version,lifecycle_version,aggregate_input_version,
                   reviewer_sid,evidence_ref,verdict,reviewed_at,valid_until)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (review.review_id, *_values(review.binding), review.reviewer_sid, review.evidence_ref,
             review.verdict, row[0], review.valid_until),
        )
        conn.execute(
            "INSERT INTO job_events(job_id,type,payload,at) VALUES (?,'r4_prior_execution_reviewed',?,?)",
            (review.binding.job_id, json.dumps({"review_id": review.review_id, "verdict": review.verdict,
                                               "reviewer_sid": review.reviewer_sid}), row[0]),
        )
        conn.execute("COMMIT")
        return True
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def latest_safe_review(conn: sqlite3.Connection, binding: ApprovalBinding, db_now: str) -> tuple[str, str] | None:
    """Only the newest review may support recovery, even if an older one passed."""
    row = conn.execute(
        """SELECT review_id, verdict, reviewed_at, valid_until
           FROM r4_prior_execution_reviews
           WHERE job_id=? AND plan_id=? AND job_version=? AND lifecycle_version=? AND aggregate_input_version=?
           ORDER BY seq DESC LIMIT 1""",
        _values(binding),
    ).fetchone()
    if row is None or row[1] != "safe_to_retry":
        return None
    now, start, end = (parse_utc_ms(value) for value in (db_now, row[2], row[3]))
    if now is None or start is None or end is None or not start <= now < end:
        return None
    return row[0], row[3]
