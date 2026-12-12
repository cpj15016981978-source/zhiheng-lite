# -*- coding: utf-8 -*-
"""可关闭的生成计时诊断（core batch item5）。

只做一件事：给每次生成一个匿名 id，记录阶段名与相对毫秒。默认关闭；
PAI_GEN_DIAG=1 时把单行 JSON 写 stderr。**不写对话正文、不写 session id、
不联网、不改变任何生成路径**。
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
import uuid

CAPABILITY = {
    "name": "生成阶段计时诊断",
    "switch_env": "PAI_GEN_DIAG",
    "default_on": False,
    "stores_user_text": False,
    "network": False,
    "degrade": "关闭时零开销；开启只写 stderr 计时，不参与业务",
    "approval": "ADR-046：本地诊断开关，默认关",
}

_LOCK = threading.Lock()
_STARTED = {}


def enabled():
    return (os.environ.get("PAI_GEN_DIAG") or "").strip().lower() in ("1", "on", "true", "yes")


def new_id():
    """匿名生成 id；即使诊断关闭也保持可调用但零副作用。"""
    return "gen-" + uuid.uuid4().hex[:12]


def start(gen_id, channel="", model=""):
    if not enabled():
        return gen_id
    with _LOCK:
        _STARTED[gen_id] = time.perf_counter()
    mark(gen_id, "start", channel=channel, model=model)
    return gen_id


def mark(gen_id, stage, **fields):
    if not enabled():
        return
    now = time.perf_counter()
    with _LOCK:
        t0 = _STARTED.get(gen_id)
        if t0 is None:
            t0 = now
            _STARTED[gen_id] = t0
        elapsed = round((now - t0) * 1000.0, 2)
    rec = {"diag": "generation", "gen": gen_id, "stage": stage, "ms": elapsed}
    # 只允许显式计数/布尔字段；拒绝正文、prompt、session id。
    for k, v in fields.items():
        if k in ("channel", "model", "queue_ms", "slot_ms", "turns", "chars",
                 "cancelled", "error_type", "mode"):
            rec[k] = v
    try:
        print(json.dumps(rec, ensure_ascii=False), file=sys.stderr, flush=True)
    except Exception:
        pass


def finish(gen_id):
    if enabled():
        mark(gen_id, "finish")
    with _LOCK:
        _STARTED.pop(gen_id, None)
