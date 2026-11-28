# -*- coding: utf-8 -*-
"""协调者失败/恢复轨迹：文件缺失、内容不符、步骤中断后恢复。"""
from __future__ import annotations

import argparse
import importlib
import json
import os
import pathlib
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
TMP = pathlib.Path(tempfile.mkdtemp(prefix="zhiheng-recovery-"))
os.environ["PAI_DATA_DIR"] = str(TMP)
os.environ["PAI_JOB_RUNNER"] = "on"
os.environ["PAI_JOB_WORKER"] = "on"
os.environ["PAI_OFFLINE"] = "1"
(TMP / ".migrated").write_text("new", encoding="ascii")
sys.path.insert(0, str(ROOT))

from pai import job_runner as JR
from pai import unified as U
from pai import paths as PATHS

JR.DB_PATH = TMP / "jobs.db"
PATHS.WORKSPACE = TMP / "workspace"
PATHS.WORKSPACE.mkdir(parents=True, exist_ok=True)


def events(pid):
    tr = JR.trajectory(pid)
    return tr, [e for s in (tr.get("steps") or []) for e in (s.get("events") or [])]


def run_case(name, steps, repair, goal, seed=None):
    for p in PATHS.WORKSPACE.iterdir():
        if p.is_file():
            p.unlink()
    if seed:
        seed()
    plan = U.coordinator_start(goal, steps)
    pid = plan["id"]
    for _ in range(3):
        U.coordinator_step(pid, parallel=True)
    tr1, ev1 = events(pid)
    status1 = [s.get("status") for s in (tr1.get("steps") or [])]
    fixed = repair(pid)
    resumed = JR.resume_plan(pid)
    U.coordinator_step(pid, parallel=True)
    tr2, ev2 = events(pid)
    status2 = [s.get("status") for s in (tr2.get("steps") or [])]
    return {"name": name, "plan": pid, "status_before": status1,
            "status_after": status2, "resumed": resumed.get("resumed"),
            "repair": fixed, "events_before": ev1, "events_after": ev2}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="D:/DSH/coordinator_recovery.json")
    ns = ap.parse_args()
    rows = []

    def repair_missing(pid):
        (PATHS.WORKSPACE / "missing.md").write_text("now exists\n", encoding="utf-8")
        return True

    rows.append(run_case("missing_file", [
        {"text": "读 missing.md", "action": "read_text", "path": "missing.md",
         "verify": {"file_exists": "missing.md"}}
    ], repair_missing, "读 missing.md 并报告"))

    def repair_content(pid):
        (PATHS.WORKSPACE / "content.md").write_text("expected\n", encoding="utf-8")
        return True

    def seed_content():
        (PATHS.WORKSPACE / "content.md").write_text("wrong\n", encoding="utf-8")

    rows.append(run_case("content_mismatch", [
        {"text": "读 content.md 并确认 expected", "action": "read_text", "path": "content.md",
         "verify": {"file_exists": "content.md", "file_contains": {"path": "content.md", "text": "expected"}}}
    ], repair_content, "确认 content.md 包含 expected", seed=seed_content))

    # interruption: two steps, run first only, reload DB, run second
    plan = U.coordinator_start("中断恢复", [
        {"text": "读 a.txt", "action": "read_text", "path": "a.txt"},
        {"text": "读 b.txt", "action": "read_text", "path": "b.txt"},
    ])
    (PATHS.WORKSPACE / "a.txt").write_text("alpha\n", encoding="utf-8")
    (PATHS.WORKSPACE / "b.txt").write_text("beta\n", encoding="utf-8")
    U.coordinator_step(plan["id"], parallel=False)
    tr1, ev1 = events(plan["id"])
    before = [s.get("status") for s in tr1["steps"]]
    importlib.reload(JR)
    JR.DB_PATH = TMP / "jobs.db"
    U.coordinator_step(plan["id"], parallel=False)
    tr2, ev2 = events(plan["id"])
    rows.append({"name": "interruption", "plan": plan["id"], "status_before": before,
                 "status_after": [s.get("status") for s in tr2["steps"]],
                 "events_before": ev1, "events_after": ev2})

    p = pathlib.Path(ns.out); p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"cases": rows}, ensure_ascii=False, indent=2), encoding="utf-8")
    for r in rows:
        print(r["name"], r["status_before"], "->", r["status_after"], "events", len(r["events_after"]))
    print("saved", p)


if __name__ == "__main__":
    main()
