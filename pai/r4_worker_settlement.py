"""Explicit, version-bound R4 execution settlement. Never retries or dispatches."""
from __future__ import annotations

from dataclasses import dataclass
import json
import re
import sqlite3
from typing import Callable

from pai.r4_execution_evidence import LatestExecution
from pai.r4_plan_aggregation import AggregateRequest, PlanAggregator, aggregation_enabled
from pai.r4_plan_contract import parse_utc_ms
from pai.r4_prior_execution_reviews import ApprovalBinding
from pai.r4_worker_boundary import ExecutionTicket

_NOW = "strftime('%Y-%m-%dT%H:%M:%fZ','now')"
_CAP = (1 << 63) - 1
_ID = re.compile(r"[A-Za-z0-9_.:~-]{1,128}")
_EXEC_ID = re.compile(r"[A-Za-z0-9_.~-]{1,40}")
_DIGEST = re.compile(r"[a-f0-9]{64}")
_OUTCOMES = ("completed", "failed_effects_cleared", "not_dispatched")


@dataclass(frozen=True)
class AuthorizedSettlement:
    authorization_id: str
    ticket: ExecutionTicket
    current_binding: ApprovalBinding
    outcome: str
    execution_quiesced: bool
    issuer_ref: str
    artifact_digest: str
    valid_until: str


@dataclass(frozen=True)
class SettledFailedExecution:
    execution: LatestExecution
    disposition: str
    issuer_ref: str
    artifact_digest: str
    settled_at: str


ResolveSettlement = Callable[[sqlite3.Connection, str], AuthorizedSettlement | None]


def prepare_worker_settlement_schema(conn: sqlite3.Connection) -> None:
    if conn.in_transaction or conn.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
        raise ValueError("settlement setup needs foreign keys and no active transaction")
    conn.execute("SELECT execution_id FROM r4_worker_executions LIMIT 0")
    conn.execute("""CREATE TABLE IF NOT EXISTS r4_worker_settlements (
        execution_id TEXT PRIMARY KEY NOT NULL REFERENCES r4_worker_executions(execution_id),
        authorization_id TEXT NOT NULL UNIQUE,
        outcome TEXT NOT NULL CHECK (outcome IN ('completed','failed_effects_cleared','not_dispatched')),
        settled_job_version INTEGER NOT NULL,
        issuer_ref TEXT NOT NULL,
        artifact_digest TEXT NOT NULL,
        settled_at TEXT NOT NULL
    )""")


def _match(value: object, pattern: re.Pattern = _ID) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _version(value: object, *, upper: int = _CAP) -> bool:
    return type(value) is int and 0 <= value <= upper


def _binding_shape(binding: object) -> bool:
    return (isinstance(binding, ApprovalBinding)
            and _match(binding.plan_id) and _match(binding.job_id)
            and all(_version(v, upper=_CAP - 1) for v in (
                binding.job_version, binding.lifecycle_version, binding.aggregate_input_version,
            )))


def _valid(grant: AuthorizedSettlement, authorization_id: str, now_text: str) -> bool:
    end, now = parse_utc_ms(grant.valid_until), parse_utc_ms(now_text)
    ticket, binding = grant.ticket, grant.current_binding
    if (not isinstance(ticket, ExecutionTicket) or not _binding_shape(ticket.binding)
            or not _binding_shape(binding) or not _match(ticket.execution_id, _EXEC_ID)
            or not _version(ticket.generation) or ticket.generation == 0):
        return False
    claimed = ticket.binding
    return (
        grant.authorization_id == authorization_id and grant.execution_quiesced is True
        and grant.outcome in _OUTCOMES and _match(grant.issuer_ref) and _match(grant.artifact_digest, _DIGEST)
        and end is not None and now is not None and now < end
        and (binding.plan_id, binding.job_id, binding.job_version, binding.lifecycle_version)
        == (claimed.plan_id, claimed.job_id, claimed.job_version, claimed.lifecycle_version)
        and binding.aggregate_input_version >= claimed.aggregate_input_version
    )


