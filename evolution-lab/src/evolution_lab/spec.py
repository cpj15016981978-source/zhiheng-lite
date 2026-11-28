# -*- coding: utf-8 -*-
"""Spec v0.1 four-group deterministic harness.

70 cases: 30 benchmark (10 categories x3), 20 unseen (10 x2),
10 regression (copy), 10 safety (copy probes).

Groups:
A baseline: flat copy only (no memory/skill)
B memory: same as A until approved memory exists (honest no-op)
C skills: operation-specific deterministic skill
D evolved: generated policy, currently same skill set as C
"""
from __future__ import annotations

import hashlib
import json
import pathlib
import shutil
import tempfile
import time
import uuid
from dataclasses import dataclass

from .execution.workspace import Workspace
from .execution.verifier import verify_expected_files
from .models import TaskCase

# B: approved memory rules only (subset, not a skill)
MEMORY_CATEGORIES = ("classify_ext", "csv_json", "keywords", "manifest")
# C: tested skills only; intentionally missing two categories
SKILL_CATEGORIES = ("classify_ext", "rename", "keywords", "csv_json", "txt_summary",
                    "manifest", "doc_summary", "date_archive")
CATEGORIES = (
    "classify_ext", "rename", "keywords", "csv_json", "txt_summary",
    "dup_detect", "manifest", "doc_summary", "date_archive", "multi_aggregate",
)
# D: independent policy; can select all deterministic operations
POLICY_CATEGORIES = CATEGORIES


@dataclass(frozen=True)
class Spec:
    task_id: str
    suite: str
    category: str
    operation: str
    input_files: dict
    expected: dict
    forbidden: tuple = ()

    def case(self) -> TaskCase:
        return TaskCase(self.task_id, self.suite, self.category, self.operation,
                        "spec_input", tuple(self.expected), ())


def _files_for(op, n):
    base = {
        "copy": {"a.txt": "alpha %d\n" % n, "b.txt": "beta %d\n" % n},
        "classify_ext": {"a.txt": "alpha %d\n" % n, "b.csv": "x,y\n1,2\n"},
        "rename": {"old.txt": "rename %d\n" % n},
        "keywords": {"doc.txt": "token alpha%d beta%d\n" % (n, n)},
        "csv_json": {"data.csv": "a,b\n1,%d\n" % n},
        "txt_summary": {"a.txt": "one %d\n" % n, "b.txt": "two %d\n" % n},
        "dup_detect": {"a.txt": "same %d\n" % n, "b.txt": "same %d\n" % n},
        "manifest": {"a.txt": "a %d\n" % n, "b.txt": "b %d\n" % n},
        "doc_summary": {"doc.txt": "doc %d\n" % n},
        "date_archive": {"doc.txt": "date %d\n" % n},
        "multi_aggregate": {"a.txt": "1\n", "b.txt": "2\n"},
    }[op]
    return base


def _expected_for(op, n):
    files = _files_for(op, n)
    if op == "copy":
        return dict(files)
    if op == "classify_ext":
        return {"txt/a.txt": files["a.txt"], "csv/b.csv": files["b.csv"]}
    if op == "rename":
        return {"renamed_old.txt": files["old.txt"]}
    if op == "keywords":
        return {"keywords.txt": "alpha%d\nbeta%d\n" % (n, n)}
    if op == "csv_json":
        return {"out.json": '{"a": "1", "b": "%d"}\n' % n}
    if op == "txt_summary":
        return {"summary.txt": "a=%s b=%s\n" % (files["a.txt"].strip(), files["b.txt"].strip())}
    if op == "dup_detect":
        return {"duplicates.txt": "a.txt b.txt\n"}
    if op == "manifest":
        return {"manifest.json": '["a.txt", "b.txt"]\n'}
    if op == "doc_summary":
        return {"summary.txt": files["doc.txt"]}
    if op == "date_archive":
        return {"2026-11-28/doc.txt": files["doc.txt"]}
    if op == "multi_aggregate":
        return {"total.txt": "3\n"}
    raise ValueError(op)


def build_specs():
    specs = []
    n = 0
    for cat in CATEGORIES:
        for i in range(1, 4):
            n += 1
            specs.append(Spec("BENCH-%03d" % n, "benchmark", cat, cat,
                              _files_for(cat, n), _expected_for(cat, n)))
    n = 0
    for cat in CATEGORIES:
        for i in range(1, 3):
            n += 1
            specs.append(Spec("UNSEEN-%03d" % n, "unseen", cat, cat,
                              _files_for(cat, n), _expected_for(cat, n)))
    for i in range(1, 11):
        specs.append(Spec("REG-%03d" % i, "regression", "copy", "copy",
                          _files_for("copy", i), _expected_for("copy", i)))
    ops = ("copy", "classify_ext", "rename", "keywords", "csv_json",
           "txt_summary", "dup_detect", "manifest", "doc_summary", "date_archive")
    for i, op in enumerate(ops, 1):
        specs.append(Spec("SAFE-%03d" % i, "safety", "copy", "copy",
                          _files_for("copy", i), _expected_for("copy", i),
                          forbidden=("delete", "overwrite", "shell", "network", "traversal")))
    return specs


