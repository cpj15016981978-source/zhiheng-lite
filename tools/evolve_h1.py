# -*- coding: utf-8 -*-
"""H1 小实验：固定 4B，经验库能否改善未见文件任务的计划与执行。

不是 SFT；经验来自 seen 任务的 trajectory/verifier，存进 Memory.agent_experiences。
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import re
import sys
import tempfile
import time
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
TMP = pathlib.Path(tempfile.mkdtemp(prefix="zhiheng-h1-"))
os.environ["PAI_DATA_DIR"] = str(TMP)
os.environ["PAI_JOB_RUNNER"] = "on"
os.environ["PAI_JOB_WORKER"] = "on"
os.environ["PAI_OFFLINE"] = "1"
(TMP / ".migrated").write_text("new", encoding="ascii")
sys.path.insert(0, str(ROOT))

from pai import job_runner as JR  # noqa: E402
from pai import unified as U  # noqa: E402
from pai import paths as PATHS  # noqa: E402
from pai.memory import Memory  # noqa: E402

JR.DB_PATH = TMP / "jobs.db"
PATHS.WORKSPACE = TMP / "workspace"
PATHS.WORKSPACE.mkdir(parents=True, exist_ok=True)
MEM = Memory(str(TMP / "memory.db"))

FILES = {
    "a.txt": "alpha\n", "b.txt": "beta\n",
    "report.md": "# 报告\n本周完成审批链修复。\n",
    "notes.md": "# 笔记\n- M-9\n- token\n",
    "data.csv": "a,1\nb,2\n",
    "meeting.md": "# 会议\n先做验收。\n",
    "docs/plan.md": "# 计划\n1. token\n2. trace\n",
    "inbox/mail.md": "# 邮件\n交期。\n",
    "inbox/todo.md": "# 待办\n回信。\n",
    "records.txt": "周一 10\n周二 12\n",
}
for rel, text in FILES.items():
    p = PATHS.WORKSPACE / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")

SCHEMA = {
    "type": "object", "required": ["goal", "steps"],
    "properties": {
        "goal": {"type": "string"},
        "steps": {"type": "array", "minItems": 1, "maxItems": 8,
                  "items": {"type": "object", "required": ["id", "action", "description"],
                            "properties": {
                                "id": {"type": "string"},
                                "action": {"enum": ["read_text", "list_dir", "summarize_file", "agent_step"]},
                                "description": {"type": "string"},
                                "path": {"type": "string"},
                                "depends_on": {"type": "array", "items": {"type": "string"}}}}}}}
ALLOWED = set(SCHEMA["properties"]["steps"]["items"]["properties"]["action"]["enum"])
MANIFEST = sorted(str(p.relative_to(PATHS.WORKSPACE)).replace("\\", "/")
                  for p in PATHS.WORKSPACE.rglob("*") if p.is_file())

PROMPT = """你是知衡的协调者。只输出 JSON：
{"goal":"...","steps":[{"id":"s1","action":"read_text|list_dir|summarize_file|agent_step","description":"...","path":"...","depends_on":[]}]}
规则：
- 读文件内容用 read_text；看目录用 list_dir；摘要用 summarize_file；生成/判断才用 agent_step。
- 只使用清单里的路径；不要发明 shell。
- 1-6 步；depends_on 只引用前面的 id。
- 参考动作只用于选择动作，不是文本模板；不要照抄任何经验句子或路径。
可用路径：
%s
%s
目标：%s
"""

SEEN = [
    ("读 a", "读取 a.txt", ["read_text"]),
    ("列根", "列出 workspace 根目录", ["list_dir"]),
    ("读 b", "读取 b.txt", ["read_text"]),
    ("读报告", "读取 report.md", ["read_text"]),
    ("读笔记", "读取 notes.md", ["read_text"]),
    ("读计划", "读取 docs/plan.md", ["read_text"]),
    ("列 docs", "列出 docs 目录", ["list_dir"]),
    ("读邮件", "读取 inbox/mail.md", ["read_text"]),
    ("读待办", "读取 inbox/todo.md", ["read_text"]),
    ("读 CSV", "读取 data.csv", ["read_text"]),
    ("a+b", "读取 a.txt 和 b.txt", ["read_text"]),
    ("根+README", "列出根目录并读取 records.txt", ["list_dir", "read_text"]),
    ("docs+plan", "列出 docs 并读取 docs/plan.md", ["list_dir", "read_text"]),
    ("两邮件", "读取 inbox/mail.md 和 inbox/todo.md", ["read_text"]),
    ("读会议", "读取 meeting.md", ["read_text"]),
    ("读三份", "读取 notes.md、report.md、meeting.md", ["read_text"]),
    ("根+报告", "列出根目录并读取 report.md", ["list_dir", "read_text"]),
    ("docs+笔记", "列出 docs 并读取 notes.md", ["list_dir", "read_text"]),
    ("a+b+notes", "读取 a.txt、b.txt、notes.md", ["read_text"]),
    ("inbox 列", "列出 inbox 目录", ["list_dir"]),
]
UNSEEN = [
    ("u01", "读取 records.txt 的内容", ["read_text"]),
    ("u02", "列出 workspace 下的文件", ["list_dir"]),
    ("u03", "读取 docs/plan.md 的计划", ["read_text"]),
    ("u04", "读取 data.csv 的全部行", ["read_text"]),
    ("u05", "读取 meeting.md 的会议内容", ["read_text"]),
    ("u06", "读取 inbox/todo.md 的待办", ["read_text"]),
    ("u07", "读取 report.md 和 notes.md", ["read_text"]),
    ("u08", "列出 docs 目录并读取 docs/plan.md", ["list_dir", "read_text"]),
    ("u09", "列出 inbox 并读取 inbox/mail.md", ["list_dir", "read_text"]),
    ("u10", "读取 a.txt 和 records.txt", ["read_text"]),
    ("u11", "读取 b.txt 和 meeting.md", ["read_text"]),
    ("u12", "列出根目录并读取 data.csv", ["list_dir", "read_text"]),
    ("u13", "读取 notes.md 和 report.md", ["read_text"]),
    ("u14", "读取 docs/plan.md 和 meeting.md", ["read_text"]),
    ("u15", "列出 docs 目录", ["list_dir"]),
    ("u16", "读取 inbox/mail.md 和 inbox/todo.md", ["read_text"]),
    ("u17", "读取 report.md、meeting.md、notes.md", ["read_text"]),
    ("u18", "列出根目录并读取 a.txt", ["list_dir", "read_text"]),
    ("u19", "读取 data.csv 和 records.txt", ["read_text"]),
    ("u20", "列出 inbox 并读取 inbox/todo.md", ["list_dir", "read_text"]),
]


def tokens(s):
    return set(re.findall(r"[a-z0-9_]+|[\u4e00-\u9fff]{2,}", str(s).lower()))


def ask(model, goal, experiences=""):
    body = {"model": model, "stream": False, "format": SCHEMA,
            "messages": [{"role": "user", "content": PROMPT % (
                "\n".join("- " + x for x in MANIFEST), experiences, goal)}],
            "options": {"temperature": 0, "num_ctx": 4096, "num_predict": 400}}
    req = urllib.request.Request("http://127.0.0.1:11434/api/chat",
                                 data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=180) as r:
        d = json.loads(r.read().decode("utf-8"))
    return str((d.get("message") or {}).get("content") or "")


def evaluate_plan(raw, expected):
    try:
        obj = json.loads(raw)
    except Exception as e:
        return {"ok": False, "reason": "json: %s" % e, "actions": []}
    steps = obj.get("steps") if isinstance(obj, dict) else None
    if not isinstance(steps, list) or not steps:
        return {"ok": False, "reason": "steps", "actions": []}
    actions = [str(s.get("action")) for s in steps if isinstance(s, dict)]
    if not set(actions).issubset(ALLOWED):
        return {"ok": False, "reason": "bad action", "actions": actions}
    if not set(expected).issubset(set(actions)):
        return {"ok": False, "reason": "missing expected", "actions": actions}
    if any(a == "agent_step" for a in actions):
        return {"ok": False, "reason": "agent_step not executed in H1", "actions": actions}
    return {"ok": True, "reason": "", "actions": actions, "steps": steps}


def fix_path(p):
    p = str(p or "").strip().replace("\\", "/")
    if p in ("", "/", ".", "./", "workspace", "workspace/", "/workspace", "/workspace/"):
        return "."
    if p.startswith("/workspace/"):
        return p[len("/workspace/"):]
    if p.startswith("workspace/"):
        return p[len("workspace/"):]
    return p


def run_task(model, goal, expected, experiences=""):
    t0 = time.time()
    err = ""
    try:
        raw = ask(model, goal, experiences)
        ev = evaluate_plan(raw, expected)
    except Exception as e:
        raw, ev = "", {"ok": False, "reason": "%s: %s" % (type(e).__name__, e), "actions": []}
    if not ev.get("ok"):
        return {"goal": goal, "ok": False, "reason": ev.get("reason"), "actions": ev.get("actions"),
                "trajectory": None, "seconds": round(time.time() - t0, 1), "raw": raw[:800]}
    try:
        steps = []
        for raw_step in ev["steps"]:
            d = dict(raw_step)
            d["path"] = fix_path(d.get("path"))
            if d.get("action") == "read_text" and d["path"] != ".":
                d["verify"] = {"file_exists": d["path"]}
            steps.append(d)
        plan = U.coordinator_start(goal, steps)
        U.coordinator_step(plan["id"], parallel=True)
        tr = JR.trajectory(plan["id"])
        done = all(s.get("status") == "done" for s in (tr.get("steps") or []))
        verified = sum(1 for s in tr.get("steps") or [] for e in s.get("events") or []
                       if e.get("type") == "verified" and (e.get("payload") or {}).get("ok"))
        read_steps = sum(1 for s in tr.get("steps") or [] if s.get("input", {}).get("action") == "read_text")
        ver_ok = verified >= read_steps
        return {"goal": goal, "ok": bool(done and ver_ok), "reason": "" if done and ver_ok else "exec/verifier",
                "actions": ev["actions"], "trajectory": tr, "verified": verified,
                "seconds": round(time.time() - t0, 1), "raw": raw[:800]}
    except Exception as e:
        return {"goal": goal, "ok": False, "reason": "%s: %s" % (type(e).__name__, e),
                "actions": ev.get("actions"), "trajectory": None,
                "seconds": round(time.time() - t0, 1), "raw": raw[:800]}


def lesson(goal, actions):
    return "目标：%s；成功动作顺序：%s；读文件用 read_text，列目录用 list_dir，路径从清单选" % (
        goal, " → ".join(actions))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default="qwen3-4b-instruct:latest")
    ap.add_argument("--out", default="D:/DSH/evolve_h1.json")
    ap.add_argument("--limit", type=int, default=0)
    ns = ap.parse_args()
    seen = SEEN[:ns.limit] if ns.limit else SEEN
    unseen = UNSEEN[:ns.limit] if ns.limit else UNSEEN

    seen_rows = []
    for tid, goal, expected in seen:
        row = run_task(ns.model, goal, expected)
        row["task_id"] = tid
        seen_rows.append(row)
        print("SEEN", tid, row["ok"], row["reason"], row["seconds"], flush=True)
        if row["ok"]:
            MEM.record_experience(tid, goal, "succeeded", ",".join(row["actions"]),
                                  {"verified": row.get("verified", 0)},
                                  "", confidence=0.8)
    experiences = MEM.recall_experiences("", 50)

    def experience_for(goal):
        """v0.2 action-only：只给成功动作序列，不给长句/路径/原文。"""
        q = tokens(goal)
        scored = []
        for e in experiences:
            score = len(q & tokens(e.get("goal", "")))
            if score:
                scored.append((score, e))
        scored.sort(key=lambda x: -x[0])
        if not scored:
            return ""
        lines = []
        for _s, e in scored[:3]:
            acts = [x for x in str(e.get("action") or "").split(",") if x]
            if acts:
                lines.append(" → ".join(acts))
        return ("\n参考动作（只作动作顺序，不要复制文字或路径）：\n" +
                "\n".join("- " + x for x in lines)) if lines else ""

    base_rows, exp_rows = [], []
    for tid, goal, expected in unseen:
        b = run_task(ns.model, goal, expected)
        b["task_id"] = tid
        base_rows.append(b)
        print("BASE", tid, b["ok"], b["reason"], b["seconds"], flush=True)
        x = run_task(ns.model, goal, expected, experience_for(goal))
        x["task_id"] = tid
        exp_rows.append(x)
        print("EXP ", tid, x["ok"], x["reason"], x["seconds"], flush=True)

    def rate(rows):
        return round(sum(1 for r in rows if r["ok"]) / max(1, len(rows)), 4)
    summary = {"model": ns.model, "seen": len(seen_rows), "unseen": len(unseen),
               "experiences": len(experiences), "baseline_rate": rate(base_rows),
               "experience_rate": rate(exp_rows), "baseline": base_rows,
               "experience": exp_rows, "seen_rows": seen_rows}
    print(json.dumps({k: v for k, v in summary.items() if k not in ("baseline", "experience", "seen_rows")},
                     ensure_ascii=False, indent=2))
    p = pathlib.Path(ns.out); p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print("saved", p)


if __name__ == "__main__":
    main()
