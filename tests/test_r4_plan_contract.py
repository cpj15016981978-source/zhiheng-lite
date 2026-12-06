"""R4 contract tests; no Worker, product database, network, or fixture writes."""
import csv
from dataclasses import replace
from itertools import combinations, product
from pathlib import Path
import unittest

from pai.r4_plan_contract import (
    EligibilityAuthority,
    EligibilitySnapshot,
    RecoveryJob,
    RecoveryPlan,
    aggregate_required_jobs,
    allows_recovery_claim,
    passed_snapshot_for_commit,
    prepare_manual_recovery,
    snapshot_allows_ready,
)


class AggregationTest(unittest.TestCase):
    def test_full_frozen_matrix(self):
        # Table values are taken from Appendix B.1 of comment 7451199807,
        # not generated from the production implementation.
        fixture = Path(__file__).with_name("fixtures") / "r4_rev8_appendix_b1.csv"
        with fixture.open(newline="", encoding="utf-8") as fp:
            rows = list(csv.DictReader(fp))
        expected_inputs = {
            ("".join(subset), state)
            for n in range(1, 6)
            for subset, state in product(combinations("DAWRX", n), ("pending", "running", "waiting"))
        }
        self.assertEqual(len(rows), 93)
        self.assertEqual({(row["categories"], row["plan"]) for row in rows}, expected_inputs)
        for row in rows:
            with self.subTest(row=row):
                result = aggregate_required_jobs(row["plan"], row["categories"])
                self.assertEqual((result.rule, result.intermediate), (row["rule"], row["intermediate"]))
                self.assertEqual(result.requires_deadline_check, row["rule"] == "1")

    def test_no_required_jobs_unknown_class_and_protected_plan_rejected(self):
        for state, jobs in (("running", ""), ("running", "Z"), ("failed", "R"), ("succeeded", "D"), ("cancelling", "A"), ("expired", "D"), ("cancelled", "X")):
            with self.subTest(state=state, jobs=jobs), self.assertRaises(ValueError):
                aggregate_required_jobs(state, jobs)

    def test_duplicate_job_classes_do_not_change_precedence(self):
        self.assertEqual(aggregate_required_jobs("pending", ("D", "W", "R", "W")).intermediate, "waiting")


class EligibilityTest(unittest.TestCase):
    def setUp(self):
        self.now = "2026-12-06T04:00:00.000Z"
        self.future = "2026-12-06T04:00:01.000Z"
        self.auth = EligibilityAuthority("job-1", 7, 8, 9, self.now)
        self.snapshot = EligibilitySnapshot("job-1", "valid", 7, 8, 9, "2026-12-06T03:59:59.000Z", self.future)

    def test_ready_only_for_valid_unheld_current_snapshot(self):
        self.assertTrue(snapshot_allows_ready(self.snapshot, self.auth))
        self.assertTrue(snapshot_allows_ready(replace(self.snapshot, hold_reason=""), self.auth))
        for change in (
            {"job_id": "foreign"}, {"status": "invalidated"}, {"status": "stale"},
            {"snapshot_version": 6}, {"context_version": 7}, {"rule_version": 8},
            {"hold_reason": "eligibility_hold"}, {"hold_reason": " "},
            {"checked_at": self.future}, {"checked_at": "invalid"},
        ):
            with self.subTest(change=change):
                self.assertFalse(snapshot_allows_ready(replace(self.snapshot, **change), self.auth))
        self.assertFalse(snapshot_allows_ready(None, self.auth))
        self.assertFalse(snapshot_allows_ready(self.snapshot, replace(self.auth, db_now="invalid")))

    def test_expired_missing_and_invalid_times_fail_closed(self):
        for expiration in (None, self.now, "2026-12-06T03:59:59.999Z", "2026-02-30T00:00:00.000Z",
                           "10000-01-01T00:00:00.000Z", "0000-01-01T00:00:00.000Z",
                           "2026-12-06T04:00:01Z", "2026-12-06T04:00:01.000+00:00", "zzzzz"):
            with self.subTest(expiration=expiration):
                self.assertFalse(snapshot_allows_ready(replace(self.snapshot, valid_until=expiration), self.auth))

    def test_pass_update_clears_hold_and_requires_new_authority_version(self):
        held = replace(self.snapshot, hold_reason="eligibility_hold")
        self.assertFalse(snapshot_allows_ready(held, self.auth))
        new = passed_snapshot_for_commit(self.auth, valid_until=self.future)
        self.assertIsNone(new.hold_reason)
        self.assertEqual(new.snapshot_version, 8)
        self.assertFalse(snapshot_allows_ready(new, self.auth))
        self.assertTrue(snapshot_allows_ready(new, replace(self.auth, snapshot_version=8)))
        with self.assertRaises(ValueError):
            passed_snapshot_for_commit(self.auth, valid_until=self.now)


class RecoveryTest(unittest.TestCase):
    def setUp(self):
        self.plan = RecoveryPlan("plan-1", "failed")
        self.job = RecoveryJob("job-1", "plan-1", "failed", 2)
        self.allowed = dict(authorized=True, recovery_record_valid=True, ready=True)

    def test_recovery_is_one_job_and_preserves_attempts(self):
        sibling = RecoveryJob("job-2", "plan-1", "failed", 1)
        decision = prepare_manual_recovery(self.plan, self.job, **self.allowed)
        self.assertIsNotNone(decision)
        self.assertEqual(decision.plan, RecoveryPlan("plan-1", "pending"))
        self.assertEqual(decision.job, RecoveryJob("job-1", "plan-1", "pending", 2, "manually_recovered"))
        self.assertEqual(sibling.status, "failed")
        self.assertEqual(self.job.status, "failed")
        self.assertEqual(self.plan.status, "failed")

    def test_ordinary_plan_can_claim_individually_and_failed_or_terminal_cannot(self):
        decision = prepare_manual_recovery(self.plan, self.job, **self.allowed)
        opts = dict(claim_mode="recovery_resume", recovery_record_valid=True, ready=True)
        for state in ("pending", "running", "waiting"):
            with self.subTest(state=state):
                self.assertTrue(allows_recovery_claim(replace(decision.plan, status=state), decision.job, **opts))
        for state in ("failed", "cancelling", "expired", "cancelled", "succeeded"):
            with self.subTest(state=state):
                self.assertFalse(allows_recovery_claim(replace(decision.plan, status=state), decision.job, **opts))
        for mode in ("first_start", "retry_start"):
            self.assertFalse(allows_recovery_claim(decision.plan, decision.job, **dict(opts, claim_mode=mode)))
        self.assertFalse(allows_recovery_claim(decision.plan, replace(decision.job, plan_id="other"), **opts))
        self.assertFalse(allows_recovery_claim(decision.plan, decision.job, **dict(opts, ready=False)))
        self.assertFalse(allows_recovery_claim(decision.plan, decision.job, **dict(opts, recovery_record_valid=False)))

    def test_recovery_rejects_unverified_or_unselected_job(self):
        for flag in self.allowed:
            self.assertIsNone(prepare_manual_recovery(self.plan, self.job, **dict(self.allowed, **{flag: False})))
        self.assertIsNone(prepare_manual_recovery(self.plan, replace(self.job, plan_id="other"), **self.allowed))
        self.assertIsNone(prepare_manual_recovery(self.plan, replace(self.job, attempts=-1), **self.allowed))


if __name__ == "__main__":
    unittest.main()
