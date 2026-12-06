"""Durable execution attestations; never infer safety from a legacy Job event."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import re
import sqlite3
from typing import Callable

from pai.r4_execution_evidence import (
    ExecutionEvidenceVerifier, ExecutionReceipt, LatestExecution, ReadLatestExecution,
)
from pai.r4_plan_contract import parse_utc_ms
from pai.r4_prior_execution_reviews import ApprovalBinding

_NOW = "strftime('%Y-%m-%dT%H:%M:%fZ','now')"
_ID = re.compile(r"[A-Za-z0-9_.:~-]{1,128}")
_EXEC_ID = re.compile(r"[A-Za-z0-9_.~-]{1,40}")
_DIGEST = re.compile(r"[a-f0-9]{64}")


@dataclass(frozen=True)
class VerifiedExecutionEvent:
    """A control-plane resolver has verified issuer, event identity and evidence."""

    event_id: str
    kind: str
    execution: LatestExecution
    issuer_ref: str
    observed_at: str
    artifact_digest: str
    disposition: str | None = None
    valid_until: str | None = None


ResolveExecutionEvent = Callable[[sqlite3.Connection, str], VerifiedExecutionEvent | None]


def prepare_execution_ledger(conn: sqlite3.Connection) -> None:
    """Explicit additive schema; neither imports old logs nor starts a writer."""
    if conn.in_transaction:
        raise ValueError("execution ledger setup requires no active transaction")
    conn.execute("SELECT job_id,job_version FROM r4_job_versions LIMIT 0")
    conn.execute("SELECT plan_id,lifecycle_version FROM r4_plan_versions LIMIT 0")
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("""CREATE TABLE IF NOT EXISTS r4_execution_ledger (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            event_id TEXT NOT NULL UNIQUE,
            kind TEXT NOT NULL CHECK (kind IN ('observed','attested','revoked')),
            job_id TEXT NOT NULL, plan_id TEXT NOT NULL, job_version INTEGER NOT NULL,
            lifecycle_version INTEGER NOT NULL, aggregate_input_version INTEGER NOT NULL,
            execution_id TEXT NOT NULL, generation INTEGER NOT NULL,
            issuer_ref TEXT NOT NULL, observed_at TEXT NOT NULL, recorded_at TEXT NOT NULL,
            artifact_digest TEXT NOT NULL, disposition TEXT, valid_until TEXT
        )""")
        conn.execute("""CREATE UNIQUE INDEX IF NOT EXISTS r4_execution_generation
                     ON r4_execution_ledger(job_id,generation) WHERE kind='observed'""")
        conn.execute("""CREATE UNIQUE INDEX IF NOT EXISTS r4_execution_id
                     ON r4_execution_ledger(execution_id) WHERE kind='observed'""")
        conn.execute("""CREATE INDEX IF NOT EXISTS r4_execution_event_order
                     ON r4_execution_ledger(job_id,generation,seq)""")
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def _is_id(value: object, pattern: re.Pattern = _ID) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _is_version(value: object) -> bool:
    return type(value) is int and 0 <= value <= (1 << 63) - 1


def _current_binding(conn: sqlite3.Connection, binding: ApprovalBinding) -> bool:
    return conn.execute("""
        SELECT 1 FROM jobs j
        JOIN plans p ON p.id=j.plan_id
        JOIN r4_job_versions jv ON jv.job_id=j.id
        JOIN r4_plan_versions pv ON pv.plan_id=p.id
        WHERE j.id=? AND p.id=? AND jv.job_version=? AND pv.lifecycle_version=?
          AND pv.aggregate_input_version=? AND jv.is_required=1
          AND j.status='failed' AND p.status='failed'
    """, (binding.job_id, binding.plan_id, binding.job_version,
          binding.lifecycle_version, binding.aggregate_input_version)).fetchone() is not None


def _head(conn: sqlite3.Connection, job_id: str) -> LatestExecution | None:
    row = conn.execute("""
        SELECT plan_id,job_id,job_version,lifecycle_version,aggregate_input_version,execution_id,generation
          FROM r4_execution_ledger WHERE job_id=? AND kind='observed'
         ORDER BY generation DESC LIMIT 1
    """, (job_id,)).fetchone()
    return LatestExecution(ApprovalBinding(*row[:5]), row[5], row[6]) if row is not None else None


def _event(conn: sqlite3.Connection, execution: LatestExecution) -> tuple | None:
    return conn.execute("""
        SELECT kind,event_id,issuer_ref,observed_at,artifact_digest,disposition,valid_until
          FROM r4_execution_ledger WHERE job_id=? AND execution_id=? AND generation=?
         ORDER BY seq DESC LIMIT 1
    """, (execution.binding.job_id, execution.execution_id, execution.generation)).fetchone()


def _valid(event: VerifiedExecutionEvent, event_id: str, now_text: str) -> bool:
    head = event.execution
    if not isinstance(head, LatestExecution) or not isinstance(head.binding, ApprovalBinding):
        return False
    binding = head.binding
    observed, now = parse_utc_ms(event.observed_at), parse_utc_ms(now_text)
    if (event.event_id != event_id or observed is None or now is None or observed > now
            or not all(_is_id(v) for v in (binding.job_id, binding.plan_id, event.issuer_ref))
            or not _is_id(head.execution_id, _EXEC_ID) or not _is_id(event.artifact_digest, _DIGEST)
            or not all(_is_version(v) for v in (head.generation, binding.job_version,
                                               binding.lifecycle_version, binding.aggregate_input_version))):
        return False
    if event.kind == "attested":
        expiry = parse_utc_ms(event.valid_until)
        return (event.disposition in ("not_dispatched", "effects_cleared", "unsafe", "unknown")
                and expiry is not None and now < expiry)
    return event.kind in ("observed", "revoked") and event.disposition is None and event.valid_until is None


def append_verified_execution_event(
    conn: sqlite3.Connection, event_id: str, resolve: ResolveExecutionEvent,
) -> bool:
    """Append via a trusted read-only resolver in the same DB transaction.

    The resolver must verify the real execution owner's scope and artifact
    contents, not create an authorization from an HTTP field or a legacy log.
    This records evidence for a failed R4 Job; it neither executes nor recovers.
    A new generation invalidates the old one before a new receipt exists.
    """
    if conn.in_transaction:
        raise ValueError("execution event append owns its transaction")
    if not _is_id(event_id):
        return False
    conn.execute("BEGIN IMMEDIATE")
    try:
        if conn.execute("SELECT 1 FROM r4_execution_ledger WHERE event_id=?", (event_id,)).fetchone():
            conn.execute("ROLLBACK")
            return False
        event = resolve(conn, event_id)
        now = conn.execute(f"SELECT {_NOW}").fetchone()[0]
        if not isinstance(event, VerifiedExecutionEvent) or not _valid(event, event_id, now):
            conn.execute("ROLLBACK")
            return False
        execution = event.execution
        binding = execution.binding
        if not _current_binding(conn, binding):
            conn.execute("ROLLBACK")
            return False
        prior = _head(conn, binding.job_id)
        if event.kind == "observed":
            if ((prior is not None and execution.generation <= prior.generation)
                    or conn.execute("SELECT 1 FROM r4_execution_ledger WHERE execution_id=?",
                                    (execution.execution_id,)).fetchone() is not None):
                conn.execute("ROLLBACK")
                return False
        else:
            last = _event(conn, execution) if prior == execution else None
            # A delayed attestation cannot overwrite newer knowledge. A
            # verified revocation applies to the whole generation, even if
            # delivered late, and is terminal.
            stale_attestation = (
                last is not None and event.kind == "attested" and (
                    event.observed_at < last[3] or (last[0] != "observed" and event.observed_at == last[3])
                )
            )
            if last is None or last[0] == "revoked" or stale_attestation:
                conn.execute("ROLLBACK")
                return False
        conn.execute("""
            INSERT INTO r4_execution_ledger(
                event_id,kind,job_id,plan_id,job_version,lifecycle_version,aggregate_input_version,
                execution_id,generation,issuer_ref,observed_at,recorded_at,artifact_digest,disposition,valid_until
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """, (event_id, event.kind, binding.job_id, binding.plan_id, binding.job_version,
              binding.lifecycle_version, binding.aggregate_input_version, execution.execution_id,
              execution.generation, event.issuer_ref, event.observed_at, now, event.artifact_digest,
              event.disposition, event.valid_until))
        conn.execute("COMMIT")
        return True
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def build_ledger_verifier(read_authoritative_head: ReadLatestExecution) -> ExecutionEvidenceVerifier:
    """Require a live, transaction-consistent head; the ledger alone is not freshness.

    The caller must supply the execution store's current head, returning None
    if the store is unavailable or freshness cannot be proven. Pointing it
    back to this ledger would not independently establish that fact.
    """
    def current(conn: sqlite3.Connection, binding: ApprovalBinding) -> LatestExecution | None:
        if not conn.in_transaction:
            raise ValueError("execution readers require the approval or recovery transaction")
        head = _head(conn, binding.job_id)
        if (head is None or head.binding != binding or not _current_binding(conn, binding)
                or read_authoritative_head(conn, binding) != head):
            return None
        return head

    def read_receipt(conn: sqlite3.Connection, head: LatestExecution) -> ExecutionReceipt | None:
        if current(conn, head.binding) != head:
            return None
        row = _event(conn, head)
        if row is None or row[0] != "attested":
            return None
        _, event_id, issuer, at, artifact, disposition, valid_until = row
        canonical = json.dumps(
            [head.binding.plan_id, head.binding.job_id, head.binding.job_version,
             head.binding.lifecycle_version, head.binding.aggregate_input_version,
             head.execution_id, head.generation, event_id, issuer, at, artifact, disposition, valid_until],
            separators=(",", ":"),
        )
        digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        return ExecutionReceipt(head, digest, disposition, at, valid_until)

    return ExecutionEvidenceVerifier(current, read_receipt)
