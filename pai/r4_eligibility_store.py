"""Opt-in R4 eligibility snapshots, evaluator CAS, and Scheduler wake records."""
from __future__ import annotations

from dataclasses import dataclass
import json
import re
import sqlite3
from typing import Callable

from pai.r4_plan_aggregation import AggregateRequest, PendingQualification, PlanAggregator
from pai.r4_plan_contract import (
    ORDINARY_PLAN_STATES, EligibilityAuthority, EligibilitySnapshot, parse_utc_ms,
)
from pai.r4_prior_execution_reviews import ApprovalBinding

_NOW = "strftime('%Y-%m-%dT%H:%M:%fZ','now')"
_ID = re.compile(r"[A-Za-z0-9_.:~-]{1,128}")
_CAP = (1 << 63) - 1


@dataclass(frozen=True)
class EligibilityContext:
    """Current authority from the trusted evaluator's DB readers."""

    binding: ApprovalBinding
    context_version: int
    rule_version: int
    pending_reason: str | None
    next_attempt_at: str | None = None
    recovery_record_id: str | None = None


@dataclass(frozen=True)
class EvaluationDecision:
    passed: bool
    valid_until: str | None = None
    hold_reason: str | None = None
    next_recheck_at: str | None = None


@dataclass(frozen=True)
class ScanPage:
    examined: int
    stale: int
    new_wakes: int
    next_cursor: str | None


ReadEligibilityContext = Callable[[sqlite3.Connection, ApprovalBinding], EligibilityContext | None]
EvaluateEligibility = Callable[[sqlite3.Connection, EligibilityContext, str], EvaluationDecision | None]


def prepare_eligibility_schema(conn: sqlite3.Connection) -> None:
    if conn.in_transaction or conn.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
        raise ValueError("eligibility setup needs foreign keys and no active transaction")
    conn.execute("SELECT job_id FROM r4_job_versions LIMIT 0")
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("""CREATE TABLE IF NOT EXISTS r4_eligibility_snapshots (
            job_id TEXT PRIMARY KEY NOT NULL REFERENCES r4_job_versions(job_id) ON DELETE CASCADE,
            plan_id TEXT NOT NULL, job_version INTEGER NOT NULL, lifecycle_version INTEGER NOT NULL,
            aggregate_input_version INTEGER NOT NULL, context_version INTEGER NOT NULL, rule_version INTEGER NOT NULL,
            snapshot_version INTEGER NOT NULL CHECK(snapshot_version > 0),
            pending_reason TEXT, recovery_record_id TEXT, next_attempt_at TEXT, next_recheck_at TEXT,
            state TEXT NOT NULL CHECK(state IN ('valid','stale','recheck_due')),
            checked_at TEXT NOT NULL, valid_until TEXT, hold_reason TEXT
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS r4_eligibility_wakes (
            job_id TEXT NOT NULL, snapshot_version INTEGER NOT NULL, plan_id TEXT NOT NULL,
            reason TEXT NOT NULL, detected_at TEXT NOT NULL, acknowledged_at TEXT,
            PRIMARY KEY (job_id,snapshot_version)
        )""")
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def _version(value: object) -> bool:
    return type(value) is int and 0 <= value < _CAP


def _id(value: object) -> bool:
    return isinstance(value, str) and _ID.fullmatch(value) is not None


def _current(conn: sqlite3.Connection, job_id: str) -> tuple | None:
    row = conn.execute("""
        SELECT j.plan_id,jv.job_version,pv.lifecycle_version,pv.aggregate_input_version,
               jv.pending_reason,jv.recovery_record_id,p.status
        FROM jobs j JOIN plans p ON p.id=j.plan_id
        JOIN r4_plan_definitions d ON d.plan_id=p.id
        JOIN r4_job_versions jv ON jv.job_id=j.id
        JOIN r4_plan_versions pv ON pv.plan_id=p.id
        WHERE j.id=? AND j.status='pending' AND jv.is_required=1
    """, (job_id,)).fetchone()
    if row is None or row[6] not in ORDINARY_PLAN_STATES or not all(_version(v) for v in row[1:4]):
        return None
    return ApprovalBinding(row[0], job_id, *row[1:4]), row[4], row[5]


def _context_matches(context: EligibilityContext | None, current: tuple) -> bool:
    return (
        isinstance(context, EligibilityContext)
        and (context.binding, context.pending_reason, context.recovery_record_id) == current
        and _version(context.context_version) and _version(context.rule_version)
    )


