"""Authenticated, revocable SQLite evidence for the R4 expiry finalizer.

An explicitly configured verifier (not an HTTP body, local exit code or
ordinary Worker log) must establish the issuer and the asserted result.
This module does not stop, poll, or authorize a real Worker.
"""
from __future__ import annotations

from dataclasses import dataclass
import sqlite3
from typing import Callable

from pai.r4_expiry_finalization import (
    StopTarget, VerifiedStop, _DIGEST, _STOP_OUTCOMES, _match, _version, _write,
    finalize_expired_plan,
)
from pai.r4_plan_contract import parse_utc_ms
from pai.r4_plan_expiry import _clock


@dataclass(frozen=True)
class AuthorizedStopEvent:
    event_id: str
    target: StopTarget
    issuer_ref: str
    outcome: str
    artifact_digest: str
    observed_at: str
    valid_until: str | None


# Resolve the event through an independently authenticated authority. For
# stopped_effects_resolved, it must verify all instances stopped/fenced AND
# all outstanding effects reconciled. Revocation requires authority as well.
ResolveStopEvent = Callable[[sqlite3.Connection, str], AuthorizedStopEvent | None]


def prepare_expiry_evidence_schema(conn: sqlite3.Connection) -> None:
    with _write(conn):
        conn.execute("SELECT candidate_id FROM r4_plan_expiry_intents LIMIT 0")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS r4_expiry_stop_events (
                seq INTEGER PRIMARY KEY,
                event_id TEXT NOT NULL UNIQUE,
                candidate_id INTEGER NOT NULL REFERENCES r4_plan_expiry_intents(candidate_id),
                plan_id TEXT NOT NULL, job_id TEXT NOT NULL,
                lifecycle_version INTEGER NOT NULL, aggregate_input_version INTEGER NOT NULL,
                job_version INTEGER NOT NULL, job_status TEXT NOT NULL,
                execution_id TEXT, generation INTEGER,
                issuer_ref TEXT NOT NULL, artifact_digest TEXT NOT NULL,
                outcome TEXT NOT NULL CHECK(outcome IN ('not_dispatched','stopped_effects_resolved','revoked')),
                observed_at TEXT NOT NULL, valid_until TEXT, recorded_at TEXT NOT NULL
            )
        """)
        conn.execute("""CREATE INDEX IF NOT EXISTS r4_expiry_stop_event_head
            ON r4_expiry_stop_events(candidate_id,job_id,seq DESC)""")


def _target_values(t):
    return (t.candidate_id, t.plan_id, t.job_id, t.lifecycle_version, t.aggregate_input_version,
            t.job_version, t.status, t.execution_id, t.generation)


def _target_shape(t):
    return (isinstance(t, StopTarget)
            and all(_version(n) for n in (t.candidate_id, t.lifecycle_version,
                                          t.aggregate_input_version, t.job_version))
            and t.candidate_id > 0 and _match(t.plan_id) and _match(t.job_id)
            and t.status in ("pending", "waiting", "cancel_requested", "failed", "expired", "cancelled")
            and ((t.execution_id is None and t.generation is None)
                 or (_match(t.execution_id) and _version(t.generation) and t.generation > 0)))


def _current(conn, t):
    return conn.execute("""
        SELECT x.dispatch_intent_at,j.attempts,i.created_at
        FROM r4_plan_expiry_intents i
        JOIN r4_plan_expiry_candidates c ON c.candidate_id=i.candidate_id
          AND c.status='consumed' AND c.plan_id=i.plan_id AND c.consumed_at IS NOT NULL
          AND c.lifecycle_version+1=i.cancelling_lifecycle_version
          AND c.aggregate_input_version=i.aggregate_input_version
        JOIN plans p ON p.id=i.plan_id AND p.status='cancelling'
        JOIN r4_plan_versions pv ON pv.plan_id=p.id AND pv.lifecycle_version=i.cancelling_lifecycle_version
          AND pv.aggregate_input_version>=i.aggregate_input_version
        JOIN jobs j ON j.plan_id=p.id
        JOIN r4_job_versions jv ON jv.job_id=j.id
        LEFT JOIN r4_worker_executions x ON x.job_id=j.id AND NOT EXISTS (
            SELECT 1 FROM r4_worker_executions y WHERE y.job_id=j.id AND y.generation>x.generation
        )
        WHERE i.reason='deadline_expired' AND i.candidate_id=? AND p.id=? AND j.id=?
          AND pv.lifecycle_version=? AND pv.aggregate_input_version=? AND jv.job_version=? AND j.status=?
          AND x.execution_id IS ? AND x.generation IS ? AND (x.execution_id IS NULL OR x.plan_id=p.id)
    """, _target_values(t)).fetchone()


def _head(conn, t):
    return conn.execute("""
        SELECT candidate_id,plan_id,job_id,lifecycle_version,aggregate_input_version,
               job_version,job_status,execution_id,generation,outcome,issuer_ref,artifact_digest,
               observed_at,valid_until
          FROM r4_expiry_stop_events WHERE candidate_id=? AND job_id=? ORDER BY seq DESC LIMIT 1
    """, (t.candidate_id, t.job_id)).fetchone()


def _consistent_outcome(outcome, t, current):
    dispatch, attempts, _ = current
    if outcome == "stopped_effects_resolved":
        return t.execution_id is not None
    if outcome == "not_dispatched":
        return (dispatch is None and (t.execution_id is not None
                or (attempts == 0 and t.status in ("pending", "cancelled", "expired"))))
    return outcome == "revoked"


def append_expiry_stop_event(conn: sqlite3.Connection, event_id: str, verify: ResolveStopEvent) -> bool:
    """Authenticate an event and persist it only for the current cancellation."""
    if not _match(event_id):
        return False
    with _write(conn):
        if conn.execute("SELECT 1 FROM r4_expiry_stop_events WHERE event_id=?", (event_id,)).fetchone():
            return False
        e = verify(conn, event_id)
        if (not isinstance(e, AuthorizedStopEvent) or e.event_id != event_id or not _target_shape(e.target)
                or not _match(e.issuer_ref) or not _match(e.artifact_digest, _DIGEST)
                or not isinstance(e.outcome, str) or e.outcome not in _STOP_OUTCOMES | {"revoked"}):
            return False
        now_text, now = _clock(conn)
        seen, end = parse_utc_ms(e.observed_at), parse_utc_ms(e.valid_until)
        if (seen is None or seen > now
                or (e.outcome == "revoked" and e.valid_until is not None)
                or (e.outcome != "revoked" and (end is None or end <= now))):
            return False
        t = e.target
        current = _current(conn, t)
        if (current is None or (intent_at := parse_utc_ms(current[2])) is None
                or seen < intent_at or not _consistent_outcome(e.outcome, t, current)):
            return False
        head = _head(conn, t)
        if head is not None:
            last = parse_utc_ms(head[12])
            # If timestamp precision ties, withdrawal wins and a grant can
            # never supersede a withdrawal unless independently newer.
            if last is None or seen < last or (seen == last and e.outcome != "revoked"):
                return False
        conn.execute("""
            INSERT INTO r4_expiry_stop_events(event_id,candidate_id,plan_id,job_id,lifecycle_version,
                aggregate_input_version,job_version,job_status,execution_id,generation,issuer_ref,
                artifact_digest,outcome,observed_at,valid_until,recorded_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """, (event_id, *_target_values(t), e.issuer_ref, e.artifact_digest, e.outcome,
              e.observed_at, e.valid_until, now_text))
        return True


def read_expiry_stop_evidence(conn: sqlite3.Connection, target: StopTarget) -> VerifiedStop | None:
    """Resolve only the latest scoped event, under the finalizer's write fence."""
    if not conn.in_transaction:
        raise ValueError("expiry proof must be read inside the finalizer transaction")
    if not _target_shape(target):
        return None
    row = _head(conn, target)
    if row is None or tuple(row[:9]) != _target_values(target):
        return None
    outcome, issuer, digest, observed, until = row[9:]
    now = _clock(conn)[1]
    seen, end = parse_utc_ms(observed), parse_utc_ms(until)
    current = _current(conn, target)
    if (outcome not in _STOP_OUTCOMES or not _match(issuer) or not _match(digest, _DIGEST)
            or seen is None or seen > now or end is None or end <= now
            or current is None or (intent_at := parse_utc_ms(current[2])) is None
            or seen < intent_at or not _consistent_outcome(outcome, target, current)):
        return None
    return VerifiedStop(target, outcome, issuer, digest, until)


def finalize_expiry_from_evidence(conn: sqlite3.Connection, candidate_id: int) -> bool:
    """Opt-in closeout against authenticated, committed receipts only."""
    return finalize_expired_plan(conn, candidate_id, read_expiry_stop_evidence)
