# -*- coding: utf-8 -*-
"""同会话短期上下文（core batch item2）。

为什么单独一层：App 的三条生成路径（SSE 主回答 / 非流式回退 / 生成中追问）原先都对着
Orchestrator.handle，但短期对话轮次没有按会话构建——要么完全没有，要么只能靠
mem.recent_episodes() 看“全局最近几条”，那会把别的会话混进来。这个模块只负责一件事：
按显式 (profile, session_id) 边界，从 episodes 里取【本会话】最近的对话轮次，
带显式预算（条数 + 字数），并把“短期轮次”与“长期记忆开关”解耦。

边界（硬线，别放宽）：
  1. 没有有效 session_id → 不构建短期上下文；绝不回退到全局最近 episodes 或其它会话。
  2. 只读 session_id 完全相等、role ∈ {user, ai} 的行；不写库、不联网、不调模型。
  3. 预算显式：max_turns / max_chars 由调用方传入；模块默认值可审计、上限封顶。
  4. 长期记忆开关（long_term）只影响“是否呈现/是否启用长期记忆”，不影响短期轮次；
     关掉长期记忆时，本会话此前的轮次仍然可用。
  5. trace 只放计数与预算（session id 是本地不透明串），不放轮次原文。
"""
from __future__ import annotations

import os
import re

CAPABILITY = {
    "name": "同会话短期上下文",
    "switch_env": "PAI_SESSION_CONTEXT",
    "default_on": True,
    "stores_user_text": False,
    "network": False,
    "degrade": "无有效 session=不建短期上下文（不猜、不跨会话）；库/列读失败=空上下文，"
               "不阻塞主流程；PAI_SESSION_CONTEXT=off 一键退回纯长期记忆路径",
    "approval": "ADR-046：默认常开的本地上下文构建；开关仅作一键回退，缺省 on",
}

# 默认预算：6 条轮次 / 3000 字。显式写在这里，调用方必须传预算（见 DEFAULT_BUDGET）。
DEFAULT_MAX_TURNS = 6
DEFAULT_MAX_CHARS = 3000
# 上限封顶：调用方传再大也不越过，避免一轮把 prompt 撑爆。
MAX_TURNS_CAP = 50
MAX_CHARS_CAP = 20000
DEFAULT_BUDGET = {"max_turns": DEFAULT_MAX_TURNS, "max_chars": DEFAULT_MAX_CHARS}

# 段标题：改它等于改 prompt 契约，测试与排查都按这一个住址找。
SESSION_BLOCK_HEADER = "[本会话近期对话（同会话短期上下文，非长期记忆）]"

# 请求体里可以承载“会话标识”的字段（新客户端）：
#   session_id / sessionId            —— App 会话 id（chat.html 的 s.id）
#   conversation_id / conversationId  —— 会话同步快照里的 conversation id
# 只认这些明确字段，不从别处推导、不拿“最近一次会话”顶替。
PAYLOAD_SESSION_KEYS = ("session_id", "sessionId", "conversation_id", "conversationId")

MAX_SESSION_ID_LEN = 128
_SID_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._:\-]{0,127}\Z")
_ROLE_LABEL = {"user": "用户", "ai": "月白"}
_EPISODE_ROLES = ("user", "ai")


def enabled():
    """总开关：默认 on；显式 off/0/false/no 时一键退回旧路径（不建短期上下文）。"""
    v = (os.environ.get("PAI_SESSION_CONTEXT") or "on").strip().lower()
    return v not in ("0", "off", "false", "no")


def normalize_session_id(raw):
    """会话标识合法性：非空、≤128、白名单字符。非法一律 None（不修正、不推导）。"""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        raw = str(raw)
    if not isinstance(raw, str):
        return None
    sid = raw.strip()
    if not sid or len(sid) > MAX_SESSION_ID_LEN:
        return None
    if not _SID_RE.match(sid):
        return None
    return sid


def payload_session_id(payload):
    """从请求体取原始会话标识（可能非法；None 表示“没给”）。

    只取明确字段，取到第一个就返回——不做“没有就用最近会话”的猜测。
    """
    if not isinstance(payload, dict):
        return None
    for key in PAYLOAD_SESSION_KEYS:
        if key in payload:
            return payload.get(key)
    return None


