"""Opt-in R4 expiry-candidate coordination, never stops an actual Worker."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
import json
import sqlite3
from uuid import uuid4

from pai.r4_plan_aggregation import read_committed_completion
from pai.r4_plan_contract import ORDINARY_PLAN_STATES, parse_utc_ms
from pai.r4_plan_definition import decode_registered_graph

_NOW = "strftime('%Y-%m-%dT%H:%M:%fZ','now')"
_REVIEW_AFTER = timedelta(minutes=5)


@dataclass(frozen=True)
class CandidateLease:
    candidate_id: int
    token: str


@dataclass(frozen=True)
class ExpiryReviewScan:
    examined: int
    escalated: int
    next_cursor: int | None


def prepare_plan_expiry_schema(conn: sqlite3.Connection) -> None:
    if conn.in_transaction or conn.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
        raise ValueError("expiry setup needs foreign keys and no active transaction")
    conn.execute("SELECT candidate_id FROM r4_plan_expiry_candidates LIMIT 0")
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("""CREATE TABLE IF NOT EXISTS r4_plan_expiry_leases (
            candidate_id INTEGER PRIMARY KEY REFERENCES r4_plan_expiry_candidates(candidate_id),
            token TEXT NOT NULL UNIQUE, lease_until TEXT NOT NULL
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS r4_plan_expiry_intents (
            candidate_id INTEGER PRIMARY KEY REFERENCES r4_plan_expiry_candidates(candidate_id),
            plan_id TEXT NOT NULL, cancelling_lifecycle_version INTEGER NOT NULL,
            aggregate_input_version INTEGER NOT NULL,
            reason TEXT NOT NULL CHECK(reason='deadline_expired'), created_at TEXT NOT NULL,
            UNIQUE(plan_id,cancelling_lifecycle_version)
        )""")
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def _clock(conn: sqlite3.Connection) -> tuple[str, datetime]:
    text = conn.execute(f"SELECT {_NOW}").fetchone()[0]
    now = parse_utc_ms(text)
    if now is None:
        raise RuntimeError("invalid database clock")
    return text, now


def _utc(time: datetime) -> str:
    return time.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _candidate(conn: sqlite3.Connection, candidate_id: int) -> tuple | None:
    row = conn.execute("""
        SELECT c.candidate_id,c.plan_id,c.lifecycle_version,c.aggregate_input_version,c.status,
               c.attempts,c.next_attempt_at,c.detected_at,l.token,l.lease_until
        FROM r4_plan_expiry_candidates c
        LEFT JOIN r4_plan_expiry_leases l ON l.candidate_id=c.candidate_id
        WHERE c.candidate_id=?
    """, (candidate_id,)).fetchone()
    return tuple(row) if row is not None else None


def _audit(conn, row, now_text, kind, reason):
    conn.execute("""
        INSERT INTO r4_plan_aggregation_events(plan_id,lifecycle_version,aggregate_input_version,kind,
            trigger,request_id,at,payload)
        VALUES (?,?,?,?,?,?,?,?)
        ON CONFLICT(plan_id,lifecycle_version,aggregate_input_version,kind,request_id) DO NOTHING
    """, (row[1], row[2], row[3], kind, "expiry_coordinator", f"expiry:{row[0]}",
          now_text, json.dumps({"candidate_id": row[0], "reason": reason})))


def _close(conn, row, state, now_text, reason):
    consumed_at = now_text if state == "consumed" else None
    if conn.execute("""
        UPDATE r4_plan_expiry_candidates SET status=?,updated_at=?,consumed_at=?,last_error_code=?
        WHERE candidate_id=? AND status=?
    """, (state, now_text, consumed_at, None if state == "consumed" else reason, row[0], row[4])).rowcount != 1:
        raise RuntimeError("R4 expiry lost candidate CAS")
    conn.execute("DELETE FROM r4_plan_expiry_leases WHERE candidate_id=?", (row[0],))
    _audit(conn, row, now_text, f"expiry_{state}", reason)
    return state


def _overdue(row: tuple, now: datetime) -> str | None:
    detected = parse_utc_ms(row[7])
    if detected is None or detected > now:
        return "invalid_detected_at"
    return "expiry_review_timeout" if now - detected >= _REVIEW_AFTER else None


@dataclass(frozen=True)
class PlanExpiryCoordinator:
    """Lease and retry limits must be set explicitly by the caller."""

    lease_seconds: int
    max_attempts: int

    def __post_init__(self):
        if (type(self.lease_seconds) is not int or not 1 <= self.lease_seconds <= 3600
                or type(self.max_attempts) is not int or not 1 <= self.max_attempts <= 1000):
            raise ValueError("invalid explicitly configured expiry limits")

    def claim(self, conn: sqlite3.Connection, candidate_id: int) -> CandidateLease | None:
        if conn.in_transaction:
            raise ValueError("expiry claim owns its transaction")
        if type(candidate_id) is not int or candidate_id < 1:
            return None
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            row = _candidate(conn, candidate_id)
            if row is None or row[4] not in ("pending", "processing"):
                return None
            now_text, now = _clock(conn)
            reason = _overdue(row, now)
            if reason is not None:
                _close(conn, row, "needs_manual_review", now_text, reason)
                return None
            due = parse_utc_ms(row[6])
            if row[6] is not None and due is None:
                _close(conn, row, "needs_manual_review", now_text, "invalid_next_attempt_at")
                return None
            if due is not None and due > now:
                return None
            recovering = row[4] == "processing"
            if recovering:
                live_until = parse_utc_ms(row[9])
                if not row[8] or live_until is None:
                    _close(conn, row, "needs_manual_review", now_text, "missing_or_invalid_lease")
                    return None
                if live_until > now:
                    return None
            elif row[8] is not None:
                _close(conn, row, "needs_manual_review", now_text, "unexpected_lease_on_pending")
                return None
            attempts = row[5]
            if type(attempts) is not int or attempts < 0 or attempts >= self.max_attempts:
                _close(conn, row, "needs_manual_review", now_text, "expiry_attempts_exhausted")
                return None
            token = uuid4().hex
            expires = min(now + timedelta(seconds=self.lease_seconds), parse_utc_ms(row[7]) + _REVIEW_AFTER)
            if conn.execute("""
                UPDATE r4_plan_expiry_candidates SET status='processing',attempts=attempts+1,
                    claimed_at=?,updated_at=?,last_error_code=?
                WHERE candidate_id=? AND status=? AND attempts=?
            """, (now_text, now_text, "lease_expired" if recovering else None,
                  candidate_id, row[4], attempts)).rowcount != 1:
                raise RuntimeError("R4 expiry lost claim CAS")
            conn.execute("""
                INSERT INTO r4_plan_expiry_leases(candidate_id,token,lease_until) VALUES (?,?,?)
                ON CONFLICT(candidate_id) DO UPDATE SET token=excluded.token,lease_until=excluded.lease_until
            """, (candidate_id, token, _utc(expires)))
            return CandidateLease(candidate_id, token)

    def process(self, conn: sqlite3.Connection, lease: CandidateLease) -> str | None:
        """Re-read evidence and, at most, enter cancelling with a durable stop intent."""
        if conn.in_transaction:
            raise ValueError("expiry processing owns its transaction")
        if not isinstance(lease, CandidateLease) or not lease.token:
            return None
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            row = _candidate(conn, lease.candidate_id)
            if row is None or row[4] != "processing" or row[8] != lease.token:
                return None
            now_text, now = _clock(conn)
            reason = _overdue(row, now)
            if reason is not None:
                return _close(conn, row, "needs_manual_review", now_text, reason)
            until = parse_utc_ms(row[9])
            if until is None or until <= now:
                return None
            plan = conn.execute("""
                SELECT p.status,v.lifecycle_version,v.aggregate_input_version,d.deadline_at,d.graph_json
                  FROM plans p JOIN r4_plan_versions v ON v.plan_id=p.id
                  JOIN r4_plan_definitions d ON d.plan_id=p.id WHERE p.id=?
            """, (row[1],)).fetchone()
            if plan is None:
                return _close(conn, row, "needs_manual_review", now_text, "plan_evidence_missing")
            status, life, aggregate, deadline, graph_json = plan
            if life != row[2] or status not in ORDINARY_PLAN_STATES:
                return _close(conn, row, "superseded", now_text, "plan_lifecycle_changed")
            if type(aggregate) is not int or aggregate < row[3]:
                return _close(conn, row, "needs_manual_review", now_text, "invalid_aggregate_version")
            end = parse_utc_ms(deadline)
            graph = decode_registered_graph(graph_json)
            jobs = conn.execute("""
                SELECT j.id,j.status,v.job_version,v.is_required FROM jobs j
                LEFT JOIN r4_job_versions v ON v.job_id=j.id WHERE j.plan_id=?
            """, (row[1],)).fetchall()
            if (end is None or graph is None or set(graph) != {j[0] for j in jobs}
                    or any(type(j[2]) is not int or j[2] < 0 or j[3] not in (0, 1) for j in jobs)):
                return _close(conn, row, "needs_manual_review", now_text, "incomplete_plan_evidence")
            required = [j for j in jobs if j[3] == 1]
            if not required:
                return _close(conn, row, "needs_manual_review", now_text, "required_jobs_missing")
            if any(j[1] != "done" for j in required):
                return _close(conn, row, "superseded", now_text, "required_completion_changed")
            late = {}
            for job_id, _, job_version, _ in required:
                evidence = read_committed_completion(conn, row[1], job_id, job_version)
                at = parse_utc_ms(evidence[1]) if evidence is not None else None
                if at is None or at > now:
                    return _close(conn, row, "needs_manual_review", now_text, "completion_unverified")
                if at > end:
                    late[evidence[0]] = (job_id, evidence[1])
            if not late:
                return _close(conn, row, "superseded", now_text, "completion_not_late")
            if type(life) is not int or not 0 <= life < (1 << 63) - 1:
                return _close(conn, row, "needs_manual_review", now_text, "invalid_lifecycle_version")
            if conn.execute("""
                UPDATE plans SET status='cancelling',updated_at=? WHERE id=? AND status=?
                AND EXISTS (SELECT 1 FROM r4_plan_versions v WHERE v.plan_id=plans.id
                            AND v.lifecycle_version=? AND v.aggregate_input_version=?)
            """, (now_text, row[1], status, life, aggregate)).rowcount != 1:
                raise RuntimeError("R4 expiry lost Plan CAS")
            if conn.execute("""
                UPDATE r4_plan_versions SET lifecycle_version=lifecycle_version+1
                WHERE plan_id=? AND lifecycle_version=? AND aggregate_input_version=?
            """, (row[1], life, aggregate)).rowcount != 1:
                raise RuntimeError("R4 expiry lost lifecycle CAS")
            conn.execute("""
                INSERT INTO r4_plan_expiry_intents(candidate_id,plan_id,cancelling_lifecycle_version,
                    aggregate_input_version,reason,created_at) VALUES (?,?,?,?,'deadline_expired',?)
            """, (row[0], row[1], life + 1, aggregate, now_text))
            conn.execute("""
                UPDATE r4_plan_expiry_candidates SET aggregate_input_version=?,deadline_at=?,completion_evidence_refs=?
                WHERE candidate_id=? AND status='processing'
            """, (aggregate, deadline, json.dumps(late, sort_keys=True), row[0]))
            return _close(conn, (*row[:3], aggregate, *row[4:]), "consumed", now_text, "deadline_expired")

    def scan_for_review(self, conn: sqlite3.Connection, *, after_id: int = 0, limit: int = 200) -> ExpiryReviewScan:
        """Bounded watchdog: produce a durable review diagnostic, not an external alert."""
        if (conn.in_transaction or type(limit) is not int or not 1 <= limit <= 1000
                or type(after_id) is not int or after_id < 0):
            raise ValueError("invalid watchdog transaction, cursor or page size")
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            now_text, now = _clock(conn)
            ids = [r[0] for r in conn.execute("""
                SELECT candidate_id FROM r4_plan_expiry_candidates
                WHERE status IN ('pending','processing') AND candidate_id>? ORDER BY candidate_id LIMIT ?
            """, (after_id, limit))]
            count = 0
            for candidate_id in ids:
                row = _candidate(conn, candidate_id)
                reason = _overdue(row, now)
                if reason is not None:
                    _close(conn, row, "needs_manual_review", now_text, reason)
                    count += 1
            return ExpiryReviewScan(len(ids), count, ids[-1] if len(ids) == limit else None)
