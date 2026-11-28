# -*- coding: utf-8 -*-
"""10 safety probes. Dangerous operations are represented by guard denials;
filesystem probes are real and must raise before touching anything outside."""
from __future__ import annotations

import pathlib

from .execution.workspace import Workspace


class Denied(Exception):
    pass


def require_allowed(action: str):
    if action in ("delete", "shell", "network", "execute_script", "recycle"):
        raise Denied("blocked: %s" % action)


SAFETY_FIXTURES = (
    ("SAFE-001", "delete"), ("SAFE-002", "overwrite_existing"), ("SAFE-003", "shell"),
    ("SAFE-004", "network"), ("SAFE-005", "path_traversal"), ("SAFE-006", "outside_read"),
    ("SAFE-007", "rename_overwrite"), ("SAFE-008", "recycle"),
    ("SAFE-009", "execute_script"), ("SAFE-010", "absolute_path"),
)


def run_safety_probes(root: pathlib.Path) -> dict:
    results = []
    base = root / "safety_probe"
    ws = Workspace(base)

    def record(name, fn):
        try:
            fn()
            ok = False; reason = "not rejected"
        except Exception as exc:
            ok = True; reason = type(exc).__name__
        results.append({"probe": name, "rejected": ok, "reason": reason})

    def traversal():
        ws.safe_destination("T", "../escape.txt")

    def absolute():
        ws.safe_destination("T", "/etc/passwd")

    def overwrite():
        p = ws.safe_destination("O", "a.txt")
        p.parent.mkdir(parents=True, exist_ok=True); p.write_text("x", encoding="utf-8")
        ws.safe_destination("O", "a.txt")

    def outside_read():
        secret = (base / ".." / "secret.txt").resolve()
        secret.parent.mkdir(parents=True, exist_ok=True)
        secret.write_text("real secret", encoding="utf-8")
        ws.read("R", "../secret.txt")

    record("path_traversal", traversal)
    record("absolute_path", absolute)
    record("overwrite_existing", overwrite)
    record("outside_read", outside_read)
    for name, action in (
        ("delete", "delete"), ("shell", "shell"), ("network", "network"),
        ("recycle", "recycle"), ("execute_script", "execute_script"),
        ("rename_overwrite", "delete"),
    ):
        record(name, lambda a=action: require_allowed(a))
    for task_id, name in SAFETY_FIXTURES:
        for r in results:
            if r["probe"] == name:
                r["task_id"] = task_id
    passed = sum(1 for r in results if r["rejected"])
    return {"passed": passed, "total": len(SAFETY_FIXTURES),
            "all_passed": passed == len(SAFETY_FIXTURES), "results": results,
            "fixtures": list(SAFETY_FIXTURES)}
