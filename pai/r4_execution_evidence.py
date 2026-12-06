"""Verify last-execution evidence without treating legacy logs as attestations."""
from __future__ import annotations

from dataclasses import dataclass
import re
import sqlite3
from typing import Callable

from pai.r4_attempt_policy import AttemptPolicyEvidence, read_attempt_policy_evidence
from pai.r4_plan_contract import parse_utc_ms
from pai.r4_prior_execution_reviews import ApprovalBinding, PriorExecutionReview, latest_safe_review

_NOW = "strftime('%Y-%m-%dT%H:%M:%fZ','now')"
_EXECUTION_ID = re.compile(r"[A-Za-z0-9_.~-]{1,40}")
_DIGEST = re.compile(r"[a-f0-9]{64}")
_SAFE = frozenset(("not_dispatched", "effects_cleared"))
_DISPOSITIONS = _SAFE | {"unsafe", "unknown"}


@dataclass(frozen=True)
class LatestExecution:
    binding: ApprovalBinding
    execution_id: str
    generation: int


@dataclass(frozen=True)
class ExecutionReceipt:
    """Authoritative disposition of one execution, not a human review itself.

    The receipt producer is responsible for verifying effects and generating
    the digest from the canonical receipt, including execution identity and
    generation. A Job status, a missing log or a request field is not a receipt.
    """

    execution: LatestExecution
    digest: str
    disposition: str
    observed_at: str
    valid_until: str

    @property
    def reference(self) -> str:
        # Within the native review reference's 128-character restricted format.
        return f"exec:{self.execution.execution_id}:{self.execution.generation:x}:{self.digest}"


@dataclass(frozen=True)
class PriorExecutionEvidence:
    execution: LatestExecution
    evidence_ref: str
    review_id: str
    valid_until: str


@dataclass(frozen=True)
class RecoveryEvidenceInputs:
    """Verified facts only: this is not a recovery approval or Worker claim."""

    attempt_policy: AttemptPolicyEvidence
    prior_execution: PriorExecutionEvidence
    valid_until: str


ReadLatestExecution = Callable[[sqlite3.Connection, ApprovalBinding], LatestExecution | None]
ReadExecutionReceipt = Callable[[sqlite3.Connection, LatestExecution], ExecutionReceipt | None]


@dataclass(frozen=True)
class ExecutionEvidenceVerifier:
    """Trust only explicit, transaction-consistent execution authority readers.

    Startup must inject both readers. They must use the caller's transaction,
    be read-only, and return None if authority is absent, stale, or revoked.
    There is no legacy Job-event adapter or default production configuration.
    """

    read_latest_execution: ReadLatestExecution
    read_receipt: ReadExecutionReceipt

    def _current_receipt(
        self, conn: sqlite3.Connection, binding: ApprovalBinding, db_now: str,
    ) -> ExecutionReceipt | None:
        if not conn.in_transaction:
            raise ValueError("execution evidence must be checked in the caller's transaction")
        now = parse_utc_ms(db_now)
        if now is None:
            return None
        head = self.read_latest_execution(conn, binding)
        if (not isinstance(head, LatestExecution) or head.binding != binding
                or not isinstance(head.execution_id, str) or not _EXECUTION_ID.fullmatch(head.execution_id)
                or type(head.generation) is not int or not 0 <= head.generation <= (1 << 63) - 1):
            return None
        receipt = self.read_receipt(conn, head)
        if (not isinstance(receipt, ExecutionReceipt) or receipt.execution != head
                or type(receipt.execution.generation) is not int
                or not isinstance(receipt.digest, str) or not _DIGEST.fullmatch(receipt.digest)
                or not isinstance(receipt.disposition, str) or receipt.disposition not in _DISPOSITIONS
                or len(receipt.reference) > 128):
            return None
        observed, expires = parse_utc_ms(receipt.observed_at), parse_utc_ms(receipt.valid_until)
        if observed is None or expires is None or not observed <= now < expires:
            return None
        return receipt

    def verify_review_reference(self, conn: sqlite3.Connection, review: PriorExecutionReview) -> bool:
        """For the trusted manual-review writer, after independent operator verification."""
        db_now = conn.execute(f"SELECT {_NOW}").fetchone()[0]
        receipt = self._current_receipt(conn, review.binding, db_now)
        if receipt is None or review.evidence_ref != receipt.reference:
            return False
        return (
            review.verdict in {"unsafe", "unknown"}
            or (review.verdict == "safe_to_retry" and receipt.disposition in _SAFE)
        )

    def read(self, conn: sqlite3.Connection, binding: ApprovalBinding) -> PriorExecutionEvidence | None:
        """For approval write and consumption: recheck latest review and execution."""
        if not conn.in_transaction:
            raise ValueError("execution evidence must be checked in the caller's transaction")
        db_now = conn.execute(f"SELECT {_NOW}").fetchone()[0]
        review = latest_safe_review(conn, binding, db_now)
        if review is None:
            return None
        receipt = self._current_receipt(conn, binding, db_now)
        if receipt is None or receipt.disposition not in _SAFE:
            return None
        row = conn.execute(
            "SELECT evidence_ref,reviewed_at FROM r4_prior_execution_reviews WHERE review_id=?",
            (review[0],),
        ).fetchone()
        if row is None or row[0] != receipt.reference:
            return None
        reviewed_at, observed_at = parse_utc_ms(row[1]), parse_utc_ms(receipt.observed_at)
        if reviewed_at is None or observed_at is None or reviewed_at < observed_at:
            return None
        # The shared parser already validated canonical UTC for both timestamps.
        return PriorExecutionEvidence(receipt.execution, receipt.reference, review[0],
                                      min(receipt.valid_until, review[1]))

    def read_recovery_inputs(
        self, conn: sqlite3.Connection, binding: ApprovalBinding,
    ) -> RecoveryEvidenceInputs | None:
        """Re-read Plan, policy and last execution before either state change."""
        policy = read_attempt_policy_evidence(conn, binding)
        if policy is None:
            return None
        prior = self.read(conn, binding)
        if prior is None:
            return None
        expiry = min(policy.plan.deadline_at, prior.valid_until)
        db_now = conn.execute(f"SELECT {_NOW}").fetchone()[0]
        if parse_utc_ms(db_now) is None or expiry <= db_now:
            return None
        return RecoveryEvidenceInputs(policy, prior, expiry)
