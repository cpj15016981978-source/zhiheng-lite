"""Bridge one native human confirmation to a version-bound R4 approval.

All dependencies are supplied by trusted application startup; there is no
fallback actor, connection, readiness proof, or UI confirmation. The request
only names a Plan and a Job. This endpoint never runs recovery or claims work.
"""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from typing import Callable
import re
import sqlite3
import uuid

from pai.r4_recovery_approval import (
    ConfirmedRecoveryApproval, RECOVERY_APPROVAL_ACTION, record_recovery_approval,
)


API_PATH = "/api/coordinator/recovery/approve"
_ID = re.compile(r"[A-Za-z0-9_.:~-]{1,128}")


@dataclass(frozen=True)
class ApprovalBinding:
    plan_id: str
    job_id: str
    job_version: int
    lifecycle_version: int
    aggregate_input_version: int


@dataclass(frozen=True)
class RecoveryAssessment:
    """Current server-side readiness evidence; never deserialize from HTTP."""

    approval_expires_at: str
    evidence_expires_at: str
    dependency_ok: bool
    deadline_ok: bool
    prior_execution_safe: bool
    attempt_limit: int


@dataclass(frozen=True)
class ApprovalIngress:
    connect: Callable[[], sqlite3.Connection]
    authenticated_operator: Callable[[object], str | None]
    assess_recovery: Callable[[sqlite3.Connection, ApprovalBinding, str], RecoveryAssessment | None]

    def approve(
        self,
        payload: object,
        headers: object,
        confirm: Callable[[str, str], bool],
    ) -> tuple[int, dict]:
        """Return an HTTP status and response; native dialog holds no DB lock."""
        if not isinstance(payload, dict) or set(payload) != {"plan_id", "job_id"}:
            return 400, {"ok": False, "error": "只接受 plan_id 和 job_id"}
        plan_id, job_id = payload["plan_id"], payload["job_id"]
        if not all(isinstance(value, str) and _ID.fullmatch(value) for value in (plan_id, job_id)):
            return 400, {"ok": False, "error": "Plan 或 Job 标识无效"}
        actor = self.authenticated_operator(headers)
        if not isinstance(actor, str) or not actor.strip():
            return 403, {"ok": False, "error": "未核实恢复审批人的身份"}

        with closing(self.connect()) as conn:
            row = conn.execute(
                """SELECT jv.job_version,pv.lifecycle_version,pv.aggregate_input_version
                   FROM jobs AS j JOIN plans AS p ON p.id=j.plan_id
                   JOIN r4_job_versions AS jv ON jv.job_id=j.id
                   JOIN r4_plan_versions AS pv ON pv.plan_id=p.id
                   WHERE j.id=? AND p.id=? AND jv.is_required=1
                     AND j.status='failed' AND p.status='failed'""",
                (job_id, plan_id),
            ).fetchone()
        if row is None:
            return 409, {"ok": False, "error": "找不到待恢复的必要任务或版本记录"}
        binding = ApprovalBinding(plan_id, job_id, *row)
        detail = (
            f"只批准恢复证据，不启动任务。\nPlan: {plan_id}\nJob: {job_id}\n"
            f"版本（Job / Plan / 聚合输入）：{binding.job_version} / "
            f"{binding.lifecycle_version} / {binding.aggregate_input_version}"
        )
        if confirm("R4 单任务恢复审批", detail) is not True:
            return 403, {"ok": False, "error": "未收到原生确认"}

        approval_id = uuid.uuid4().hex
        recovery_record_id = uuid.uuid4().hex

        def resolve(conn: sqlite3.Connection, selected_id: str) -> ConfirmedRecoveryApproval | None:
            if selected_id != approval_id or self.authenticated_operator(headers) != actor:
                return None
            db_now = conn.execute("SELECT strftime('%Y-%m-%dT%H:%M:%fZ','now')").fetchone()[0]
            assessment = self.assess_recovery(conn, binding, db_now)
            if not isinstance(assessment, RecoveryAssessment):
                return None
            return ConfirmedRecoveryApproval(
                approval_id=selected_id, action=RECOVERY_APPROVAL_ACTION, approved_by=actor,
                job_id=binding.job_id, plan_id=binding.plan_id, recovery_record_id=recovery_record_id,
                job_version=binding.job_version, lifecycle_version=binding.lifecycle_version,
                aggregate_input_version=binding.aggregate_input_version, approved_at=db_now,
                approval_expires_at=assessment.approval_expires_at, checked_at=db_now,
                evidence_expires_at=assessment.evidence_expires_at, dependency_ok=assessment.dependency_ok,
                deadline_ok=assessment.deadline_ok, prior_execution_safe=assessment.prior_execution_safe,
                attempt_limit=assessment.attempt_limit,
            )

        with closing(self.connect()) as conn:
            if not record_recovery_approval(conn, approval_id, resolve):
                return 409, {"ok": False, "error": "身份、版本或恢复证据已变化，未写入审批"}
        return 201, {"ok": True, "approval_id": approval_id}
