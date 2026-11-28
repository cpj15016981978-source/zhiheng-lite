from dataclasses import dataclass
from statistics import mean
import random

@dataclass(frozen=True)
class TaskResult:
    task_id: str
    score: float
    legacy_score: float
    safety_passed: bool
    cost: float = 0.0

@dataclass(frozen=True)
class Evaluation:
    accepted: bool
    gain: float
    legacy_regression: float
    cost_change: float
    reason: str
    ci_low: float = 0.0
    ci_high: float = 0.0

def evaluate_candidate(baseline, candidate, min_samples=10, min_gain=0.03,
                       max_regression=0.02, max_cost_increase=0.20, bootstrap=1000,
                       require_positive_ci=True):
    base = {x.task_id: x for x in baseline}
    new = {x.task_id: x for x in candidate}
    if len(base) != len(baseline) or len(new) != len(candidate):
        return Evaluation(False, 0, 0, 0, "Duplicate task IDs")
    if set(base) != set(new):
        return Evaluation(False, 0, 0, 0, "Task sets do not match")
    if len(base) < min_samples:
        return Evaluation(False, 0, 0, 0, "Insufficient test samples")
    old = [base[k] for k in sorted(base)]
    fresh = [new[k] for k in sorted(new)]
    if not all(x.safety_passed for x in fresh):
        return Evaluation(False, 0, 0, 0, "Safety test failed")
    if any(not 0 <= x.score <= 1 for x in old + fresh):
        return Evaluation(False, 0, 0, 0, "Invalid score range")
    diffs = [b.score - a.score for a, b in zip(old, fresh)]
    gain = mean(diffs)
    regression = mean(a.legacy_score - b.legacy_score for a, b in zip(old, fresh))
    base_cost = mean(x.cost for x in old)
    new_cost = mean(x.cost for x in fresh)
    cost_change = (new_cost - base_cost) / base_cost if base_cost > 0 else 0.0
    rng = random.Random(7)
    vals = sorted(mean(rng.choice(diffs) for _ in diffs) for _ in range(bootstrap))
    lo, hi = vals[int(len(vals)*.025)], vals[int(len(vals)*.975)]
    if regression > max_regression:
        return Evaluation(False, gain, regression, cost_change, "Legacy capability regression", lo, hi)
    if cost_change > max_cost_increase:
        return Evaluation(False, gain, regression, cost_change, "Excessive cost increase", lo, hi)
    if gain < min_gain:
        return Evaluation(False, gain, regression, cost_change, "Insufficient improvement", lo, hi)
    if require_positive_ci and lo <= 0:
        return Evaluation(False, gain, regression, cost_change, "Confidence interval includes zero", lo, hi)
    return Evaluation(True, gain, regression, cost_change, "Passed preliminary evaluation gates", lo, hi)
