"""Explicit cutover for the three pending-Job claim modes; disabled by default."""
from __future__ import annotations

from dataclasses import dataclass
import json
import re
import sqlite3
from typing import Callable

from pai.r4_plan_aggregation import PendingQualification, _ready
from pai.r4_plan_contract import parse_utc_ms
from pai.r4_prior_execution_reviews import ApprovalBinding
from pai.r4_recovery_evidence import evidence_window_is_current

_NOW = "strftime('%Y-%m-%dT%H:%M:%fZ','now')"
_MODE = {"never_started": "first_start", "retry_scheduled": "retry_start",
         "manually_recovered": "recovery_resume"}
_ID = re.compile(r"[A-Za-z0-9_.:~-]{1,128}")
_CAP = (1 << 63) - 1


@dataclass(frozen=True)
class ClaimRequest:
    mode: str
    request_id: str


@dataclass(frozen=True)
class RetryProof:
    binding: ApprovalBinding
    execution_id: str
    generation: int
    disposition: str


@dataclass(frozen=True)
class RecoveryClaimProof:
    binding: ApprovalBinding
    recovery_record_id: str
    approval_id: str
    failure_ref: str
    reason: str
    recovery_round: int
    execution_id: str
    generation: int
    disposition: str


class DenialAuditFailed(RuntimeError):
    def __init__(self, fields):
        super().__init__("R4 wrong-mode denial audit failed")
        self.fields = fields


def _id(v):
    return isinstance(v, str) and _ID.fullmatch(v) is not None


def claim_modes_enabled(conn):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='r4_claim_requests'").fetchone() is not None


