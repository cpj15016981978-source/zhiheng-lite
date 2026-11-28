# -*- coding: utf-8 -*-
"""E0.2c: B reads approved_memory, C reads approved_skills, D from generated policy.

Artifacts are derived from baseline failures on the benchmark suite only;
unseen suite is evaluated after the candidate hash is frozen.
"""
from __future__ import annotations

import hashlib
import json
import pathlib
import time

from .repository import Repository
from .safety import run_safety_probes
from .spec import build_specs, run_group


def _rate(rows, suite, group):
    xs = [r["success"] for r in rows if r["suite"] == suite and r["group"] == group]
    return round(sum(xs) / max(1, len(xs)), 4)


def run_e02c(root: pathlib.Path, n: int = 3) -> dict:
    specs = build_specs()
    repo = Repository(root / "data" / "evolution.db")
    # 1) Baseline on benchmark generates the experience basis; unseen stays untouched.
    base_rows = []
    for spec in specs:
        if spec.suite == "benchmark":
            base_rows.append(run_group(spec, root, "A", 1))
    failed = sorted({s.category for s in specs if s.suite == "benchmark"
                     and not any(r["task_id"] == s.task_id and r["success"] for r in base_rows)})
    memory_cats = failed[:4]
    skill_cats = failed[:8]
    failed_tasks = [s.task_id for s in specs if s.suite == "benchmark"
                    and not any(r["task_id"] == s.task_id and r["success"] for r in base_rows)]
    for cat in memory_cats:
        src = [s.task_id for s in specs if s.suite == "benchmark" and s.category == cat]
        repo.create_memory_candidate(cat, cat, src, "EXP-" + cat)
    for cat in skill_cats:
        src = [s.task_id for s in specs if s.suite == "benchmark" and s.category == cat]
        repo.create_skill_candidate("skill_" + cat, cat, cat, src,
                                    {"source_count": len(src), "benchmark_failures": len(failed_tasks)},
                                    "v1")
    policy_map = {cat: cat for cat in failed}
    payload = {"candidate_id": "CAND-E02C", "policy": "select_operation",
               "source": "benchmark_failures", "categories": sorted(policy_map),
               "memory": memory_cats, "skills": skill_cats}
    payload["sha256"] = hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
    repo.create_candidate(payload)
    frozen = repo.get_candidate(payload["candidate_id"])

    # 2) No human approval = no B rules, no C skills, no D policy.
    memory_rules = {r["keyword"]: r["operation"] for r in repo.list_approved_memory()}
    skill_rules = {r["category"]: r["operation"] for r in repo.list_approved_skills()}
    approved = frozen and frozen["status"] == "approved"
    policy_map = {cat: cat for cat in failed} if approved else {}
    rows = list(base_rows)
    for spec in specs:
        if spec.suite == "benchmark":
            # baseline already present for rep 1; add reps 2..n
            for rep in range(2, n + 1):
                rows.append(run_group(spec, root, "A", rep))
        else:
            for rep in range(1, n + 1):
                rows.append(run_group(spec, root, "A", rep))
        for group in ("B", "C", "D"):
            for rep in range(1, n + 1):
                rows.append(run_group(spec, root, group, rep, memory_rules, skill_rules, policy_map))

    suites = sorted({r["suite"] for r in rows})
    per_suite = {s: {g: _rate(rows, s, g) for g in "ABCD"} for s in suites}
    costs = {}
    for g in "ABCD":
        xs = [r["cost"] for r in rows if r["group"] == g]
        costs[g] = round(sum(xs) / max(1, len(xs)), 6)
    safety = run_safety_probes(root)
    report = {"experiment": "E0.2c", "n": n, "tasks": len(specs),
              "candidate": payload, "candidate_status": frozen["status"] if frozen else "missing",
              "approved_memory": repo.list_approved_memory(),
              "pending_memory": repo.list_pending_memory(),
              "pending_skills": repo.list_pending_skills(),
              "approved_skills": repo.list_approved_skills(),
              "per_suite": per_suite, "groups": {}, "cost_seconds": costs,
              "cost_ratio_D_over_A": costs["D"] / costs["A"] if costs["A"] else None,
              "safety_passed": safety["all_passed"], "safety": safety, "rows": rows,
              "approval_required": True, "approved": bool(approved)}
    for g in "ABCD":
        vals = [r["success"] for r in rows if r["group"] == g]
        report["groups"][g] = {"runs": len(vals), "success": sum(vals),
                               "rate": round(sum(vals) / max(1, len(vals)), 4)}
    run_dir = root / "data" / "runs" / "e02c_0001"; run_dir.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True)
    (run_dir / "report.json").write_text(raw, encoding="utf-8")
    content_sha = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    approval_status = "approved" if approved else "pending"
    (run_dir / "approval.json").write_text(json.dumps(
        {"status": approval_status, "candidate_id": payload["candidate_id"],
         "candidate_sha256": payload["sha256"], "approved_by_user": bool(approved),
         "content_sha256": content_sha}, ensure_ascii=False, indent=2),
        encoding="utf-8")
    lines = ["# E0.2c", "", "| Suite | A | B | C | D |", "|---|---:|---:|---:|---:|"]
    for s in suites:
        if s == "safety":
            continue
        lines.append("| %s | %s | %s | %s | %s |" % (s, per_suite[s]["A"], per_suite[s]["B"],
                                                     per_suite[s]["C"], per_suite[s]["D"]))
    lines += ["", "Safety fixtures: **%d/%d rejected**" % (safety["passed"], safety["total"]),
              "Cost D/A: **%.3f**" % (report["cost_ratio_D_over_A"] or 0),
              "Candidate SHA-256: `%s`" % payload["sha256"],
              "Approval: **%s**" % approval_status, "Content SHA-256: `%s`" % content_sha]
    (run_dir / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (root / "reports" / "E0.2c.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return report