def normalize_budget(value=None):
    """显式预算归一：非法值回默认，越界按上限/下限封顶。"""
    max_turns, max_chars = DEFAULT_MAX_TURNS, DEFAULT_MAX_CHARS
    if isinstance(value, dict):
        try:
            max_turns = int(value.get("max_turns", max_turns))
        except (TypeError, ValueError):
            pass
        try:
            max_chars = int(value.get("max_chars", max_chars))
        except (TypeError, ValueError):
            pass
    max_turns = max(1, min(MAX_TURNS_CAP, max_turns))
    max_chars = max(200, min(MAX_CHARS_CAP, max_chars))
    return {"max_turns": max_turns, "max_chars": max_chars}


def _normalize_profile(value):
    try:
        from . import profile as PF
        return PF.normalize(value)
    except Exception:  # noqa: BLE001  非法 profile 名 = 没有可用会话边界
        return None


def _load_session(mem, sid, limit):
    """一次查询同时取本会话最近 limit 行与总行数（COUNT OVER），返回 (rows,total)。

    旧实现先 SELECT COUNT(*) 再 SELECT ... LIMIT：同一条 session_id 扫两遍。
    窗口计数在整个过滤结果上算，不受 LIMIT 影响，因此 turns_in_store 语义不变；
    rows 仍是旧→新，角色过滤在 Python 侧保持原顺序/规则。None 表示读不了。
    """
    conn = getattr(mem, "conn", None)
    if conn is None:
        return None, None
    try:
        rows = conn.execute(
            "SELECT id, role, content, COUNT(*) OVER() AS store_total "
            "FROM episodes WHERE session_id=? ORDER BY id DESC LIMIT ?",
            (sid, int(limit))).fetchall()
    except Exception:  # noqa: BLE001  老库/坏库：当作没有，不阻塞
        return None, None
    total = 0
    out = []
    for r in rows:
        try:
            row_id, role, content = r["id"], r["role"], r["content"]
            total = int(r["store_total"] or 0)
        except (TypeError, IndexError):
            row_id, role, content = r[0], r[1], r[2]
            total = int(r[3] or 0)
        role = str(role or "")
        if role not in _EPISODE_ROLES:
            continue
        out.append({"id": int(row_id or 0), "role": role, "content": str(content or "")})
    if not rows:
        total = 0
    out.reverse()
    return out, total

def _trim_prior(rows, text, max_turns, max_chars, current_episode_id=None,
                current_persisted=None):
    """从新到旧按预算挑轮次；返回 (turns, chars, removed_current, truncated)。

    · 当前这句用户话不算“此前的轮次”：编排层在写库之后才建上下文，最后一条
      user episode 若与当前输入逐字相同就排除（SSE 主回答与同文回退都靠这条去重）。
    · 最新一条轮次总是保留：即便超字数也只截断它，不把“上一条”整段丢掉。
    · 只按整轮计入；截断后累计字数 ≤ max_chars（trace 里 truncated=True）。
    """
    prior = list(rows)
    cur = str(text or "").strip()
    removed_current = False
    if current_persisted is True and current_episode_id is not None:
        # 生产路径：当前轮已落库，只按本次 episode 主键排除，不靠文字。
        prior = [r for r in prior
                 if str(r.get("id")) != str(current_episode_id)]
        removed_current = len(prior) != len(rows)
    elif current_persisted is False:
        # 生产路径：当前轮未落库（remember:false），不能从历史移除任何轮次；
        # 即使最后一条历史文字与当前输入相同，也要保留。
        removed_current = False
    elif prior and cur and prior[-1]["role"] == "user" \
            and prior[-1]["content"].strip() == cur:
        # 仅旧内部调用（未声明持久化状态）保留启发式兼容，不用于生产路径。
        prior = prior[:-1]
        removed_current = True
    selected = []
    chars = 0
    truncated = False
    for row in reversed(prior):
        content = row["content"].strip()
        if not content:
            continue
        if len(selected) >= max_turns:
            break
        if not selected and len(content) > max_chars:
            content = content[:max_chars]
            truncated = True
        elif chars + len(content) > max_chars:
            break
        selected.append({"role": row["role"], "content": content})
        chars += len(content)
    selected.reverse()
    return selected, chars, removed_current, truncated


def _prompt_block(turns):
    if not turns:
        return ""
    lines = [SESSION_BLOCK_HEADER]
    for t in turns:
        lines.append("- %s：%s" % (_ROLE_LABEL.get(t["role"], t["role"]), t["content"]))
    return "\n".join(lines)


