"""R4 Plan aggregation, eligibility and manual recovery decisions.

This module does not own a database or start work. A persistence adapter must
read authoritative inputs and apply recovery, Job events and Plan updates in
the same transaction. See Issue #6, comment 7451199807.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import re
from typing import Iterable, Literal


ORDINARY_PLAN_STATES = frozenset({"pending", "running", "waiting"})
_JOB_CLASSES = frozenset("DAWRX")
_UTC_MILLISECONDS = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{3}Z"
)
Rule = Literal["1", "2", "3", "4a", "4b", "5"]
Result = Literal["succeeded*", "running", "waiting", "pending", "failed"]


@dataclass(frozen=True)
class Aggregation:
    rule: Rule
    intermediate: Result

    @property
    def requires_deadline_check(self) -> bool:
        """The all-D intermediate result never authorizes success on its own."""
        return self.intermediate == "succeeded*"


def aggregate_required_jobs(plan_status: str, categories: Iterable[str]) -> Aggregation:
    """Evaluate Appendix B.1 in order, with W-hold already classified as W.

    Call only for ordinary Plan states and nonempty sets of required Jobs.
    Do not persist the intermediate all-D result as a final Plan state.
    """
    if plan_status not in ORDINARY_PLAN_STATES:
        raise ValueError("ordinary Plan state required")
    present = frozenset(categories)
    if not present or not present <= _JOB_CLASSES:
        raise ValueError("at least one classified required Job is required")
    if present == {"D"}:
        return Aggregation("1", "succeeded*")
    if "A" in present:
        return Aggregation("2", "running")
    if "W" in present:
        return Aggregation("3", "waiting")
    if "R" in present:
        return Aggregation("4a", "pending") if plan_status == "pending" else Aggregation("4b", "running")
    return Aggregation("5", "failed")


@dataclass(frozen=True)
class EligibilitySnapshot:
    job_id: str
    status: str
    snapshot_version: int
    context_version: int
    rule_version: int
    checked_at: str
    valid_until: str | None
    hold_reason: str | None = None


@dataclass(frozen=True)
class EligibilityAuthority:
    """Authoritative values read in the same database snapshot, not local defaults."""

    job_id: str
    snapshot_version: int
    context_version: int
    rule_version: int
    db_now: str


def parse_utc_ms(value: str | None) -> datetime | None:
    """Parse the exact R4 UTC timestamp format; invalid values return None."""
    if not isinstance(value, str) or _UTC_MILLISECONDS.fullmatch(value) is None:
        return None
    try:
        return datetime.fromisoformat(value[:-1]).replace(tzinfo=timezone.utc)
    except ValueError:  # Reject impossible dates and unsupported years.
        return None


def _version_key(job_id: str, *versions: int) -> bool:
    return bool(job_id) and all(type(version) is int and version >= 0 for version in versions)


def snapshot_allows_ready(snapshot: EligibilitySnapshot | None, authority: EligibilityAuthority) -> bool:
    """Fail closed for absent, held, expired, malformed or stale snapshots."""
    if snapshot is None:
        return False
    if (
        not _version_key(authority.job_id, authority.snapshot_version, authority.context_version, authority.rule_version)
        or not _version_key(snapshot.job_id, snapshot.snapshot_version, snapshot.context_version, snapshot.rule_version)
        or snapshot.status != "valid"
        or snapshot.hold_reason not in (None, "")
        or (snapshot.job_id, snapshot.snapshot_version, snapshot.context_version, snapshot.rule_version)
        != (authority.job_id, authority.snapshot_version, authority.context_version, authority.rule_version)
    ):
        return False
    checked_at = parse_utc_ms(snapshot.checked_at)
    valid_until = parse_utc_ms(snapshot.valid_until)
    db_now = parse_utc_ms(authority.db_now)
    return (
        checked_at is not None
        and valid_until is not None
        and db_now is not None
        and checked_at < valid_until
        and db_now < valid_until
    )


def passed_snapshot_for_commit(
    authority: EligibilityAuthority, *, valid_until: str
) -> EligibilitySnapshot:
    """Build a successful evaluator update with a cleared hold and a new version.

    The caller must have evaluated the job successfully. Persist this value
    with compare-and-swap against the supplied authority, including an
    instantaneous validity check at write time; building it does not grant R.
    """
    checked_at = parse_utc_ms(authority.db_now)
    end = parse_utc_ms(valid_until)
    if (
        not _version_key(authority.job_id, authority.snapshot_version, authority.context_version, authority.rule_version)
        or checked_at is None
        or end is None
        or end <= checked_at
    ):
        raise ValueError("invalid eligibility snapshot authority or time window")
    return EligibilitySnapshot(
        job_id=authority.job_id,
        status="valid",
        snapshot_version=authority.snapshot_version + 1,
        context_version=authority.context_version,
        rule_version=authority.rule_version,
        checked_at=authority.db_now,
        valid_until=valid_until,
        hold_reason=None,
    )


@dataclass(frozen=True)
class RecoveryJob:
    job_id: str
    plan_id: str
    status: str
    attempts: int
    pending_reason: str | None = None


@dataclass(frozen=True)
class RecoveryPlan:
    plan_id: str
    status: str


@dataclass(frozen=True)
class RecoveryDecision:
    """One Job only; no implicit claim and no reset of accumulated attempts."""

    plan: RecoveryPlan
    job: RecoveryJob


def prepare_manual_recovery(
    plan: RecoveryPlan,
    selected_job: RecoveryJob,
    *,
    authorized: bool,
    recovery_record_valid: bool,
    ready: bool,
) -> RecoveryDecision | None:
    """Return a one-job failed→pending proposal; no data is changed here.

    Inputs are facts verified by the recovery transaction, including checks
    for the selected necessary Job. The caller commits the change and its
    event, or discards the proposal if the authoritative inputs changed.
    """
    if (
        plan.status != "failed"
        or selected_job.status != "failed"
        or not plan.plan_id
        or selected_job.plan_id != plan.plan_id
        or not selected_job.job_id
        or type(selected_job.attempts) is not int
        or selected_job.attempts < 0
        or authorized is not True
        or recovery_record_valid is not True
        or ready is not True
    ):
        return None
    return RecoveryDecision(
        plan=RecoveryPlan(plan.plan_id, "pending"),
        job=RecoveryJob(selected_job.job_id, plan.plan_id, "pending", selected_job.attempts, "manually_recovered"),
    )


def allows_recovery_claim(
    plan: RecoveryPlan,
    job: RecoveryJob,
    *,
    claim_mode: str,
    recovery_record_valid: bool,
    ready: bool,
) -> bool:
    """Only recovery_resume, after committed recovery, may claim these Jobs.

    The caller rechecks the record, timing, approvals, attempts budget and
    remaining execution guards inside the claim transaction; it owns auditing.
    """
    return (
        plan.status in ORDINARY_PLAN_STATES
        and bool(plan.plan_id)
        and job.plan_id == plan.plan_id
        and bool(job.job_id)
        and job.status == "pending"
        and job.pending_reason == "manually_recovered"
        and type(job.attempts) is int
        and job.attempts >= 0
        and claim_mode == "recovery_resume"
        and recovery_record_valid is True
        and ready is True
    )
