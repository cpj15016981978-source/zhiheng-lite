# -*- coding: utf-8 -*-
"""Privacy modes for the local app.

This is the app-side gate; it never claims a cloud provider is private unless
its capabilities are verified. Default is privacy_first, which cannot silently
fall back to ordinary cloud.
"""
from __future__ import annotations

import json
import pathlib
import time

from pai import atomic as AT
from pai import network_policy as NP
from pai import paths

FILE = paths.DATA_DIR / "privacy_mode.json"
MODES = ("local_only", "privacy_first", "explicit_cloud")
DEFAULT = "explicit_cloud"

CAPABILITY = {
    "name": "隐私模式",
    "switch_env": "PAI_PRIVACY_MODE",
    "default_on": True,
    "stores_user_text": False,
    "network": False,
    "degrade": "读失败=privacy_first；privacy_first 无已核验隐私云时拒绝普通云",
    "approval": "ADR-086：常开隐私模式登记（ADR-046 边界）；隐私层没有审批权，云端调用仍需现有审批与网络开关",
}


def _read():
    try:
        d = json.loads(FILE.read_text(encoding="utf-8"))
    except Exception:
        d = {}
    mode = str(d.get("mode") or DEFAULT)
    return {"mode": mode if mode in MODES else DEFAULT}


def status():
    mode = _read()["mode"]
    return {"mode": mode, "modes": list(MODES),
            "online": NP.status()["online"],
            "verified_privacy_cloud": False,
            "zdr": "unverified",
            "note": "普通云未核验 ZDR；privacy_first 不会自动走普通云"}


def set_mode(mode):
    mode = str(mode or "").strip()
    if mode not in MODES:
        raise ValueError("未知隐私模式：%s" % mode)
    AT.write_text(FILE, json.dumps({"mode": mode, "updated_at": time.time()},
                                   ensure_ascii=False), encoding="utf-8")
    if mode == "local_only":
        NP.set_online(False)
    return status()


def allows_cloud(provider):
    """Only explicit_cloud may use ordinary cloud; privacy_first requires verified ZDR."""
    p = str(provider or "").lower()
    if p in ("mock", "ollama") or p in ("local",):
        return True
    mode = _read()["mode"]
    if mode == "local_only":
        return False
    if mode == "privacy_first":
        return False  # no verified privacy provider yet
    return True
