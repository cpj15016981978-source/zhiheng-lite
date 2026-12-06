"""Compose version-bound recovery proof with facts in the real jobs.db.

The legacy dependency pointer and approval bit cannot prove the complete R4
graph, deadline or side-effect disposition. A trusted read-only provider must
supply the missing proof; it must not accept it from an HTTP request.
"""
from __future__ import annotations

from dataclasses import dataclass
import sqlite3
from typing import Callable

from pai.r4_plan_contract import parse_utc_ms
from pai.r4_web_approval import ApprovalBinding, RecoveryAssessment


@dataclass(frozen=True)
class VersionedRecoveryProof:
    """Authoritative gate results for the exact candidate the operator saw."""

    binding: ApprovalBinding
    plan_deadline_at: str
    approval_expires_at: str
    evidence_expires_at: str
    dependency_graph_verified: bool
    prior_execution_safe: bool
    attempt_limit: int


ReadVersionedProof = Callable[
    [sqlite3.Connection, ApprovalBinding, str], VersionedRecoveryProof | None
]


@dataclass(frozen=True)
class RecoveryReadiness:
    """An opt-in ApprovalIngress assessor; this does not authenticate an operator."""

    read_verified_proof: ReadVersionedProof

    def __call__(
        self, conn: sqlite3.Connection, binding: ApprovalBinding, db_now: str,
    ) -> RecoveryAssessment | None:
        if not conn.in_transaction:
            raise ValueError("recoverability must be checked in the approval transaction")
        row = conn.execute(
            """SELECT j.attempts, j.depends_on, parent.status, parent.plan_id
               FROM jobs AS j
               JOIN plans AS p ON p.id=j.plan_id
               JOIN r4_job_versions AS jv ON jv.job_id=j.id
               JOIN r4_plan_versions AS pv ON pv.plan_id=p.id
               LEFT JOIN jobs AS parent ON parent.id=j.depends_on AND j.depends_on<>''
               WHERE j.id=? AND p.id=?
                 AND j.status='failed' AND p.status='failed' AND jv.is_required=1
                 AND jv.job_version=? AND pv.lifecycle_version=? AND pv.aggregate_input_version=?""",
            (binding.job_id, binding.plan_id, binding.job_version,
             binding.lifecycle_version, binding.aggregate_input_version),
        ).fetchone()
        if row is None:
            return None
        attempts, dependency_id, dependency_status, dependency_plan_id = row
        if dependency_id and (
            dependency_id == binding.job_id
            or dependency_plan_id != binding.plan_id
            or dependency_status != "done"
        ):
            return None
        proof = self.read_verified_proof(conn, binding, db_now)
        if (
            not isinstance(proof, VersionedRecoveryProof)
            or proof.binding != binding
            or proof.dependency_graph_verified is not True
            or proof.prior_execution_safe is not True
            or type(proof.attempt_limit) is not int
            or type(attempts) is not int
            or not 0 <= attempts < proof.attempt_limit
        ):
            return None
        now = parse_utc_ms(db_now)
        bounds = (
            (parse_utc_ms(proof.plan_deadline_at), proof.plan_deadline_at),
            (parse_utc_ms(proof.approval_expires_at), proof.approval_expires_at),
            (parse_utc_ms(proof.evidence_expires_at), proof.evidence_expires_at),
        )
        if now is None or any(ts is None or ts <= now for ts, _ in bounds):
            return None
        # All strings passed the same canonical UTC parser: compare parsed
        # instants so the stored proof cannot outlive the Plan deadline.
        expiry = min(bounds, key=lambda item: item[0])[1]
        return RecoveryAssessment(
            approval_expires_at=proof.approval_expires_at,
            evidence_expires_at=expiry,
            dependency_ok=True,
            deadline_ok=True,
            prior_execution_safe=True,
            attempt_limit=proof.attempt_limit,
        )