def build(mem, *, text="", session_id=None, profile=None, long_term=True,
          context_budget=None, extra_turns=None, current_episode_id=None,
          current_persisted=None):
    """构建一次同会话短期上下文。

    参数：
        mem             Memory 实例（只读 episodes.session_id；不写、不联网）
        text            当前用户输入（用于排除刚写库的当前轮）
        session_id      请求带来的原始会话标识；None=没给，非法值=拒绝
        profile         当前 profile；非法=拒绝（不跨 profile 猜）
        long_term       长期记忆开关（只记录在证据里，不影响短期轮次）
        context_budget  显式预算 dict（max_turns / max_chars）

    返回 dict（含 prompt 与短程计数）；trace 用 evidence() 裁掉原文。
    """
    budget = normalize_budget(context_budget)
    prof = _normalize_profile(profile)
    raw_sid = session_id
    sid = normalize_session_id(raw_sid)
    ctx = {
        "valid": False,
        "session_id": sid,
        "profile": prof,
        "reason": "no_session",
        "long_term": bool(long_term),
        "turns": [],
        "prompt": "",
        "short_term": {
            "max_turns": budget["max_turns"],
            "max_chars": budget["max_chars"],
            "turns": 0,
            "turns_in_store": 0,
            "chars": 0,
            "dropped": 0,
            "truncated": False,
        },
    }
    if not enabled():
        ctx["reason"] = "disabled"
        return ctx
    if prof is None:
        ctx["reason"] = "unknown_profile"
        return ctx
    if sid is None:
        ctx["reason"] = "invalid_session_id" if raw_sid is not None else "no_session"
        return ctx
    # 一条 window query 同时拿最近窗口 + 本会话总行数，避免同一 session 扫两遍。
    rows, total = _load_session(mem, sid, budget["max_turns"] + 2)
    if total is None:
        ctx["reason"] = "store_unavailable"
        return ctx
    rows = rows or []
    # 进程内短期 overlay：回退/追问的 remember:false 轮次不写 episodes，
    # 但同一进程内仍在同一 session 下可见；不写长期记忆、不跨 session。
    extras = []
    for item in (extra_turns or []):
        if not isinstance(item, dict):
            continue
        role = str(item.get("role") or "")
        content = str(item.get("content") or "")
        if role in _EPISODE_ROLES and content:
            extras.append({"role": role, "content": content,
                           "anchor": int(item.get("anchor") or 0),
                           "seq": int(item.get("seq") or 0)})
    if extras:
        total = int(total or 0) + len(extras)
        # 按 anchor（记录时已落库的最大 episode id）把 overlay 插到真实时间位置；
        # 相同 anchor 保持记录顺序；然后才按现有轮数/字数预算裁剪。
        for item in sorted(extras, key=lambda x: (int(x.get("anchor") or 0),
                                              int(x.get("seq") or 0))):
            anchor = int(item.get("anchor") or 0)
            pos = len(rows)
            for i, row in enumerate(rows):
                if int(row.get("id") or 0) > anchor:
                    pos = i
                    break
            rows.insert(pos, item)
    turns, chars, removed_current, truncated = _trim_prior(
        rows, text, budget["max_turns"], budget["max_chars"],
        current_episode_id=current_episode_id,
        current_persisted=current_persisted)
    prior_total = max(0, total - (1 if removed_current else 0))
    ctx["valid"] = True
    ctx["reason"] = "ok"
    ctx["turns"] = turns
    ctx["prompt"] = _prompt_block(turns)
    ctx["short_term"].update({
        "turns": len(turns),
        "turns_in_store": prior_total,
        "chars": chars,
        "dropped": max(0, prior_total - len(turns)),
        "truncated": truncated,
    })
    return ctx


def evidence(ctx):
    """trace 用证据：只放计数/预算/边界，不放轮次原文（trace 会落库）。"""
    if not isinstance(ctx, dict):
        return {"valid": False, "reason": "unavailable"}
    st = ctx.get("short_term") or {}
    return {
        "valid": bool(ctx.get("valid")),
        "session_id": ctx.get("session_id"),
        "profile": ctx.get("profile"),
        "reason": ctx.get("reason"),
        "long_term": bool(ctx.get("long_term")),
        "source": "episodes",
        "max_turns": st.get("max_turns"),
        "max_chars": st.get("max_chars"),
        "turns": st.get("turns"),
        "turns_in_store": st.get("turns_in_store"),
        "chars": st.get("chars"),
        "dropped": st.get("dropped"),
        "truncated": bool(st.get("truncated")),
    }
