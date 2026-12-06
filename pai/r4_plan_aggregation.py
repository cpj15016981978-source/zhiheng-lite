"""Opt-in R4 Plan aggregation inside the caller's jobs.db write transaction."""
from __future__ import annotations

from dataclasses import dataclass, replace
import json
import re
import sqlite3
from typing import Callable

from pai.r4_plan_contract import (
    ORDINARY_PLAN_STATES, EligibilityAuthority, EligibilitySnapshot,
    aggregate_required_jobs, parse_utc_ms, snapshot_allows_ready,
)
from pai.r4_plan_definition import decode_registered_graph
from pai.r4_prior_execution_reviews import ApprovalBinding

_NOW = "strftime('%Y-%m-%dT%H:%M:%fZ','now')"
_REF = re.compile(r"[A-Za-z0-9_.:~-]{1,180}")
_MAX_INT = (1 << 63) - 1
_PROTECTED = frozenset(("cancelling", "succeeded", "failed", "expired", "cancelled"))


@dataclass(frozen=True)
class AggregateRequest:
    plan_id: str
    lifecycle_version: int
    aggregate_input_version: int
    trigger: str
    request_id: str


@dataclass(frozen=True)
class PendingQualification:
    """Exact evidence read from persisted snapshot and current authorities.

    The reader must also resolve the referenced manual recovery record and
    its audit/approval when relevant; a caller's proposed flags are not facts.
    """

    binding: ApprovalBinding
    pending_reason: str
    snapshot: EligibilitySnapshot
    authority: EligibilityAuthority
    next_attempt_at: str | None = None
    recovery_record_id: str | None = None


ReadPendingQualification = Callable[[sqlite3.Connection, ApprovalBinding], PendingQualification | None]


@dataclass(frozen=True)
class AggregateOutcome:
    status: str
    disposition: str
    rule: str | None = None


def aggregation_enabled(conn: sqlite3.Connection) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='r4_plan_aggregation_events'",
    ).fetchone() is not None


def prepare_plan_aggregation_schema(conn: sqlite3.Connection) -> None:
    if conn.in_transaction or conn.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
        raise ValueError("aggregation setup needs foreign keys and no active transaction")
    conn.execute("SELECT plan_id FROM r4_plan_definitions LIMIT 0")
    conn.execute("SELECT execution_id FROM r4_worker_settlements LIMIT 0")
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("""CREATE TABLE IF NOT EXISTS r4_plan_aggregation_events (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            plan_id TEXT NOT NULL, lifecycle_version INTEGER NOT NULL, aggregate_input_version INTEGER NOT NULL,
            kind TEXT NOT NULL, trigger TEXT NOT NULL, request_id TEXT NOT NULL, at TEXT NOT NULL,
            payload TEXT NOT NULL,
            UNIQUE(plan_id,lifecycle_version,aggregate_input_version,kind,request_id)
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS r4_plan_expiry_candidates (
            candidate_id INTEGER PRIMARY KEY AUTOINCREMENT, plan_id TEXT NOT NULL,
            lifecycle_version INTEGER NOT NULL, aggregate_input_version INTEGER NOT NULL,
            deadline_at TEXT NOT NULL, detected_at TEXT NOT NULL, reason_code TEXT NOT NULL,
            completion_evidence_refs TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending'
                CHECK(status IN ('pending','processing','consumed','superseded','needs_manual_review')),
            attempts INTEGER NOT NULL DEFAULT 0, next_attempt_at TEXT, claimed_at TEXT,
            consumed_at TEXT, last_error_code TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
            UNIQUE(plan_id,lifecycle_version)
        )""")
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def _audit(conn: sqlite3.Connection, req: AggregateRequest, kind: str, now: str, **payload) -> None:
    conn.execute("""
        INSERT INTO r4_plan_aggregation_events(plan_id,lifecycle_version,aggregate_input_version,
            kind,trigger,request_id,at,payload) VALUES (?,?,?,?,?,?,?,?)
        ON CONFLICT(plan_id,lifecycle_version,aggregate_input_version,kind,request_id) DO NOTHING
    """, (req.plan_id, req.lifecycle_version, req.aggregate_input_version, kind,
          req.trigger, req.request_id, now, json.dumps(payload, sort_keys=True)))