def _hold(context: EligibilityContext, decision: EvaluationDecision, now) -> str | None:
    if context.pending_reason not in ("never_started", "retry_scheduled", "manually_recovered"):
        return "unknown_pending_reason"
    if context.pending_reason in ("retry_scheduled", "manually_recovered"):
        due = parse_utc_ms(context.next_attempt_at)
        if due is None:
            return "retry_schedule_incomplete" if context.pending_reason == "retry_scheduled" else "recovery_incomplete"
        if context.pending_reason == "manually_recovered" and not _id(context.recovery_record_id):
            return "recovery_incomplete"
        if due > now:
            return "not_due"
    if decision.passed is not True or decision.hold_reason is not None:
        return decision.hold_reason if _id(decision.hold_reason) else "eligibility_hold"
    expiry = parse_utc_ms(decision.valid_until)
    return None if expiry is not None and now < expiry else "snapshot_window_invalid"


@dataclass(frozen=True)
class EligibilityEvaluator:
    read_context: ReadEligibilityContext
    evaluate: EvaluateEligibility

    def read_pending(self, conn: sqlite3.Connection, binding: ApprovalBinding) -> PendingQualification | None:
        if not conn.in_transaction:
            raise ValueError("qualification requires the caller's transaction")
        current = _current(conn, binding.job_id)
        if current is None or current[0] != binding:
            return None
        context = self.read_context(conn, binding)
        if not _context_matches(context, current):
            return None
        row = conn.execute("""
            SELECT snapshot_version,context_version,rule_version,state,checked_at,valid_until,hold_reason
              FROM r4_eligibility_snapshots
             WHERE job_id=? AND plan_id=? AND job_version=? AND lifecycle_version=? AND aggregate_input_version=?
               AND pending_reason IS ? AND recovery_record_id IS ? AND next_attempt_at IS ?
        """, (binding.job_id, binding.plan_id, binding.job_version, binding.lifecycle_version,
              binding.aggregate_input_version, context.pending_reason, context.recovery_record_id,
              context.next_attempt_at)).fetchone()
        if row is None:
            return None
        snapshot = EligibilitySnapshot(binding.job_id, row[3], row[0], row[1], row[2], row[4], row[5], row[6])
        authority = EligibilityAuthority(
            binding.job_id, row[0], context.context_version, context.rule_version,
            conn.execute(f"SELECT {_NOW}").fetchone()[0],
        )
        return PendingQualification(binding, context.pending_reason, snapshot, authority,
                                    context.next_attempt_at, context.recovery_record_id)

    def recheck(self, conn: sqlite3.Connection, job_id: str, expected_snapshot_version: int) -> int | None:
        """Reload authoritative inputs; CAS the snapshot and project the Plan atomically."""
        if conn.in_transaction:
            raise ValueError("eligibility recheck owns its write transaction")
        if not _id(job_id) or not _version(expected_snapshot_version):
            return None
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            current = _current(conn, job_id)
            if current is None:
                return None
            binding = current[0]
            context = self.read_context(conn, binding)
            if not _context_matches(context, current):
                return None
            old = conn.execute("""
                SELECT snapshot_version,context_version,rule_version,plan_id,job_version,lifecycle_version,
                       aggregate_input_version,pending_reason,recovery_record_id,next_attempt_at
                FROM r4_eligibility_snapshots WHERE job_id=?
            """, (job_id,)).fetchone()
            if old is None:
                if expected_snapshot_version != 0:
                    return None
            else:
                changed_inputs = tuple(old[3:]) != (
                    binding.plan_id, binding.job_version, binding.lifecycle_version, binding.aggregate_input_version,
                    context.pending_reason, context.recovery_record_id, context.next_attempt_at,
                )
                if (old[0] != expected_snapshot_version or context.context_version < old[1]
                        or context.rule_version < old[2] or (changed_inputs and context.context_version == old[1])):
                    return None
            initial_now = conn.execute(f"SELECT {_NOW}").fetchone()[0]
            decision = self.evaluate(conn, context, initial_now)
            if not isinstance(decision, EvaluationDecision):
                return None
            # Readers are trusted/read-only and must not observe external state
            # that is not versioned in this same transaction.
            if self.read_context(conn, binding) != context or _current(conn, job_id) != current:
                return None
            now_text = conn.execute(f"SELECT {_NOW}").fetchone()[0]
            now = parse_utc_ms(now_text)
            if now is None:
                return None
            hold = _hold(context, decision, now)
            state = "valid" if hold is None else "recheck_due"
            valid_until = decision.valid_until if hold is None else None
            recheck_at = parse_utc_ms(decision.next_recheck_at)
            if recheck_at is not None and valid_until is not None and recheck_at > parse_utc_ms(valid_until):
                return None
            next_recheck = decision.next_recheck_at if recheck_at is not None else None
            new_version = expected_snapshot_version + 1
            values = (job_id, binding.plan_id, binding.job_version, binding.lifecycle_version,
                      binding.aggregate_input_version, context.context_version, context.rule_version, new_version,
                      context.pending_reason, context.recovery_record_id, context.next_attempt_at,
                      next_recheck, state, now_text, valid_until, hold)
            if conn.execute("""
                INSERT INTO r4_eligibility_snapshots VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(job_id) DO UPDATE SET plan_id=excluded.plan_id,job_version=excluded.job_version,
                    lifecycle_version=excluded.lifecycle_version,aggregate_input_version=excluded.aggregate_input_version,
                    context_version=excluded.context_version,rule_version=excluded.rule_version,
                    snapshot_version=excluded.snapshot_version,pending_reason=excluded.pending_reason,
                    recovery_record_id=excluded.recovery_record_id,next_attempt_at=excluded.next_attempt_at,
                    next_recheck_at=excluded.next_recheck_at,state=excluded.state,checked_at=excluded.checked_at,
                    valid_until=excluded.valid_until,hold_reason=excluded.hold_reason
                WHERE r4_eligibility_snapshots.snapshot_version=?
            """, (*values, expected_snapshot_version)).rowcount != 1:
                raise RuntimeError("R4 eligibility CAS lost")
            _event(conn, job_id, "r4_eligibility_rechecked", new_version, hold, now_text)
            conn.execute("""
                UPDATE r4_eligibility_wakes SET acknowledged_at=?
                WHERE job_id=? AND snapshot_version<? AND acknowledged_at IS NULL
            """, (now_text, job_id, new_version))
            outcome = PlanAggregator(self.read_pending).apply(
                conn, AggregateRequest(binding.plan_id, binding.lifecycle_version, binding.aggregate_input_version,
                                       "eligibility_evaluator", f"{job_id}:{new_version}"),
            )
            if outcome is None:
                raise RuntimeError("R4 recheck could not commit Plan aggregation")
            return new_version


