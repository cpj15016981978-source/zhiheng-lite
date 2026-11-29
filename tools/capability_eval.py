# -*- coding: utf-8 -*-
"""Capability router/composition eval. Offline; no model or file writes."""
from __future__ import annotations

import json
import pathlib
import time

from pai import capability_router as C

CASES = [
    ("查记忆上次说的", "memory", None),
    ("时间账本省了多少", "roi", None),
    ("今日简报", "brief", None),
    ("写一份 Word 文档，标题：周报", "office", None),
    ("列工作区文件", "files", None),
    ("查记忆，再写一份 Word 文档", "abstain", "memory->office"),
    ("读文件，再生成 Excel 表格", "abstain", "files->office"),
    ("今天天气不错", None, None),
    ("你能不能写 PPT", None, None),
    ("查记忆 再查时间账本", "abstain", None),
]


def main():
    rows = []
    for text, expected, expected_plan in CASES:
        t0 = time.perf_counter()
        got = C.route(text)
        plan = C.compose(text)
        rows.append({
            "text": text,
            "route": got.get("name") if got else None,
            "expected": expected,
            "route_ok": (got.get("name") if got else None) == expected,
            "plan": plan.get("plan") if plan else None,
            "expected_plan": expected_plan,
            "plan_ok": (plan.get("plan") if plan else None) == expected_plan,
            "approval": bool(plan and plan.get("requires_approval")),
            "cost": 0.0,
            "ms": round((time.perf_counter() - t0) * 1000, 3),
        })
    route_rate = sum(r["route_ok"] for r in rows) / len(rows)
    plan_rate = sum(r["plan_ok"] for r in rows) / len(rows)
    report = {"cases": len(rows), "route_accuracy": round(route_rate, 4),
              "composition_accuracy": round(plan_rate, 4),
              "writes_requiring_approval": sum(r["approval"] for r in rows),
              "cost": 0.0, "rows": rows}
    out = pathlib.Path("reports/capability_eval.json")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    md = out.with_suffix(".md")
    md.write_text(
        "# Capability eval\n\n"
        "| Cases | Route accuracy | Composition accuracy | Approval plans | Cost |\n"
        "|---:|---:|---:|---:|---:|\n"
        "| %d | %.1f%% | %.1f%% | %d | 0 |\n" % (
            report["cases"], route_rate * 100, plan_rate * 100,
            report["writes_requiring_approval"]), encoding="utf-8")
    print(json.dumps({k: v for k, v in report.items() if k != "rows"}, ensure_ascii=False))


if __name__ == "__main__":
    main()