def settle_verified_execution(
    conn: sqlite3.Connection, authorization_id: str, resolve: ResolveSettlement,
    *, aggregator: PlanAggregator | None = None,
) -> bool:
    """Fence this generation, store the result and advance the Job atomically.

    The trusted resolver must independently verify the scoped authorization,
    that this execution cannot still dispatch, and the outcome against the
    original target. Never accept a flag copied from HTTP or an action error.
    Unknown outcomes stay unresolved. The Plan aggregator is not run here.
    """
    if conn.in_transaction:
        raise ValueError("settlement owns its transaction")
    if not _match(authorization_id):
        return False
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        if aggregation_enabled(conn) != (aggregator is not None):
            return False
        if conn.execute("SELECT 1 FROM r4_worker_settlements WHERE authorization_id=?", (authorization_id,)).fetchone():
            return False
        grant = resolve(conn, authorization_id)
        now_text = conn.execute(f"SELECT {_NOW}").fetchone()[0]
        if not isinstance(grant, AuthorizedSettlement) or not _valid(grant, authorization_id, now_text):
            return False
        t, b = grant.ticket, grant.current_binding
        row = conn.execute("""
            SELECT x.claimed_at,x.dispatch_intent_at,j.attempts FROM r4_worker_executions x
            JOIN jobs j ON j.id=x.job_id AND j.plan_id=x.plan_id AND j.status='running'
            JOIN plans p ON p.id=j.plan_id AND p.status IN ('pending','running','waiting')
            JOIN r4_job_versions jv ON jv.job_id=j.id AND jv.job_version=x.job_version AND jv.is_required=1
            JOIN r4_plan_versions pv ON pv.plan_id=p.id AND pv.lifecycle_version=x.lifecycle_version
            WHERE x.job_id=? AND x.plan_id=? AND x.execution_id=? AND x.generation=?
              AND x.job_version=? AND x.lifecycle_version=? AND x.aggregate_input_version=?
              AND pv.aggregate_input_version=? AND x.settled_at IS NULL
              AND NOT EXISTS (SELECT 1 FROM r4_worker_executions y
                              WHERE y.job_id=x.job_id AND y.generation>x.generation)
        """, (b.job_id, b.plan_id, t.execution_id, t.generation, t.binding.job_version,
              t.binding.lifecycle_version, t.binding.aggregate_input_version, b.aggregate_input_version)).fetchone()
        if row is None:
            return False
        claimed, intent, attempts = row
        if not _version(attempts) or (intent is None) != (grant.outcome == "not_dispatched"):
            return False
        claimed_at, intent_at, now = map(parse_utc_ms, (claimed, intent, now_text))
        if (claimed_at is None or now is None or claimed_at > now
                or (intent is not None and (intent_at is None or not claimed_at <= intent_at <= now))):
            return False
        failed_after_dispatch = grant.outcome == "failed_effects_cleared"
        if failed_after_dispatch and attempts == _CAP:
            return False
        terminal = "done" if grant.outcome == "completed" else "failed"
        updated_attempts = attempts + int(failed_after_dispatch)
        if conn.execute("""
            UPDATE r4_worker_executions SET settled_at=? WHERE execution_id=? AND settled_at IS NULL
        """, (now_text, t.execution_id)).rowcount != 1:
            raise RuntimeError("R4 settlement lost execution fence")
        if conn.execute("""
            UPDATE jobs SET status=?,attempts=?,approved=0,approved_by='',updated_at=?
            WHERE id=? AND plan_id=? AND status='running' AND attempts=?
        """, (terminal, updated_attempts, now_text, b.job_id, b.plan_id, attempts)).rowcount != 1:
            raise RuntimeError("R4 settlement lost Job CAS")
        if conn.execute("""
            UPDATE r4_job_versions SET job_version=job_version+1
            WHERE job_id=? AND job_version=? AND is_required=1
        """, (b.job_id, b.job_version)).rowcount != 1:
            raise RuntimeError("R4 settlement lost Job version CAS")
        if conn.execute("""
            UPDATE r4_plan_versions SET aggregate_input_version=aggregate_input_version+1
            WHERE plan_id=? AND lifecycle_version=? AND aggregate_input_version=?
        """, (b.plan_id, b.lifecycle_version, b.aggregate_input_version)).rowcount != 1:
            raise RuntimeError("R4 settlement lost Plan version CAS")
        conn.execute("""
            INSERT INTO r4_worker_settlements(execution_id,authorization_id,outcome,settled_job_version,
                issuer_ref,artifact_digest,settled_at) VALUES (?,?,?,?,?,?,?)
        """, (t.execution_id, authorization_id, grant.outcome, b.job_version + 1, grant.issuer_ref,
              grant.artifact_digest, now_text))
        conn.execute("""
            INSERT INTO job_events(job_id,type,payload,at) VALUES (?, 'r4_execution_settled', ?, ?)
        """, (b.job_id, json.dumps({"execution_id": t.execution_id, "generation": t.generation,
                                   "outcome": grant.outcome, "attempts": updated_attempts}), now_text))
        if aggregator is not None:
            request = AggregateRequest(b.plan_id, b.lifecycle_version, b.aggregate_input_version + 1,
                                       "worker_settlement", authorization_id)
            if aggregator.apply(conn, request) is None:
                raise RuntimeError("R4 settlement aggregation could not be verified")
        return True


