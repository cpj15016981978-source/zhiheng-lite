# -*- coding: utf-8 -*-
"""Capability registry: one card per core capability, skill and tool.

This is part of pai core, not a separate service. It is read-only and does not
execute capabilities.
"""
from __future__ import annotations

import ast
import json
import pathlib

from pai import paths

CAPABILITY = {
    "name": "能力登记表",
    "switch_env": "PAI_CAPABILITY_REGISTRY",
    "default_on": False,
    "stores_user_text": False,
    "network": False,
    "degrade": "读取失败=返回空表并报错；不执行任何能力",
    "approval": "未获单独批准：只读登记表，默认关；由 /capabilities 显式打开",
}

ROOT = pathlib.Path(__file__).resolve().parent

# Routing metadata lives with the registry, not as a second hardcoded switchboard
# in capability_router.py. The ids point at real core modules.
ROUTE_RULES = (
    {"id": "pai.office_gen", "handler": "office", "confidence": 0.88,
     "pattern": r"(做|生成|写).{0,12}(Word|word|文档|PPT|ppt|演示|Excel|excel|表格)",
     "reason": "明确要求生成 Word/PPT/Excel"},
    {"id": "pai.daily_brief", "handler": "brief", "confidence": 0.92,
     "pattern": r"(今日简报|今天的简报|今日要事|今天要事)",
     "reason": "明确问今日简报"},
    {"id": "pai.memory", "handler": "memory", "confidence": 0.90,
     "pattern": r"(查记忆|记忆里)",
     "reason": "明确查记忆"},
    {"id": "pai.roi", "handler": "roi", "confidence": 0.85,
     "pattern": r"(时间账本|省了多少|省了多少时间|作业统计|roi)", "flags": "i",
     "reason": "明确问时间账本"},
    {"id": "pai.file_tools", "handler": "files", "confidence": 0.86,
     "pattern": r"(列文件|列目录|看看工作区|读文件|打开文件|写草稿|保存草稿|搜文件)",
     "reason": "明确操作工作区文件"},
)
_QUESTION = r"(能不能|可不可以|会不会|能否|可以吗|怎么做|如何|吗[？?]?$)"


def route_hits(text):
    import re
    q = str(text or "").strip()
    if not q:
        return []
    flags = re.I
    hits = []
    for rule in ROUTE_RULES:
        if rule["handler"] == "office" and re.search(_QUESTION, q):
            continue
        if re.search(rule["pattern"], q, flags):
            hits.append({"name": rule["handler"], "query": q,
                         "confidence": rule["confidence"], "reason": rule["reason"],
                         "capability_id": rule["id"]})
    return hits


def _scan_modules():
    cards = []
    for p in sorted(ROOT.glob("*.py")):
        try:
            tree = ast.parse(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        for node in tree.body:
            if not isinstance(node, ast.Assign):
                continue
            if not any(isinstance(t, ast.Name) and t.id == "CAPABILITY" for t in node.targets):
                continue
            try:
                data = ast.literal_eval(node.value)
            except Exception:
                continue
            if not isinstance(data, dict):
                continue
            cards.append({
                "id": "pai.%s" % p.stem,
                "kind": "module",
                "name": str(data.get("name") or p.stem),
                "description": str(data.get("degrade") or ""),
                "switch_env": str(data.get("switch_env") or ""),
                "default_on": bool(data.get("default_on")),
                "stores_user_text": bool(data.get("stores_user_text")),
                "network": bool(data.get("network")),
                "approval": str(data.get("approval") or ""),
                "source": "pai/%s" % p.name,
                "permissions": [],
                "health": "registered",
                "risk": "high" if data.get("network") else ("medium" if data.get("stores_user_text") else "low"),
            })
    return cards


def _scan_skills():
    try:
        from pai.skill_library import SkillLibrary
        lib = SkillLibrary(include_builtin=True)
        cards = []
        for d, builtin in lib._dirs():
            try:
                s = lib._read(d, builtin)
            except Exception:
                continue
            cards.append({
                "id": "skill.%s" % s.get("name"),
                "kind": "skill",
                "name": str(s.get("name") or d.name),
                "description": str(s.get("description") or ""),
                "switch_env": "PAI_SKILLS",
                "default_on": False,
                "stores_user_text": False,
                "network": False,
                "approval": "builtin" if builtin else str(s.get("approved_by") or ""),
                "source": str(d),
                "permissions": list(s.get("permissions") or []),
                "health": "registered",
                "risk": "low",
                "builtin": bool(builtin),
            })
        return cards
    except Exception:
        return []


def list_capabilities(kind=None, q=""):
    cards = _scan_modules() + _scan_skills()
    q = str(q or "").strip().lower()
    if kind:
        cards = [c for c in cards if c["kind"] == kind]
    if q:
        cards = [c for c in cards if q in (c["name"] + " " + c["description"] + " " + c["source"]).lower()]
    return sorted(cards, key=lambda c: (c["kind"], c["id"]))


def overview():
    cards = list_capabilities()
    return {"total": len(cards),
            "modules": sum(1 for c in cards if c["kind"] == "module"),
            "skills": sum(1 for c in cards if c["kind"] == "skill"),
            "network": sum(1 for c in cards if c["network"]),
            "stores_user_text": sum(1 for c in cards if c["stores_user_text"]),
            "cards": cards}
