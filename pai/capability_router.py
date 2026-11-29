# -*- coding: utf-8 -*-
"""能力路由：把“点菜单”变成“说出来”，能力本身不新开页面。"""
from __future__ import annotations

import pathlib
import re

CAPABILITY = {
    "name": "能力路由",
    "switch_env": "PAI_CAPABILITY_ROUTER",
    "default_on": True,
    "stores_user_text": False,
    "network": False,
    "degrade": "无匹配=返回 None 交给普通对话；能力失败=明确报错，不伪造结果",
    "approval": "ADR-046：本地只读路由，不新增开关",
}

MEMORY = re.compile(r"(查记忆|记忆里)")
ROI = re.compile(r"(时间账本|省了多少|省了多少时间|作业统计|roi)", re.I)
BRIEF = re.compile(r"(今日简报|今天的简报|今日要事|今天要事)")
OFFICE = re.compile(r"(做|生成|写).{0,12}(Word|word|文档|PPT|ppt|演示|Excel|excel|表格)")
QUESTION = re.compile(r"(能不能|可不可以|会不会|能否|可以吗|怎么做|如何|吗[？?]?$)")
MIN_CONFIDENCE = 0.85
FILES = re.compile(r"(列文件|列目录|看看工作区|读文件|打开文件|写草稿|保存草稿|搜文件)")


def _hits(q):
    # Single source of routing metadata: pai/capability_registry.py
    from pai import capability_registry as CR
    return CR.route_hits(q)


def route(text):
    """返回命中能力；拿不准时返回 abstain（先问一句），不直接抢。"""
    q = str(text or "").strip()
    if not q:
        return None
    hits = _hits(q)
    if not hits:
        return None
    if len(hits) > 1:
        for h in hits:
            h["confidence"] = round(h["confidence"] - 0.25, 2)
        return {"name": "abstain", "query": q, "confidence": max(h["confidence"] for h in hits),
                "reason": "多个能力同时命中", "options": hits}
    best = hits[0]
    if best["confidence"] < MIN_CONFIDENCE:
        return {"name": "abstain", "query": q, "confidence": best["confidence"],
                "reason": "置信度低于阈值", "options": hits}
    return best


def _ask(cap):
    names = {"memory": "查记忆", "roi": "时间账本",
             "brief": "今日简报", "office": "生成 Office 文件"}
    labels = [names.get(h["name"], h["name"]) for h in cap.get("options") or []]
    if not labels:
        return "我不太确定你要做什么。你可以说：查书、查记忆、时间账本、生成 Office。"
    if len(labels) == 1:
        return "你是想%s吗？还是普通聊天？" % labels[0]
    return "我不确定你要哪个：%s。你选一个，或者直接说普通聊天。" % "、".join(labels)


def _clean(q, words):
    s = str(q or "")
    for w in words:
        s = s.replace(w, " ")
    return re.sub(r"\s+", " ", s).strip("，。！？? ")


def _fmt_memory(mem, q):
    rows = mem.recall(q, k=5) if mem is not None else []
    if not rows:
        return "记忆里没有找到相关条目。"
    lines = ["记忆里找到 %d 条：" % len(rows)]
    for r in rows[:5]:
        it = r.get("item") or {}
        if it.get("type") == "episode":
            lines.append("- 你说过：%s" % str(it.get("content") or "")[:160])
        else:
            lines.append("- %s %s = %s" % (it.get("subject"), it.get("predicate"), it.get("object")))
    return "\n".join(lines)


def _fmt_roi():
    from pai import roi as R
    s = R.summary()
    return ("时间账本：作业 %d，成功 %d；估时 %.1f 分，实际 %.1f 分，节省 %.1f 分。"
            % (s["count"], s["success"], s["estimated_minutes"],
               s["actual_minutes"], s["saved_minutes"]))


def _fmt_brief():
    from pai import daily_brief as D
    p = sorted(D.OUT.glob("brief-*.md"))[-1:] if D.OUT.is_dir() else []
    if not p:
        return "今天还没有简报。"
    return p[0].read_text(encoding="utf-8", errors="replace")[:4000]


class ApprovalRequired(RuntimeError):
    pass


def dispatch(text, mem=None, target=None):
    cap = route(text)
    if not cap:
        return None
    try:
        if cap["name"] == "abstain":
            body = _ask(cap)
        elif cap["name"] == "office":
            # The router may only produce a draft in the fixed output directory.
            # Formal workspace writes stay behind /files approval and never come here.
            if target not in (None, "", "draft"):
                raise ApprovalRequired("Office 正式写入必须走 /files 审批")
            from pai import office_gen as OG
            r = OG.generate(cap["query"])
            body = "已生成：\n%s\n类型：%s\n标题：%s" % (r["path"], r["kind"], r["title"])
        elif cap["name"] == "brief":
            body = _fmt_brief()
        elif cap["name"] == "memory":
            body = _fmt_memory(mem, cap["query"])
        elif cap["name"] == "roi":
            body = _fmt_roi()
        elif cap["name"] == "files":
            from pai import file_tools as FT
            q = cap["query"]
            if "写草稿" in q or "保存草稿" in q:
                raw = re.split(r"写草稿|保存草稿", q, 1)[-1].strip(" ：:")
                name, _, text = raw.partition("：")
                if not _:
                    name, _, text = raw.partition(":")
                body = "已写草稿：" + FT.write_draft(name or "draft.md", text)
            elif "读文件" in q or "打开文件" in q:
                rel = re.split(r"读文件|打开文件", q, 1)[-1].strip(" ：:")
                body = FT.read_file(rel)
            elif "搜文件" in q:
                qq = re.split(r"搜文件", q, 1)[-1].strip(" ：:")
                rows = FT.search(qq)
                body = "\n".join("- %s：%s" % (x["path"], x["snippet"][:120]) for x in rows) or "没有命中"
            else:
                rel = re.split(r"列文件|列目录|看看工作区", q, 1)[-1].strip(" ：:")
                body = "\n".join(FT.list_files(rel)) or "工作区为空"
        else:
            return None
    except ApprovalRequired:
        return {"response": "需要审批：Office 正式写入必须走 /files 审批；路由器只产生临时草稿。",
                "needs_approval": True, "trace": {
                    "capability": cap["name"], "capability_query": cap["query"],
                    "capability_confidence": cap.get("confidence"),
                    "capability_reason": cap.get("reason"), "approval": "files"}}
    except Exception as e:
        body = "能力执行失败：%s: %s" % (type(e).__name__, e)
    return {"response": body, "trace": {
        "capability": cap["name"], "capability_query": cap["query"],
        "capability_confidence": cap.get("confidence"), "capability_reason": cap.get("reason"),
        "is_recall": cap["name"] == "memory", "is_reason": False,
        "models": [], "cost": 0.0, "tokens": 0,
        "recalled": [], "culture_refs": [], "principles_used": [],
        "reflection": {}, "affect": None}}


def compose(text):
    """Return a safe multi-capability plan; only draft output is allowed here."""
    hits = _hits(text)
    names = [h["name"] for h in hits]
    if len(names) < 2:
        return None
    if "memory" in names and "office" in names:
        return {"plan": "memory->office", "steps": ["memory", "office"],
                "scope": "draft", "requires_approval": False,
                "reason": "先查记忆，再生成临时草稿；正式 workspace 写入仍走 /files 审批",
                "hits": hits}
    if "files" in names and "office" in names:
        return {"plan": "files->office", "steps": ["files", "office"],
                "scope": "draft", "requires_approval": False,
                "reason": "先读工作区，再生成临时草稿；正式 workspace 写入仍走 /files 审批",
                "hits": hits}
    return None
