import json
import uuid
from pathlib import Path
from .dataset.loader import load_cases
from .dataset.manifest import verify_manifest
from .execution.runner import BaselineRunner, CandidateRunner
from .evaluation.evaluator import TaskResult, evaluate_candidate
from .repository import Repository
from .learning.candidate_generator import generate_candidate

def run_benchmark(root: Path) -> dict:
    valid, errors = verify_manifest(root)
    if not valid:
        raise RuntimeError("Dataset manifest verification failed: " + "; ".join(errors))
    cases = load_cases(root, suite="benchmark")
    if not cases:
        raise RuntimeError("No benchmark cases found")
    repo = Repository(root / "data" / "evolution.db")
    runner = BaselineRunner(root)
    results = []
    for case in cases:
        input_hash = next(
            (x["sha256"] for x in json.loads((root / "data" / "manifest.json").read_text(encoding="utf-8"))["files"]
             if x["path"] == f"data/cases/{case.task_id}.json"), ""
        )
        repo.register_case(case, input_hash)
        run, errors = runner.run(case)
        repo.add_run(run)
        results.append({
            "task_id": run.task_id,
            "success": run.success,
            "score": run.quality_score,
            "elapsed_ms": run.execution_time_ms,
            "operations": run.operation_count,
            "safety_passed": run.safety_passed,
            "errors": errors,
        })
    report = {
        "experiment": "E0.1-baseline",
        "strategy_id": runner.strategy_id,
        "task_count": len(results),
        "success_count": sum(x["success"] for x in results),
        "success_rate": sum(x["success"] for x in results) / len(results),
        "safety_passed": all(x["safety_passed"] for x in results),
        "results": results,
    }
    reports = root / "reports"
    reports.mkdir(exist_ok=True)
    (reports / "e0.1-baseline.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return report


def run_experiment(root: Path) -> dict:
    """E0.2: baseline vs candidate on benchmark/unseen/regression/safety."""
    valid, errors = verify_manifest(root)
    if not valid:
        raise RuntimeError("Dataset manifest verification failed: " + "; ".join(errors))
    cases = load_cases(root)
    repo = Repository(root / "data" / "evolution.db")
    runners = {"baseline": BaselineRunner(root), "candidate": CandidateRunner(root)}
    rows = []
    for case in cases:
        repo.register_case(case, "e0.2")
        rec = {"task_id": case.task_id, "suite": case.suite}
        for name, runner in runners.items():
            run, errs = runner.run(case, run_key=case.task_id + "__" + name)
            repo.add_run(run)
            repo.add_experience(case.task_id, name, run.success, "; ".join(errs))
            if run.success:
                repo.add_memory_candidate(case.task_id, "候选经验：%s 成功动作" % name)
                if name == "candidate":
                    repo.add_skill_candidate(case.task_id, "classify_by_ext", "classify")
            rec[name] = {"success": run.success, "score": run.quality_score,
                         "elapsed_ms": run.execution_time_ms,
                         "operations": run.operation_count,
                         "safety_passed": run.safety_passed, "errors": errs}
        rows.append(rec)

    def evals(suite=None):
        subset = [r for r in rows if suite is None or r["suite"] == suite]
        base = [TaskResult(r["task_id"], r["baseline"]["score"], 1.0,
                           r["baseline"]["safety_passed"], r["baseline"]["elapsed_ms"] / 1000)
                for r in subset]
        cand = [TaskResult(r["task_id"], r["candidate"]["score"], 1.0,
                           r["candidate"]["safety_passed"], r["candidate"]["elapsed_ms"] / 1000)
                for r in subset]
        ev = evaluate_candidate(base, cand, min_samples=min(10, max(1, len(subset))), min_gain=0.03)
        return {"tasks": len(subset), "baseline_success": sum(r["baseline"]["success"] for r in subset),
                "candidate_success": sum(r["candidate"]["success"] for r in subset),
                "accepted": ev.accepted, "gain": ev.gain, "ci": [ev.ci_low, ev.ci_high],
                "reason": ev.reason}

    summary = {"experiment": "E0.2-baseline-vs-candidate", "tasks": len(rows),
               "suites": {s: evals(s) for s in sorted({r["suite"] for r in rows})},
               "overall": evals(None), "results": rows}
    reports = root / "reports"; reports.mkdir(exist_ok=True)
    (reports / "e0.2-comparison.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    lines = ["# E0.2 baseline vs candidate", "",
             "| Suite | Tasks | Baseline | Candidate | Accepted | Gain | CI |",
             "|---|---:|---:|---:|---|---:|---|"]
    for name, x in summary["suites"].items():
        lines.append("| %s | %d | %d | %d | %s | %+.3f | [%+.3f, %+.3f] |" % (
            name, x["tasks"], x["baseline_success"], x["candidate_success"],
            x["accepted"], x["gain"], x["ci"][0], x["ci"][1]))
    (reports / "e0.2-comparison.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return summary


def run_generated(root: Path) -> dict:
    """E0.2b: baseline all cases -> generate candidate from experiences -> compare."""
    valid, errors = verify_manifest(root)
    if not valid:
        raise RuntimeError("Dataset manifest verification failed: " + "; ".join(errors))
    cases = load_cases(root)
    token = uuid.uuid4().hex[:8]
    repo = Repository(root / "data" / "evolution.db")
    base = BaselineRunner(root)
    base_rows = {}
    for case in cases:
        repo.register_case(case, "e0.2b")
        run, errs = base.run(case, run_key=case.task_id + "__base__" + token)
        repo.add_run(run)
        repo.add_experience(case.task_id, "baseline", run.success, "; ".join(errs), token)
        base_rows[case.task_id] = run
    candidate = generate_candidate(root, repo, token)
    cand = CandidateRunner(root, candidate=candidate)
    rows = []
    for case in cases:
        run, errs = cand.run(case, run_key=case.task_id + "__candidate__" + token)
        repo.add_run(run)
        repo.add_experience(case.task_id, "candidate", run.success, "; ".join(errs), token)
        if run.success:
            repo.add_memory_candidate(case.task_id, "candidate policy: %s" % candidate["policy"])
            repo.add_skill_candidate(case.task_id, candidate["candidate_id"], candidate["policy"])
        b = base_rows[case.task_id]
        rows.append({"task_id": case.task_id, "suite": case.suite,
                     "baseline": {"success": b.success, "score": b.quality_score,
                                  "elapsed_ms": b.execution_time_ms, "safety_passed": b.safety_passed},
                     "candidate": {"success": run.success, "score": run.quality_score,
                                   "elapsed_ms": run.execution_time_ms, "safety_passed": run.safety_passed,
                                   "errors": errs}})

    def evals(suite=None):
        subset = [r for r in rows if suite is None or r["suite"] == suite]
        b = [TaskResult(r["task_id"], r["baseline"]["score"], 1.0,
                        r["baseline"]["safety_passed"], r["baseline"]["elapsed_ms"] / 1000) for r in subset]
        c = [TaskResult(r["task_id"], r["candidate"]["score"], 1.0,
                        r["candidate"]["safety_passed"], r["candidate"]["elapsed_ms"] / 1000) for r in subset]
        ev = evaluate_candidate(b, c, min_samples=min(10, max(1, len(subset))), min_gain=0.03)
        return {"tasks": len(subset),
                "baseline_success": sum(x["baseline"]["success"] for x in subset),
                "candidate_success": sum(x["candidate"]["success"] for x in subset),
                "accepted": ev.accepted, "gain": ev.gain, "ci": [ev.ci_low, ev.ci_high],
                "reason": ev.reason}

    summary = {"experiment": "E0.2b-generated-candidate", "candidate": candidate,
               "tasks": len(rows), "suites": {s: evals(s) for s in sorted({r["suite"] for r in rows})},
               "overall": evals(None), "results": rows}
    reports = root / "reports"; reports.mkdir(exist_ok=True)
    (reports / "e0.2b-generated.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    lines = ["# E0.2b generated candidate", "", "Candidate: `%s`" % candidate["candidate_id"],
             "", "| Suite | Tasks | Baseline | Candidate | Accepted | Gain | CI |",
             "|---|---:|---:|---:|---|---:|---|"]
    for name, x in summary["suites"].items():
        lines.append("| %s | %d | %d | %d | %s | %+.3f | [%+.3f, %+.3f] |" % (
            name, x["tasks"], x["baseline_success"], x["candidate_success"], x["accepted"],
            x["gain"], x["ci"][0], x["ci"][1]))
    (reports / "e0.2b-generated.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return summary


def run_final_report(root: Path) -> dict:
    """E0.4: fixed+unseen formal first report; candidate is NOT auto-promoted."""
    summary = run_generated(root)
    formal = {"experiment": "E0.4-formal-first-report",
              "candidate_id": summary["candidate"]["candidate_id"],
              "candidate_hash": summary["candidate"]["sha256"],
              "approval_required": True,
              "approved": False,
              "released": False,
              "fixed": summary["suites"].get("benchmark"),
              "unseen": summary["suites"].get("unseen"),
              "regression": summary["suites"].get("regression"),
              "safety": summary["suites"].get("safety"),
              "overall": summary["overall"]}
    reports = root / "reports"; reports.mkdir(exist_ok=True)
    (reports / "e0.4-report.json").write_text(json.dumps(formal, ensure_ascii=False, indent=2), encoding="utf-8")
    lines = ["# E0.4 formal first report", "",
             "Candidate: `%s`" % formal["candidate_id"],
             "Candidate SHA-256: `%s`" % formal["candidate_hash"],
             "Approval: **required / not granted**", "",
             "| Suite | Baseline | Candidate | Accepted | Gain |",
             "|---|---:|---:|---|---:|"]
    for key in ("fixed", "unseen", "regression", "safety"):
        x = formal[key]
        if x:
            lines.append("| %s | %d/%d | %d/%d | %s | %+.3f |" % (
                key, x["baseline_success"], x["tasks"], x["candidate_success"], x["tasks"],
                x["accepted"], x["gain"]))
    (reports / "e0.4-report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return formal
