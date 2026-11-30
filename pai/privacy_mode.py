# -*- coding: utf-8 -*-
"""Privacy modes for the local app.

Cloud egress is denied by default. Ordinary cloud is available only after an
explicit, persisted user choice; old configs without the consent marker fail
closed because they may have inherited the former permissive default.
"""
from __future__ import annotations

import json
import time

from pai import atomic as AT
from pai import network_policy as NP
from pai import paths

FILE = paths.DATA_DIR / "privacy_mode.json"
MODES = ("local_only", "privacy_first", "explicit_cloud")
DEFAULT = "privacy_first"


CAPABILITY = {
    "name": "隐私模式",
    "switch_env": "PAI_PRIVACY_MODE",
    "default_on": True,
    "stores_user_text": False,
    "network": False,
    "degrade": "缺失/损坏/旧配置=privacy_first；无已核验隐私云时拒绝普通云",
    "approval": "ADR-086：常开隐私模式登记；云端调用仍需显式模式、现有审批与联网开关",
}


def _read():
    """读取隐私设置；只有带新 consent 标记的配置才承认 explicit_cloud。"""
    try:
        data = json.loads(FILE.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            data = {}
    except Exception:
        data = {}
    mode = str(data.get("mode") or DEFAULT)
    if mode not in MODES:
        mode = DEFAULT
    # 旧版默认值曾是 explicit_cloud，无法证明用户主动选择，必须降级。
    if mode == "explicit_cloud" and data.get("explicit_cloud_confirmed") is not True:
        mode = DEFAULT
    return {"mode": mode}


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
    data = {"mode": mode, "updated_at": time.time()}
    if mode == "explicit_cloud":
        # 这是明确选择的持久证据；旧配置没有此字段，不得推断为同意。
        data["explicit_cloud_confirmed"] = True
    AT.write_text(FILE, json.dumps(data, ensure_ascii=False), encoding="utf-8")
    if mode == "local_only":
        NP.set_online(False)
    return status()


def allows_cloud(provider):
    """普通云只在显式确认后允许；本地 provider 永远不受此闸影响。"""
    name = str(provider or "").strip().lower()
    if name in ("mock", "ollama", "local", "vosk", "bge", "embedding",
                "rerank", "semantic", "local_model"):
        return True
    mode = _read()["mode"]
    return mode == "explicit_cloud"
