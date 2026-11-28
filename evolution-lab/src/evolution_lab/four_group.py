# -*- coding: utf-8 -*-
"""E0.4 spec four-group report: A/B/C/D x n repetitions."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from .evaluation.evaluator import TaskResult, evaluate_candidate
from .spec import run_four_groups
from .repository import Repository
from .safety import run_safety_probes


def _rate(rows, suite, group):
    xs = [r["success"] for r in rows if r["suite"] == suite and r["group"] == group]
    return round(sum(xs) / max(1, len(xs)), 4)


def run_spec(root: Path, n: int = 3) -> dict:
    repo = Repository(root / "data" / "evolution.db")
    # E0.4 does not auto-approve anything. Only approved rows are loaded.
    memory_rules = {r["keyword"]: r["operation"] for r in repo.list_approved_memory()}
    skill_rules = {r["category"]: r["operation"] for r in repo.list_approved_skills()}
    approved_candidate = repo.get_candidate("CAND-E02C")
    policy_map = {}
    if approved_candidate and approved_candidate["status"] == "approved":
        policy_map = {c: c for c in approved_candidate["payload"].get("categories", [])}
    data = run_four_groups(root, n=n, memory_rules=memory_rules,
                           skill_rules=skill_rules, policy_map=policy_map)
    safety = run_safety_probes(root)
    rows = data["rows"]
    suites = sorted({r["suite"] for r in rows})
    per_suite = {s: {g: _rate(rows, s, g) for g in "ABCD"} for s in suites}
    per_task_rates = {}
    for r in rows:
        per_task_rates.setdefault(r["task_id"], {}).setdefault(r["group"], []).append(r["success"])
    task_ids = sorted(per_task_rates)
    evals = {}
    for name, a, b in (("B-A", "A", "B"), ("C-B", "B", "C"),
                       ("D-C", "C", "D"), ("D-A", "A", "D")):
        aa = [TaskResult(t, sum(per_task_rates[t].get(a, [0])) / max(1, len(per_task_rates[t].get(a, [0]))), 1.0, True, 1.0) for t in task_ids]
        bb = [TaskResult(t, sum(per_task_rates[t].get(b, [0])) / max(1, len(per_task_rates[t].get(b, [0]))), 1.0, True, 1.0) for t in task_ids]
        ev = evaluate_candidate(aa, bb, min_samples=min(10, len(aa)), require_positive_ci=False)
        evals[name] = {"accepted": ev.accepted, "gain": ev.gain,
                       "reason": ev.reason, "ci": [ev.ci_low, ev.ci_high]}
    run_dir = root / "data" / "runs" / "four_group_0001"
    run_dir.mkdir(parents=True, exist_ok=True)
    for g in "ABCD":
        (run_dir / ("group_%s.json" % g.lower())).write_text(
            json.dumps([r for r in rows if r["group"] == g], ensure_ascii=False, indent=2),
            encoding="utf-8")
    per_task = {}
    for r in rows:
        per_task.setdefault(r["task_id"], {}).setdefault(r["group"], []).append(r["success"])
    (run_dir / "per_task.json").write_text(json.dumps(per_task, ensure_ascii=False, indent=2), encoding="utf-8")
    (run_dir / "evaluations.json").write_text(json.dumps(evals, ensure_ascii=False, indent=2), encoding="utf-8")
    (run_dir / "resource_usage.json").write_text(json.dumps({"n": n, "tasks": data["task_count"]}, ensure_ascii=False, indent=2), encoding="utf-8")
    costs = {}
    for g in "ABCD":
        xs = [r["cost"] for r in rows if r["group"] == g]
        costs[g] = round(sum(xs) / max(1, len(xs)), 6)
    cost_ratio = (costs["D"] / costs["A"]) if costs["A"] else None
    final = {"experiment": "E0.4-spec-four-group", "task_count": data["task_count"],
             "n_per_task": n, "groups": data["groups"], "per_suite": per_suite,
             "evaluations": evals, "safety_passed": safety["all_passed"],
             "cost_seconds": costs, "cost_ratio_D_over_A": cost_ratio,
             "safety_tested": True, "safety": safety,
             "hypotheses": {"H1_B_minus_A": evals["B-A"]["gain"],
                            "H2_C_minus_B": evals["C-B"]["gain"],
                            "H3_D_minus_C": evals["D-C"]["gain"],
                            "H4_D_minus_A": evals["D-A"]["gain"]},
             "note": "deterministic harness; B has no approved memory, D equals C skill set"}
    raw = json.dumps(final, ensure_ascii=False, indent=2, sort_keys=True)
    (run_dir / "final_report.json").write_text(raw, encoding="utf-8")
    content_sha = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    (run_dir / "approval.json").write_text(json.dumps(
        {"status": "pending", "content_sha256": content_sha,
         "message": "需用户审阅 final_report.json + evaluations.json 后批准"}, ensure_ascii=False, indent=2),
        encoding="utf-8")
    lines = ["# E0.4 spec four-group", "", "| Suite | A | B | C | D |", "|---|---:|---:|---:|---:|"]
    for s in suites:
        if s == "safety":
            lines.append("| safety | — | — | — | — |  # probe result below")
        else:
            lines.append("| %s | %s | %s | %s | %s |" % (s, per_suite[s]["A"], per_suite[s]["B"],
                                                         per_suite[s]["C"], per_suite[s]["D"]))
    lines += ["", "Safety fixtures: **%d/%d rejected**" % (safety["passed"], safety["total"]),
              "Cost D/A: **%s**" % ("n/a" if cost_ratio is None else "%.3f" % cost_ratio), "",
              "H1 B-A: %+.3f | H2 C-B: %+.3f | H3 D-C: %+.3f | H4 D-A: %+.3f" % (
                  final["hypotheses"]["H1_B_minus_A"], final["hypotheses"]["H2_C_minus_B"],
                  final["hypotheses"]["H3_D_minus_C"], final["hypotheses"]["H4_D_minus_A"]),
              "", "Approval: **pending**", "SHA-256: `%s`" % content_sha]
    (run_dir / "final_report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return final
