"""Opt-in R4 attempt policy. No legacy default, approval issuer, or dispatch."""
from __future__ import annotations

from dataclasses import dataclass
import re
import sqlite3
from typing import Callable

from pai.r4_plan_contract import parse_utc_ms
from pai.r4_plan_definition import (
    PlanGateEvidence, read_plan_gate_evidence, registered_plan_definition_digest,
)
from pai.r4_prior_execution_reviews import ApprovalBinding

_ID = re.compile(r"[A-Za-z0-9_.:~-]{1,128}")
_NOW = "strftime('%Y-%m-%dT%H:%M:%fZ','now')"
_MAX_SQLITE_INT = (1 << 63) - 1


@dataclass(frozen=True)
class AuthorizedPolicyChange:
    """Exact, verified change returned by a trusted control-plane resolver."""

    authorization_id: str
    action: str
    plan_id: str
    revision: str
    definition_digest: str
    approver_ref: str
    valid_until: str
    limit: int | None


@dataclass(frozen=True)
class AttemptPolicyEvidence:
    plan: PlanGateEvidence
    limit: int
    attempts: int
    policy_approval_id: str


def _identifier(value: object) -> bool:
    return isinstance(value, str) and _ID.fullmatch(value) is not None


def _limit(value: object) -> bool:
    return type(value) is int and 0 <= value <= _MAX_SQLITE_INT


def prepare_attempt_policy_schema(conn: sqlite3.Connection) -> None:
    """Explicit additive setup after the Plan definition schema."""
    if conn.in_transaction:
        raise ValueError("attempt policy setup requires no active transaction")
    conn.execute("SELECT plan_id, attempt_policy_revision FROM r4_plan_definitions LIMIT 0")
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("""CREATE TABLE IF NOT EXISTS r4_attempt_policies (
            plan_id TEXT NOT NULL, revision TEXT NOT NULL, definition_digest TEXT NOT NULL,
            attempt_limit INTEGER NOT NULL CHECK (attempt_limit >= 0),
            approval_id TEXT NOT NULL UNIQUE, revoked_at TEXT,
            PRIMARY KEY (plan_id,revision)
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS r4_attempt_policy_events (
            authorization_id TEXT PRIMARY KEY NOT NULL,
            action TEXT NOT NULL CHECK (action IN ('approve','revoke')),
            plan_id TEXT NOT NULL, revision TEXT NOT NULL, definition_digest TEXT NOT NULL,
            approver_ref TEXT NOT NULL, attempt_limit INTEGER, at TEXT NOT NULL
        )""")
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


ResolvePolicyChange = Callable[[sqlite3.Connection, str], AuthorizedPolicyChange | None]


def apply_authorized_policy_change(
    conn: sqlite3.Connection, authorization_id: str, resolve: ResolvePolicyChange,
) -> bool:
    """Resolve authorization inside the write transaction; never trust client fields.

    The resolver is supplied by trusted startup and must authenticate the
    approver, check their scope and verify the exact change, including digest,
    and that its authorization is current. No production resolver is installed.
    A revision is immutable except for irreversibly revoking it. The audit row
    consumes the authorization ID in the same transaction as the change.
    """
    if conn.in_transaction:
        raise ValueError("attempt policy change owns its transaction")
    if not _identifier(authorization_id):
        return False
    conn.execute("BEGIN IMMEDIATE")
    try:
        if conn.execute("SELECT 1 FROM r4_attempt_policy_events WHERE authorization_id=?",
                        (authorization_id,)).fetchone() is not None:
            conn.execute("ROLLBACK")
            return False
        change = resolve(conn, authorization_id)
        now_text = conn.execute(f"SELECT {_NOW}").fetchone()[0]
        if not isinstance(change, AuthorizedPolicyChange):
            conn.execute("ROLLBACK")
            return False
        end, now = parse_utc_ms(change.valid_until), parse_utc_ms(now_text)
        valid_action = ((change.action == "approve" and _limit(change.limit))
                        or (change.action == "revoke" and change.limit is None))
        if (change.authorization_id != authorization_id or end is None or now is None or end <= now
                or not all(_identifier(v) for v in (change.plan_id, change.revision, change.approver_ref))
                or not isinstance(change.definition_digest, str)
                or re.fullmatch(r"[0-9a-f]{64}", change.definition_digest) is None
                or not valid_action):
            conn.execute("ROLLBACK")
            return False
        if change.action == "approve":
            if registered_plan_definition_digest(conn, change.plan_id, change.revision) != change.definition_digest:
                conn.execute("ROLLBACK")
                return False
            result = conn.execute("""
                INSERT INTO r4_attempt_policies(plan_id,revision,definition_digest,attempt_limit,approval_id)
                VALUES (?,?,?,?,?)
                ON CONFLICT(plan_id,revision) DO NOTHING
            """, (change.plan_id, change.revision, change.definition_digest, change.limit, authorization_id))
        else:
            result = conn.execute("""
                UPDATE r4_attempt_policies SET revoked_at=?
                WHERE plan_id=? AND revision=? AND definition_digest=? AND revoked_at IS NULL
            """, (now_text, change.plan_id, change.revision, change.definition_digest))
        if result.rowcount != 1:
            conn.execute("ROLLBACK")
            return False
        conn.execute("""
            INSERT INTO r4_attempt_policy_events
            (authorization_id,action,plan_id,revision,definition_digest,approver_ref,attempt_limit,at)
            VALUES (?,?,?,?,?,?,?,?)
        """, (authorization_id, change.action, change.plan_id, change.revision, change.definition_digest,
              change.approver_ref, change.limit, now_text))
        conn.execute("COMMIT")
        return True
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def read_attempt_policy_evidence(conn: sqlite3.Connection, binding: ApprovalBinding) -> AttemptPolicyEvidence | None:
    """Read this Plan's exact unrevoked policy and real cumulative attempts.

    Call again in the transaction that consumes an approval. This supplies only
    graph, deadline and attempt gates, not a side-effect proof or approval.
    """
    plan = read_plan_gate_evidence(conn, binding)
    if plan is None:
        return None
    row = conn.execute("""
        SELECT p.attempt_limit,j.attempts,p.approval_id
        FROM r4_attempt_policies p
        JOIN r4_attempt_policy_events e ON e.authorization_id=p.approval_id
            AND e.action='approve' AND e.plan_id=p.plan_id AND e.revision=p.revision
            AND e.definition_digest=p.definition_digest AND e.attempt_limit=p.attempt_limit
        JOIN jobs j ON j.id=? AND j.plan_id=p.plan_id
        WHERE p.plan_id=? AND p.revision=? AND p.definition_digest=? AND p.revoked_at IS NULL
    """, (binding.job_id, binding.plan_id, plan.attempt_policy_revision, plan.definition_digest)).fetchone()
    if row is None:
        return None
    limit, attempts, approval_id = row
    if not _limit(limit) or not _limit(attempts) or attempts >= limit or not _identifier(approval_id):
        return None
    return AttemptPolicyEvidence(plan, limit, attempts, approval_id)