def _event(conn: sqlite3.Connection, job_id: str, kind: str, version: int, reason: str | None, at: str) -> None:
    # Codes and versions only, no prompt or evidence body.
    conn.execute("INSERT INTO job_events(job_id,type,payload,at) VALUES (?,?,?,?)",
                 (job_id, kind, json.dumps({"snapshot_version": version, "reason": reason}), at))


def scan_eligibility(conn: sqlite3.Connection, *, after_job_id: str | None = None, limit: int = 200) -> ScanPage:
    """One bounded Scheduler page; parse times in Python, never authorize work."""
    if conn.in_transaction or type(limit) is not int or not 1 <= limit <= 1000:
        raise ValueError("scan requires its own transaction and a page size of 1..1000")
    if after_job_id is not None and not _id(after_job_id):
        raise ValueError("invalid scan cursor")
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        now_text = conn.execute(f"SELECT {_NOW}").fetchone()[0]
        now = parse_utc_ms(now_text)
        if now is None:
            raise RuntimeError("database clock is invalid")
        rows = conn.execute("""
            SELECT job_id,plan_id,snapshot_version,state,checked_at,valid_until,pending_reason,
                   next_attempt_at,next_recheck_at,hold_reason
              FROM r4_eligibility_snapshots
             WHERE state IN ('valid','recheck_due') AND job_id>?
             ORDER BY job_id LIMIT ?
        """, (after_job_id or "", limit)).fetchall()
        stale = wakes = 0
        for job, plan, version, state, checked, end, kind, next_attempt, next_recheck, hold in rows:
            checked_at, expiry = parse_utc_ms(checked), parse_utc_ms(end)
            reason = None
            if state == "valid" and (checked_at is None or expiry is None or not checked_at <= now < expiry):
                reason = "snapshot_expired_or_invalid"
                if conn.execute("""
                    UPDATE r4_eligibility_snapshots SET state='stale',hold_reason=?
                    WHERE job_id=? AND snapshot_version=? AND state='valid'
                """, (reason, job, version)).rowcount != 1:
                    raise RuntimeError("R4 snapshot scan lost CAS")
                _event(conn, job, "r4_eligibility_stale", version, reason, now_text)
                stale += 1
            else:
                retry, recheck = parse_utc_ms(next_attempt), parse_utc_ms(next_recheck)
                if recheck is not None and recheck <= now:
                    reason = "scheduled_recheck"
                elif (state == "recheck_due" and hold == "not_due"
                      and kind in ("retry_scheduled", "manually_recovered")
                      and retry is not None and retry <= now):
                    reason = "retry_due"
            if reason is not None:
                wakes += conn.execute("""
                    INSERT INTO r4_eligibility_wakes(job_id,snapshot_version,plan_id,reason,detected_at)
                    VALUES (?,?,?,?,?) ON CONFLICT(job_id,snapshot_version) DO NOTHING
                """, (job, version, plan, reason, now_text)).rowcount
        return ScanPage(len(rows), stale, wakes, rows[-1][0] if len(rows) == limit else None)