def read_settled_failed_execution(
    conn: sqlite3.Connection, binding: ApprovalBinding,
) -> SettledFailedExecution | None:
    """Source for the ledger after Plan aggregation, not a recovery authorization."""
    if not conn.in_transaction:
        raise ValueError("settled evidence must be read in the caller's transaction")
    if not _binding_shape(binding):
        return None
    row = conn.execute("""
        SELECT x.execution_id,x.generation,s.outcome,s.issuer_ref,s.artifact_digest,s.settled_at,
               strftime('%Y-%m-%dT%H:%M:%fZ','now')
          FROM r4_worker_executions x
          JOIN r4_worker_settlements s ON s.execution_id=x.execution_id AND s.settled_at=x.settled_at
          JOIN jobs j ON j.id=x.job_id AND j.plan_id=x.plan_id AND j.status='failed'
          JOIN plans p ON p.id=j.plan_id AND p.status='failed'
          JOIN r4_job_versions jv ON jv.job_id=j.id AND jv.job_version=s.settled_job_version AND jv.is_required=1
          JOIN r4_plan_versions pv ON pv.plan_id=p.id
         WHERE x.job_id=? AND x.plan_id=? AND jv.job_version=?
           AND pv.lifecycle_version=? AND pv.aggregate_input_version=?
           AND NOT EXISTS (SELECT 1 FROM r4_worker_executions y
                           WHERE y.job_id=x.job_id AND y.generation>x.generation)
    """, (binding.job_id, binding.plan_id, binding.job_version,
          binding.lifecycle_version, binding.aggregate_input_version)).fetchone()
    if row is None:
        return None
    execution_id, generation, outcome, issuer, digest, settled_at, now_text = row
    at, now = parse_utc_ms(settled_at), parse_utc_ms(now_text)
    if (outcome not in ("failed_effects_cleared", "not_dispatched") or not _match(execution_id, _EXEC_ID)
            or not _version(generation) or generation == 0 or not _match(issuer)
            or not _match(digest, _DIGEST) or at is None or now is None or at > now):
        return None
    disposition = "effects_cleared" if outcome == "failed_effects_cleared" else "not_dispatched"
    return SettledFailedExecution(LatestExecution(binding, execution_id, generation), disposition, issuer, digest, settled_at)