def prepare_claim_modes_schema(conn):
    """Explicit database cutover: once enabled, unscoped claims are rejected."""
    if conn.in_transaction or conn.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
        raise ValueError("claim mode setup requires a fresh foreign-key connection")
    conn.execute("SELECT job_id FROM r4_job_versions LIMIT 0")
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS r4_claim_requests (
                request_id TEXT PRIMARY KEY, job_id TEXT NOT NULL, mode TEXT NOT NULL,
                disposition TEXT NOT NULL, execution_id TEXT UNIQUE, recorded_at TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS r4_claim_audit_incidents (
                request_id TEXT PRIMARY KEY, job_id TEXT NOT NULL, occurred_at TEXT NOT NULL,
                reason TEXT NOT NULL
            )
        """)
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def _write_denial(conn, fields):
    if conn.execute("""
        INSERT INTO r4_claim_requests(request_id,job_id,mode,disposition,recorded_at)
        VALUES (?,?,?,'wrong_mode',?) ON CONFLICT(request_id) DO NOTHING
    """, (fields["request_id"], fields["job_id"], fields["attempted_claim_mode"], fields["db_now"])).rowcount:
        conn.execute("INSERT INTO job_events(job_id,type,payload,at) VALUES (?,'claim_rejected_wrong_mode',?,?)",
                     (fields["job_id"], json.dumps(fields, sort_keys=True), fields["db_now"]))


@dataclass(frozen=True)
class ClaimModeAuthority:
    """Read established facts from trusted authorities, never request booleans.

    Retry and recovery readers must independently verify exact prior generation
    stopped, effects reconciled, current decision not withdrawn, and—for
    recovery—the reason, failure/incident reference and monotonic round.
    The budget reader must return the current authorized policy, not a default.
    """
    read_pending: Callable[[sqlite3.Connection, ApprovalBinding], PendingQualification | None]
    read_attempt_limit: Callable[[sqlite3.Connection, ApprovalBinding], int | None]
    read_retry: Callable[[sqlite3.Connection, ApprovalBinding], RetryProof | None]
    read_recovery: Callable[[sqlite3.Connection, ApprovalBinding], RecoveryClaimProof | None]
    notify_governance: Callable[[str, str, bool], None]
    audit_retries: int = 2

    def __post_init__(self):
        if (type(self.audit_retries) is not int or not 0 <= self.audit_retries <= 3
                or not all(callable(v) for v in (self.read_pending, self.read_attempt_limit,
                                                self.read_retry, self.read_recovery, self.notify_governance))):
            raise ValueError("trusted claim authorities and bounded audit retries required")

    def decide(self, conn, request, binding, reason, record, attempts, legacy_approved, last):
        if (not isinstance(request, ClaimRequest) or not isinstance(request.mode, str)
                or request.mode not in _MODE.values() or not _id(request.request_id)):
            return None
        if conn.execute("""
            SELECT request_id FROM r4_claim_requests WHERE request_id=?
            UNION ALL SELECT request_id FROM r4_claim_audit_incidents WHERE request_id=?
        """, (request.request_id, request.request_id)).fetchone() is not None:
            return None
        now_text = conn.execute(f"SELECT {_NOW}").fetchone()[0]
        now = parse_utc_ms(now_text)
        if now is None:
            return None
        if reason == "manually_recovered" and request.mode in ("first_start", "retry_start"):
            fields = {"job_id": binding.job_id, "attempted_claim_mode": request.mode,
                      "pending_reason": reason, "recovery_record_id": record, "db_now": now_text,
                      "request_id": request.request_id}
            try:
                _write_denial(conn, fields)
            except sqlite3.Error as e:
                raise DenialAuditFailed(fields) from e
            return None
        if (request.mode != _MODE.get(reason) or type(attempts) is not int or attempts < 0
                or (request.mode != "recovery_resume" and legacy_approved != 1)):
            return None
        proof = self.read_pending(conn, binding)
        budget = self.read_attempt_limit(conn, binding)
        if (type(budget) is not int or not attempts < budget <= _CAP
                or not _ready(proof, binding, reason, record, now_text, now)):
            return None
        if request.mode == "first_start":
            return {} if attempts == 0 and record is None and last is None else None
        if request.mode == "retry_start":
            prior = self.read_retry(conn, binding)
            if record is not None or not isinstance(prior, RetryProof) or not _prior_matches(prior, binding, last, now):
                return None
            return {"previous_execution_id": prior.execution_id}
        recovery = self.read_recovery(conn, binding)
        if (not isinstance(recovery, RecoveryClaimProof) or recovery.recovery_record_id != record
                or not _id(record) or not _id(recovery.approval_id) or not _id(recovery.failure_ref)
                or not isinstance(recovery.reason, str) or not recovery.reason.strip()
                or type(recovery.recovery_round) is not int or recovery.recovery_round < 1
                or not _prior_matches(recovery, binding, last, now)
                or not _recovery_matches(conn, recovery, attempts, now_text)):
            return None
        return {"recovery_record_id": record, "approval_id": recovery.approval_id,
                "recovery_round": recovery.recovery_round, "previous_execution_id": recovery.execution_id}

    def handle_audit_failure(self, conn, error: DenialAuditFailed):
        """Retry the original rejection audit only; never re-enter claim."""
        f = error.fields
        for _ in range(self.audit_retries):
            try:
                with conn:
                    conn.execute("BEGIN IMMEDIATE")
                    _write_denial(conn, f)
                return
            except sqlite3.Error:
                pass
        incident_written = False
        try:
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("""
                    INSERT INTO r4_claim_audit_incidents(request_id,job_id,occurred_at,reason)
                    VALUES (?,?,?,'wrong_mode_audit_failed') ON CONFLICT(request_id) DO NOTHING
                """, (f["request_id"], f["job_id"], f["db_now"]))
            incident_written = True
        except sqlite3.Error:
            pass
        self.notify_governance(f["job_id"], f["request_id"], incident_written)


def _prior_matches(proof, binding, last, now):
    return (last is not None and proof.binding == binding and _id(proof.execution_id)
            and type(proof.generation) is int and proof.generation > 0
            and (proof.generation, proof.execution_id) == (last[0], last[2])
            and (settled := parse_utc_ms(last[1])) is not None and settled <= now
            and proof.disposition in ("not_dispatched", "effects_cleared"))


def _recovery_matches(conn, proof, attempts, now):
    # Verify the committed authorization receipt plus its original audit;
    # the current authority supplies the structured recovery-specific facts.
    b = proof.binding
    row = conn.execute("""
        SELECT e.approved_by,e.approved_at,e.approval_expires_at,e.checked_at,e.evidence_expires_at,
               e.attempt_limit,r.request_id,e.job_version,e.lifecycle_version,e.aggregate_input_version,
               e.dependency_ok,e.deadline_ok,e.prior_execution_safe
        FROM r4_recovery_evidence e JOIN r4_recovery_receipts r ON r.recovery_record_id=e.recovery_record_id
        WHERE e.recovery_record_id=? AND e.approval_id=? AND e.job_id=? AND e.plan_id=? AND e.revoked_at IS NULL
    """, (proof.recovery_record_id, proof.approval_id, b.job_id, b.plan_id)).fetchone()
    return (row is not None and _id(row[0]) and evidence_window_is_current(*row[1:5], now)
            and type(row[5]) is int and attempts < row[5] and tuple(row[10:]) == (1, 1, 1)
            and all(type(v) is int and 0 <= v < _CAP for v in row[7:10])
            and (row[7] + 1, row[8] + 1) == (b.job_version, b.lifecycle_version)
            and row[9] < b.aggregate_input_version and conn.execute("""
                SELECT 1 FROM job_events WHERE job_id=? AND type='resumed_by_user'
                  AND CASE WHEN json_valid(payload) THEN
                    json_extract(payload,'$.recovery_record_id')=?
                    AND json_extract(payload,'$.approval_id')=?
                    AND json_extract(payload,'$.request_id')=?
                    AND json_extract(payload,'$.attempts')=? ELSE 0 END LIMIT 1
            """, (b.job_id, proof.recovery_record_id, proof.approval_id, row[6], attempts)).fetchone() is not None)


def append_claim(conn, request, ticket, fields, attempts):
    b = ticket.binding
    conn.execute(f"""
        INSERT INTO r4_claim_requests(request_id,job_id,mode,disposition,execution_id,recorded_at)
        VALUES (?,?,?,'claimed',?,{_NOW})
    """, (request.request_id,b.job_id,request.mode,ticket.execution_id))
    fields = {**fields, "request_id": request.request_id, "attempted_claim_mode": request.mode,
              "execution_id": ticket.execution_id, "claim_id": ticket.execution_id, "attempts": attempts}
    event = "recovery_resume_claimed" if request.mode == "recovery_resume" else request.mode + "_claimed"
    conn.execute(f"INSERT INTO job_events(job_id,type,payload,at) VALUES (?,?,?,{_NOW})",
                 (b.job_id, event, json.dumps(fields, sort_keys=True)))


def claim_dispatch_allowed(conn, execution_id):
    if not claim_modes_enabled(conn):
        return True
    return conn.execute("""
        SELECT 1 FROM r4_claim_requests WHERE execution_id=? AND disposition='claimed'
          AND mode IN ('first_start','retry_start','recovery_resume')
    """, (execution_id,)).fetchone() is not None


def claimed_recovery(conn, execution_id):
    return claim_modes_enabled(conn) and conn.execute("""
        SELECT 1 FROM r4_claim_requests WHERE execution_id=? AND mode='recovery_resume'
          AND disposition='claimed'
    """, (execution_id,)).fetchone() is not None
