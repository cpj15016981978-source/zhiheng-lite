"""Opt-in R4 Worker claim and pre-dispatch transaction boundaries.

No startup wiring, settlement, side-effect attestation, or automatic retry.
The explicitly supplied authorizers must resolve eligibility and authorization
from trusted local state in each transaction.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import sqlite3
from typing import Callable
from uuid import uuid4

from pai.r4_claim_modes import (ClaimModeAuthority, ClaimRequest, DenialAuditFailed, append_claim,
                                claim_dispatch_allowed, claim_modes_enabled, claimed_recovery)
from pai.r4_plan_aggregation import AggregateRequest, PlanAggregator, aggregation_enabled
from pai.r4_plan_contract import parse_utc_ms
from pai.r4_prior_execution_reviews import ApprovalBinding

_NOW = "strftime('%Y-%m-%dT%H:%M:%fZ','now')"


@dataclass(frozen=True)
class ExecutionTicket:
    binding: ApprovalBinding
    execution_id: str
    generation: int


def has_enrollment_table(conn: sqlite3.Connection) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='r4_job_versions'"
    ).fetchone() is not None


def is_enrolled(conn: sqlite3.Connection, job_id: str) -> bool:
    return has_enrollment_table(conn) and conn.execute(
        "SELECT 1 FROM r4_job_versions WHERE job_id=?", (job_id,),
    ).fetchone() is not None


def prepare_worker_boundary_schema(conn: sqlite3.Connection) -> None:
    """Only explicit setup creates runtime tables."""
    if conn.in_transaction or conn.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
        raise ValueError("Worker setup requires foreign keys and no active transaction")
    conn.execute("SELECT job_id,job_version FROM r4_job_versions LIMIT 0")
    conn.execute("""CREATE TABLE IF NOT EXISTS r4_worker_executions (
        job_id TEXT NOT NULL,
        generation INTEGER NOT NULL CHECK (generation > 0),
        execution_id TEXT NOT NULL UNIQUE,
        plan_id TEXT NOT NULL,
        job_version INTEGER NOT NULL,
        lifecycle_version INTEGER NOT NULL,
        aggregate_input_version INTEGER NOT NULL,
        claimed_at TEXT NOT NULL,
        dispatch_intent_at TEXT,
        settled_at TEXT,
        PRIMARY KEY (job_id,generation)
    )""")


def _audit(conn: sqlite3.Connection, binding: ApprovalBinding, event: str, payload: dict) -> None:
    conn.execute(
        f"INSERT INTO job_events(job_id,type,payload,at) VALUES (?,?,?,{_NOW})",
        (binding.job_id, event, json.dumps(payload)),
    )


def _deadline_current(conn: sqlite3.Connection, deadline: str) -> bool:
    end = parse_utc_ms(deadline)
    now = parse_utc_ms(conn.execute(f"SELECT {_NOW}").fetchone()[0])
    return end is not None and now is not None and now < end


@dataclass(frozen=True)
class WorkerBoundary:
    allow_claim: Callable[[sqlite3.Connection, ApprovalBinding], bool]
    allow_dispatch: Callable[[sqlite3.Connection, ExecutionTicket], bool]
    aggregator: PlanAggregator | None = None
    claim_authority: ClaimModeAuthority | None = None

    def claim(self, conn: sqlite3.Connection, job_id: str,
              request: ClaimRequest | None = None) -> ExecutionTicket | None:
        """Persist generation, audit and running state in one transaction."""
        try:
            return self._claim(conn, job_id, request)
        except DenialAuditFailed as failure:
            # _claim has already rolled back. Never retry its decision.
            self.claim_authority.handle_audit_failure(conn, failure)
            return None

    def _claim(self, conn, job_id, request):
        if conn.in_transaction:
            raise ValueError("Worker claim owns its transaction")
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            if aggregation_enabled(conn) != (self.aggregator is not None):
                return None
            strict = claim_modes_enabled(conn)
            if strict:
                if not isinstance(self.claim_authority, ClaimModeAuthority) or self.aggregator is None:
                    return None
            elif request is not None or self.claim_authority is not None:
                return None
            row = conn.execute("""
                SELECT j.plan_id,jv.job_version,pv.lifecycle_version,pv.aggregate_input_version,
                       jv.pending_reason,j.attempts,d.deadline_at,jv.recovery_record_id,j.approved,
                       (j.depends_on='' OR EXISTS (
                           SELECT 1 FROM jobs parent WHERE parent.id=j.depends_on
                             AND parent.plan_id=j.plan_id AND parent.status='done'
                       )) AS dependency_ready
                FROM jobs j
                JOIN plans p ON p.id=j.plan_id
                JOIN r4_job_versions jv ON jv.job_id=j.id
                JOIN r4_plan_versions pv ON pv.plan_id=p.id
                JOIN r4_plan_definitions d ON d.plan_id=p.id
                WHERE j.id=? AND j.status='pending' AND jv.is_required=1
                  AND p.status IN ('pending','running','waiting')
            """, (job_id,)).fetchone()
            if row is None:
                return None
            plan_id, job_version, life, aggregate, pending_reason, attempts, deadline, record, approved, dependency = row
            if any(type(v) is not int or not 0 <= v < (1 << 63) - 1 for v in (job_version, life, aggregate)):
                return None
            previous = ApprovalBinding(plan_id, job_id, job_version, life, aggregate)
            last = conn.execute("""
                SELECT generation,settled_at,execution_id FROM r4_worker_executions WHERE job_id=?
                ORDER BY generation DESC LIMIT 1
            """, (job_id,)).fetchone()
            if strict:
                mode_fields = self.claim_authority.decide(
                    conn, request, previous, pending_reason, record, attempts, approved, last,
                )
                if mode_fields is None:
                    return None
            else:
                # Pre-cutover compatibility, unavailable once modes are installed.
                if approved != 1 or not dependency:
                    return None
                if pending_reason == "manually_recovered":
                    _audit(conn, previous, "claim_rejected_wrong_mode", {"mode": "ordinary_r4"})
                    return None
                if pending_reason not in (None, "") or type(attempts) is not int or attempts < 0:
                    return None
            if not dependency or (last is not None and last[1] is None):
                return None
            if (not _deadline_current(conn, deadline) or self.allow_claim(conn, previous) is not True
                    or not _deadline_current(conn, deadline)):
                return None
            generation = 1 if last is None else last[0] + 1
            if not 0 < generation <= (1 << 63) - 1:
                return None
            ticket = ExecutionTicket(ApprovalBinding(plan_id, job_id, job_version + 1, life, aggregate + 1),
                                     uuid4().hex, generation)
            if conn.execute(f"""
                UPDATE jobs SET status='running',updated_at={_NOW}
                WHERE id=? AND plan_id=? AND status='pending' AND approved=? AND attempts=?
            """, (job_id, plan_id, approved, attempts)).rowcount != 1:
                raise RuntimeError("R4 claim lost Job CAS")
            if conn.execute("""
                UPDATE r4_job_versions SET job_version=job_version+1
                WHERE job_id=? AND job_version=? AND is_required=1
            """, (job_id, job_version)).rowcount != 1:
                raise RuntimeError("R4 claim lost Job version CAS")
            if conn.execute("""
                UPDATE r4_plan_versions SET aggregate_input_version=aggregate_input_version+1
                WHERE plan_id=? AND lifecycle_version=? AND aggregate_input_version=?
            """, (plan_id, life, aggregate)).rowcount != 1:
                raise RuntimeError("R4 claim lost Plan version CAS")
            conn.execute(f"""
                INSERT INTO r4_worker_executions(job_id,generation,execution_id,plan_id,job_version,
                    lifecycle_version,aggregate_input_version,claimed_at) VALUES (?,?,?,?,?,?,?,{_NOW})
            """, (job_id, generation, ticket.execution_id, plan_id, job_version + 1, life, aggregate + 1))
            _audit(conn, previous, "r4_execution_claimed",
                   {"execution_id": ticket.execution_id, "generation": ticket.generation})
            if strict:
                append_claim(conn, request, ticket, mode_fields, attempts)
            if self.aggregator is not None:
                request = AggregateRequest(plan_id, life, aggregate + 1, "worker_claim", ticket.execution_id)
                if self.aggregator.apply(conn, request) is None:
                    raise RuntimeError("R4 claim aggregation could not be verified")
            return ticket

    def record_dispatch_intent(self, conn: sqlite3.Connection, ticket: ExecutionTicket) -> sqlite3.Row | None:
        """Commit a one-shot intent. A missing result is not proof of no effect."""
        if conn.in_transaction:
            raise ValueError("dispatch intent owns its transaction")
        b = ticket.binding
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            if not claim_dispatch_allowed(conn, ticket.execution_id):
                return None
            row = conn.execute("""
                SELECT j.*,d.deadline_at AS r4_deadline_at FROM r4_worker_executions x
                JOIN jobs j ON j.id=x.job_id AND j.plan_id=x.plan_id AND j.status='running' AND (j.approved=1 OR ?=1)
                JOIN plans p ON p.id=j.plan_id AND p.status IN ('pending','running','waiting')
                JOIN r4_job_versions jv ON jv.job_id=j.id AND jv.job_version=x.job_version AND jv.is_required=1
                JOIN r4_plan_versions pv ON pv.plan_id=p.id AND pv.lifecycle_version=x.lifecycle_version
                    AND pv.aggregate_input_version=x.aggregate_input_version
                JOIN r4_plan_definitions d ON d.plan_id=p.id
                WHERE x.job_id=? AND x.execution_id=? AND x.generation=? AND x.plan_id=?
                  AND x.job_version=? AND x.lifecycle_version=? AND x.aggregate_input_version=?
                  AND x.dispatch_intent_at IS NULL AND x.settled_at IS NULL
                  AND NOT EXISTS (SELECT 1 FROM r4_worker_executions n
                                  WHERE n.job_id=x.job_id AND n.generation>x.generation)
            """, (int(claimed_recovery(conn, ticket.execution_id)), b.job_id, ticket.execution_id, ticket.generation, b.plan_id, b.job_version,
                  b.lifecycle_version, b.aggregate_input_version)).fetchone()
            if (row is None or not _deadline_current(conn, row["r4_deadline_at"])
                    or self.allow_dispatch(conn, ticket) is not True
                    or not _deadline_current(conn, row["r4_deadline_at"])):
                return None
            changed = conn.execute(f"""
                UPDATE r4_worker_executions SET dispatch_intent_at={_NOW}
                WHERE execution_id=? AND dispatch_intent_at IS NULL AND settled_at IS NULL
            """, (ticket.execution_id,)).rowcount
            if changed != 1:
                raise RuntimeError("R4 dispatch lost intent CAS")
            _audit(conn, b, "r4_execution_dispatch_intent",
                   {"execution_id": ticket.execution_id, "generation": ticket.generation})
            return row