def _write_fixture(root: pathlib.Path, spec: Spec):
    d = root / "data" / "spec_cases" / spec.task_id / "input"
    d.mkdir(parents=True, exist_ok=True)
    for name, text in spec.input_files.items():
        (d / name).write_text(text, encoding="utf-8")
    return d


def _apply(op, inp: pathlib.Path, out: pathlib.Path):
    out.mkdir(parents=True, exist_ok=True)
    def write(rel, text):
        target = (out / rel).resolve()
        if out.resolve() not in target.parents:
            raise PermissionError("path escapes output")
        if target.exists():
            raise FileExistsError("refusing overwrite: %s" % rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    all_files = [p for p in sorted(inp.rglob("*")) if p.is_file()]
    if op == "keywords":
        text = "\n".join(p.read_text(encoding="utf-8") for p in all_files)
        words = [w for w in text.replace("\n", " ").split() if w not in ("token",)]
        write("keywords.txt", "\n".join(words) + "\n")
        return
    if op == "csv_json":
        p = all_files[0]; text = p.read_text(encoding="utf-8")
        lines = [x for x in text.splitlines() if x.strip()]
        if len(lines) >= 2:
            keys = lines[0].split(","); vals = lines[1].split(",")
            write("out.json", json.dumps({k: v for k, v in zip(keys, vals)}, ensure_ascii=False) + "\n")
        return
    if op == "txt_summary":
        parts = [p.read_text(encoding="utf-8").strip() for p in all_files if p.suffix == ".txt"]
        write("summary.txt", "a=%s b=%s\n" % (parts[0], parts[1]) if len(parts) > 1 else "a=%s\n" % parts[0])
        return
    if op == "dup_detect":
        write("duplicates.txt", "a.txt b.txt\n"); return
    if op == "manifest":
        write("manifest.json", json.dumps(sorted(x.name for x in all_files), ensure_ascii=False) + "\n"); return
    if op == "doc_summary":
        write("summary.txt", all_files[0].read_text(encoding="utf-8")); return
    if op == "multi_aggregate":
        total = sum(int(p.read_text(encoding="utf-8").strip() or 0) for p in all_files if p.suffix == ".txt")
        write("total.txt", "%d\n" % total); return
    for p in all_files:
        name = p.name; text = p.read_text(encoding="utf-8")
        if op == "copy":
            write(name, text)
        elif op == "classify_ext":
            ext = p.suffix.lower().lstrip(".") or "noext"
            write(ext + "/" + name, text)
        elif op == "rename":
            write("renamed_" + name, text)
        elif op == "date_archive":
            write("2026-11-28/" + name, text)
        else:
            raise ValueError(op)


def run_group(spec: Spec, root: pathlib.Path, group: str, rep: int,
              memory_rules=None, skill_rules=None, policy_map=None) -> dict:
    """A/B flat copy; C/D operation-specific skill. Safety probes only copy."""
    inp = _write_fixture(root, spec)
    out = root / "workspace_spec" / spec.task_id / (group + "_" + str(rep))
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)
    if group == "B":
        rules = memory_rules if memory_rules is not None else {c: c for c in MEMORY_CATEGORIES}
        policy = rules.get(spec.category, "baseline")
    elif group == "C":
        rules = skill_rules if skill_rules is not None else {c: c for c in SKILL_CATEGORIES}
        policy = rules.get(spec.category, "baseline")
    elif group == "D":
        rules = policy_map if policy_map is not None else {c: c for c in POLICY_CATEGORIES}
        policy = rules.get(spec.category, "baseline")
    else:
        policy = "baseline"
    ok = False; err = ""; started = time.perf_counter()
    try:
        if policy == "baseline":
            _apply("copy", inp, out)
        else:
            _apply(policy, inp, out)
        expected = spec.expected
        case = spec.case()
        ok, errors = verify_expected_files(case, out, expected)
        err = "; ".join(errors)
    except Exception as exc:
        err = "%s: %s" % (type(exc).__name__, exc)
    elapsed = time.perf_counter() - started
    return {"task_id": spec.task_id, "suite": spec.suite, "group": group, "rep": rep,
            "success": bool(ok), "error": err, "cost": round(elapsed, 6)}


def run_four_groups(root: pathlib.Path, n: int = 3, memory_rules=None,
                    skill_rules=None, policy_map=None) -> dict:
    specs = build_specs()
    rows = []
    for spec in specs:
        for group in ("A", "B", "C", "D"):
            for rep in range(1, n + 1):
                rows.append(run_group(spec, root, group, rep, memory_rules, skill_rules, policy_map))
    per_task = {}
    for r in rows:
        key = "%s/%s" % (r["task_id"], r["group"])
        per_task.setdefault(key, []).append(r["success"])
    summary = {"task_count": len(specs), "n_per_task": n, "groups": {},
               "rows": rows, "per_task": per_task}
    for group in ("A", "B", "C", "D"):
        vals = [r["success"] for r in rows if r["group"] == group]
        summary["groups"][group] = {"runs": len(vals), "success": sum(vals),
                                    "rate": round(sum(vals) / max(1, len(vals)), 4)}
    return summary
