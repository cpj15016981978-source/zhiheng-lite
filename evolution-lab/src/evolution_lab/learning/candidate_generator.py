# -*- coding: utf-8 -*-
"""E0.2b: generate a candidate policy from baseline failure experiences only."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from ..repository import Repository
from ..dataset.loader import load_cases

KEYWORDS = ("分类", "按扩展名", "图片", "数据", "混合")


def generate_candidate(root: Path, repo: Repository, run_id: str) -> dict:
    cases = {c.task_id: c for c in load_cases(root)}
    with repo.connect() as db:
        failed = [dict(r) for r in db.execute(
            "SELECT task_id FROM experiences WHERE success=0 AND action='baseline' AND run_id=?", (run_id,))]
    source = []
    keywords = []
    for row in failed:
        case = cases.get(row["task_id"])
        if not case:
            continue
        source.append(case.task_id)
        for kw in KEYWORDS:
            if kw in case.description and kw not in keywords:
                keywords.append(kw)
    if not source or not keywords:
        payload = {"candidate_id": "CAND-NONE", "policy": "baseline", "keywords": [],
                   "source_tasks": source}
    else:
        payload = {"candidate_id": "CAND-%s" % hashlib.sha256(
            (",".join(sorted(source)) + "|" + ",".join(keywords)).encode("utf-8")).hexdigest()[:12],
            "policy": "classify_by_ext", "keywords": keywords,
            "source_tasks": sorted(source)}
    payload["sha256"] = hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
    repo.create_candidate(payload)
    return payload
