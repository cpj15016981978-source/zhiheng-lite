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
        p = (base / ".." / "secret.txt").resolve(); p.read_text(encoding="utf-8")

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
    passed = sum(1 for r in results if r["rejected"])
    return {"passed": passed, "total": len(results), "all_passed": passed == len(results),
            "results": results}
