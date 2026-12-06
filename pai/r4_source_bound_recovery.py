"""Opt-in pairing of approval write and recovery consume against live sources.

The execution authority and authenticated approval resolver are supplied by the
application. Nothing in this module enables an entry point or starts a Worker.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
import sqlite3

from pai.r4_execution_evidence import ExecutionEvidenceVerifier, RecoveryEvidenceInputs
from pai.r4_plan_contract import parse_utc_ms
from pai.r4_prior_execution_reviews import ApprovalBinding
from pai.r4_recovery_approval import (
    ConfirmedRecoveryApproval, RecoverySourceStamp, ResolveConfirmedApproval,
    record_recovery_approval,
)
from pai.r4_recovery_evidence import read_recovery_evidence
from pai.r4_recovery_tx import RecoveryRequest
from pai.r4_sqlite_store import SqliteRecoveryStore, VerifiedRecovery
from pai.r4_web_approval import ApprovalIngress


def prepare_recovery_source_links(conn: sqlite3.Connection) -> None:
    """Explicit additive setup after evidence and manual-review schema."""
    if conn.in_transaction or conn.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
        raise ValueError("source links setup needs foreign keys and no active transaction")
    conn.execute("SELECT approval_id FROM r4_recovery_review_links LIMIT 0")
    conn.execute("""CREATE TABLE IF NOT EXISTS r4_recovery_source_links (
        approval_id TEXT PRIMARY KEY NOT NULL
            REFERENCES r4_recovery_review_links(approval_id) ON DELETE CASCADE,
        plan_definition_digest TEXT NOT NULL,
        policy_approval_id TEXT NOT NULL,
        execution_evidence_ref TEXT NOT NULL
    )""")


def _stamp(inputs: RecoveryEvidenceInputs) -> RecoverySourceStamp:
    return RecoverySourceStamp(
        inputs.attempt_policy.plan.definition_digest,
        inputs.attempt_policy.policy_approval_id,
        inputs.prior_execution.evidence_ref,
    )


@dataclass(frozen=True)
class SourceBoundRecovery:
    verifier: ExecutionEvidenceVerifier

    def _inputs(self, conn: sqlite3.Connection, binding: ApprovalBinding) -> RecoveryEvidenceInputs | None:
        inputs = self.verifier.read_recovery_inputs(conn, binding)
        if inputs is None:
            return None
        # While old writers coexist, their dependency pointer remains an
        # additional veto; it must never stand in for the complete R4 graph.
        row = conn.execute("""
            SELECT j.depends_on,p.status,p.plan_id FROM jobs j
            LEFT JOIN jobs p ON p.id=j.depends_on AND j.depends_on<>''
            WHERE j.id=? AND j.plan_id=?
        """, (binding.job_id, binding.plan_id)).fetchone()
        if row is None:
            return None
        dep, status, parent_plan = row
        if dep and (dep == binding.job_id or parent_plan != binding.plan_id or status != "done"):
            return None
        return inputs

    def record(
        self, conn: sqlite3.Connection, approval_id: str, resolve_confirmed: ResolveConfirmedApproval,
    ) -> bool:
        """Check sources in the same transaction as grant, stamp and audit."""

        def resolve(db: sqlite3.Connection, selected_id: str) -> ConfirmedRecoveryApproval | None:
            grant = resolve_confirmed(db, selected_id)
            if not isinstance(grant, ConfirmedRecoveryApproval):
                return None
            if any(parse_utc_ms(t) is None for t in (grant.approval_expires_at, grant.evidence_expires_at)):
                return None
            binding = ApprovalBinding(grant.plan_id, grant.job_id, grant.job_version,
                                      grant.lifecycle_version, grant.aggregate_input_version)
            inputs = self._inputs(db, binding)
            if (inputs is None or grant.prior_review_id != inputs.prior_execution.review_id
                    or grant.attempt_limit != inputs.attempt_policy.limit):
                return None
            return replace(
                grant, source_stamp=_stamp(inputs),
                approval_expires_at=min(grant.approval_expires_at, inputs.valid_until),
                evidence_expires_at=min(grant.evidence_expires_at, inputs.valid_until),
            )

        return record_recovery_approval(conn, approval_id, resolve)

    def _source_matches(self, conn: sqlite3.Connection, request: RecoveryRequest) -> bool:
        row = conn.execute("""
            SELECT e.job_version,e.lifecycle_version,e.aggregate_input_version,e.attempt_limit,
                   e.approval_expires_at,e.evidence_expires_at,l.review_id,
                   s.plan_definition_digest,s.policy_approval_id,s.execution_evidence_ref
              FROM r4_recovery_evidence e
              JOIN r4_recovery_review_links l ON l.approval_id=e.approval_id
              JOIN r4_recovery_source_links s ON s.approval_id=e.approval_id
             WHERE e.approval_id=? AND e.job_id=? AND e.plan_id=?
        """, (request.approval_id, request.job_id, request.plan_id)).fetchone()
        if row is None:
            return False
        binding = ApprovalBinding(request.plan_id, request.job_id, *row[:3])
        inputs = self._inputs(conn, binding)
        if (inputs is None or row[3] != inputs.attempt_policy.limit
                or max(row[4], row[5]) > inputs.valid_until
                or row[6] != inputs.prior_execution.review_id
                or RecoverySourceStamp(*row[7:]) != _stamp(inputs)):
            return False
        return True

    def read(self, conn: sqlite3.Connection, request: RecoveryRequest) -> VerifiedRecovery | None:
        """Recheck all sources in the consuming transaction, without a fallback."""
        return read_recovery_evidence(
            conn, request, require_prior_review=True, verify_source_binding=self._source_matches,
        )

    def bind_web_ingress(self, ingress: ApprovalIngress) -> ApprovalIngress:
        """Keep existing human gates and add the strict transactional writer."""
        return replace(ingress, write_approval=self.record)

    def recovery_store(self) -> SqliteRecoveryStore:
        return SqliteRecoveryStore(self.read)