def _ready(proof, binding, pending_reason, recovery_record_id, now_text, now) -> bool:
    if pending_reason not in ("never_started", "retry_scheduled", "manually_recovered"):
        return False
    if (not isinstance(proof, PendingQualification) or proof.binding != binding
            or proof.pending_reason != pending_reason or not isinstance(proof.authority, EligibilityAuthority)
            or not isinstance(proof.snapshot, EligibilitySnapshot) or proof.authority.job_id != binding.job_id):
        return False
    if pending_reason != "never_started":
        due = parse_utc_ms(proof.next_attempt_at)
        if due is None or due > now:
            return False
    if pending_reason == "manually_recovered" and (
        not recovery_record_id or proof.recovery_record_id != recovery_record_id
    ):
        return False
    checked = parse_utc_ms(proof.snapshot.checked_at)
    return checked is not None and checked <= now and snapshot_allows_ready(
        proof.snapshot, replace(proof.authority, db_now=now_text),
    )


def _pending_hold(proof, _binding, pending_reason, recovery_record_id) -> str:
    if pending_reason not in ("never_started", "retry_scheduled", "manually_recovered"):
        return "unknown_pending_reason"
    if pending_reason == "retry_scheduled" and (
        not isinstance(proof, PendingQualification) or parse_utc_ms(proof.next_attempt_at) is None
    ):
        return "retry_schedule_incomplete"
    if pending_reason == "manually_recovered" and (
        not isinstance(proof, PendingQualification) or not recovery_record_id
        or proof.recovery_record_id != recovery_record_id or parse_utc_ms(proof.next_attempt_at) is None
    ):
        return "recovery_incomplete"
    return "eligibility_hold"


def read_committed_completion(conn: sqlite3.Connection, plan_id: str, job_id: str, version: int):
    return conn.execute("""
        SELECT x.execution_id,s.settled_at FROM r4_worker_executions x
        JOIN r4_worker_settlements s ON s.execution_id=x.execution_id AND s.settled_at=x.settled_at
        WHERE x.job_id=? AND x.plan_id=? AND s.outcome='completed' AND s.settled_job_version=?
          AND NOT EXISTS (SELECT 1 FROM r4_worker_executions y
                          WHERE y.job_id=x.job_id AND y.generation>x.generation)
    """, (job_id, plan_id, version)).fetchone()


@dataclass(frozen=True)
class PlanAggregator:
    read_pending_qualification: ReadPendingQualification

    def apply(self, conn: sqlite3.Connection, req: AggregateRequest) -> AggregateOutcome | None:
        """Version-CAS projection; caller must rollback on a missing outcome."""
        if not conn.in_transaction:
            raise ValueError("Plan aggregation requires the caller's write transaction")
        if (not all(isinstance(v, str) and _REF.fullmatch(v) for v in (req.plan_id, req.trigger, req.request_id))
                or any(type(v) is not int or not 0 <= v < _MAX_INT
                       for v in (req.lifecycle_version, req.aggregate_input_version))):
            return None
        row = conn.execute("""
            SELECT p.status,d.deadline_at,d.graph_json
            FROM plans p JOIN r4_plan_versions v ON v.plan_id=p.id
            JOIN r4_plan_definitions d ON d.plan_id=p.id
            WHERE p.id=? AND v.lifecycle_version=? AND v.aggregate_input_version=?
        """, (req.plan_id, req.lifecycle_version, req.aggregate_input_version)).fetchone()
        if row is None:
            return None
        current, deadline, graph_json = row
        if current in _PROTECTED:
            now_text = conn.execute(f"SELECT {_NOW}").fetchone()[0]
            if parse_utc_ms(now_text) is None:
                return None
            _audit(conn, req, "aggregation_skipped_protected_state", now_text, status=current)
            return AggregateOutcome(current, "protected")
        if current not in ORDINARY_PLAN_STATES:
            return None
        # A deadline may be corrupt. Validate membership independently so it
        # can receive the correct all-D diagnostic, not a false expiry.
        graph = decode_registered_graph(graph_json)
        if graph is None:
            return None
        jobs = conn.execute("""
            SELECT j.id,j.status,v.job_version,v.is_required,v.pending_reason,v.recovery_record_id
            FROM jobs j LEFT JOIN r4_job_versions v ON v.job_id=j.id WHERE j.plan_id=?
        """, (req.plan_id,)).fetchall()
        if set(graph) != {j[0] for j in jobs} or any(
            type(j[2]) is not int or j[2] < 0 or j[3] not in (0, 1) for j in jobs
        ):
            return None
        required = [j for j in jobs if j[3] == 1]
        if not required:
            return None
        proofs = {}
        completions = {}
        for job_id, state, job_version, _, reason, recovery_record_id in required:
            if state == "pending":
                binding = ApprovalBinding(req.plan_id, job_id, job_version,
                                         req.lifecycle_version, req.aggregate_input_version)
                proofs[job_id] = (self.read_pending_qualification(conn, binding), binding, reason, recovery_record_id)
            elif state == "done":
                evidence = read_committed_completion(conn, req.plan_id, job_id, job_version)
                if evidence is not None:
                    completions[job_id] = tuple(evidence)
        now_text = conn.execute(f"SELECT {_NOW}").fetchone()[0]
        now = parse_utc_ms(now_text)
        if now is None:
            return None
        classes = {}
        holds = {}
        for job_id, state, *_ in required:
            classes[job_id] = (
                "D" if job_id in completions else
                "A" if state in ("running", "cancel_requested") else
                "X" if state in ("failed", "expired", "cancelled") else
                "R" if job_id in proofs and _ready(*proofs[job_id], now_text, now) else "W"
            )
            if classes[job_id] == "W" and state != "waiting":
                holds[job_id] = (
                    _pending_hold(*proofs[job_id]) if job_id in proofs else
                    "completion_unverified" if state == "done" else "unknown_job_state"
                )
        aggregate = aggregate_required_jobs(current, classes.values())
        target = aggregate.intermediate
        if aggregate.requires_deadline_check:
            end = parse_utc_ms(deadline)
            committed = {job: parse_utc_ms(row[1]) for job, row in completions.items()}
            if end is None or any(at is None or at > now for at in committed.values()):
                reason = ("deadline_missing" if deadline is None else "deadline_invalid") if end is None else "completion_time_invalid"
                _audit(conn, req, reason, now_text, status=current)
                return AggregateOutcome(current, reason, aggregate.rule)
            late = [job for job, at in committed.items() if at > end]
            if late:
                previous = conn.execute("""
                    SELECT completion_evidence_refs,status FROM r4_plan_expiry_candidates
                    WHERE plan_id=? AND lifecycle_version=?
                """, (req.plan_id, req.lifecycle_version)).fetchone()
                if previous is not None and previous[1] in ("consumed", "superseded"):
                    return AggregateOutcome(current, "expiry_candidate_closed", aggregate.rule)
                refs = json.loads(previous[0]) if previous is not None else {}
                refs.update({completions[job][0]: (job, completions[job][1]) for job in late})
                refs_json = json.dumps(refs, sort_keys=True)
                conn.execute("""
                    INSERT INTO r4_plan_expiry_candidates(plan_id,lifecycle_version,aggregate_input_version,
                        deadline_at,detected_at,reason_code,completion_evidence_refs,created_at,updated_at)
                    VALUES (?,?,?,?,?,'completion_late',?,?,?)
                    ON CONFLICT(plan_id,lifecycle_version) DO UPDATE SET
                      aggregate_input_version=excluded.aggregate_input_version,
                      deadline_at=excluded.deadline_at,completion_evidence_refs=excluded.completion_evidence_refs,
                      updated_at=excluded.updated_at
                    WHERE r4_plan_expiry_candidates.status NOT IN ('consumed','superseded')
                      AND excluded.aggregate_input_version>=r4_plan_expiry_candidates.aggregate_input_version
                """, (req.plan_id, req.lifecycle_version, req.aggregate_input_version,
                      deadline, now_text, refs_json, now_text, now_text))
                return AggregateOutcome(current, "expiry_candidate", aggregate.rule)
            if current == "pending":
                _audit(conn, req, "unreachable_pending_success", now_text, status=current)
                return AggregateOutcome(current, "unreachable_pending_success", aggregate.rule)
            target = "succeeded"
        if target == current:
            if holds:
                _audit(conn, req, "aggregation_holds", now_text, status=current, holds=holds)
            return AggregateOutcome(current, "unchanged", aggregate.rule)
        if conn.execute("""
            UPDATE plans SET status=?, updated_at=?
            WHERE id=? AND status=? AND EXISTS (
                SELECT 1 FROM r4_plan_versions v WHERE v.plan_id=plans.id
                AND v.lifecycle_version=? AND v.aggregate_input_version=?
            )
        """, (target, now_text, req.plan_id, current, req.lifecycle_version, req.aggregate_input_version)).rowcount != 1:
            raise RuntimeError("R4 Plan aggregation lost CAS")
        # Ordinary projection does not invalidate another running Job's ticket.
        # Entering a protected terminal state advances the lifecycle fence.
        if target in ("succeeded", "failed") and conn.execute("""
            UPDATE r4_plan_versions SET lifecycle_version=lifecycle_version+1
             WHERE plan_id=? AND lifecycle_version=? AND aggregate_input_version=?
        """, (req.plan_id, req.lifecycle_version, req.aggregate_input_version)).rowcount != 1:
            raise RuntimeError("R4 terminal aggregation lost lifecycle CAS")
        _audit(conn, req, "plan_aggregated", now_text, before=current, after=target,
               rule=aggregate.rule, job_classes=classes, holds=holds)
        return AggregateOutcome(target, "changed", aggregate.rule)
