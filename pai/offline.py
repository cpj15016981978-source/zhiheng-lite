# -*- coding: utf-8 -*-
"""本地离线闸与隐私闸：云端出口必须同时通过两层检查。"""
from __future__ import annotations

import os

CAPABILITY = {
    "name": "本地离线闸（单一入口）",
    "switch_env": "PAI_OFFLINE",
    "default_on": False,
    "stores_user_text": False,
    "network": False,
    "degrade": "离线时拒绝全部云端出口；在线时仍须通过 privacy_first / explicit_cloud 隐私闸",
    "approval": "ADR-046 常开边界；离线优先由本机单用户部署定义",
}

SERVICES = {
    "cloud_model": "云端模型",
    "vision": "图片视觉",
    "web_search": "联网搜索",
    "mail": "邮箱读取",
    "calendar": "日历读取",
    "browser": "浏览器",
    "asr": "HTTP 语音识别",
    "router_vision": "模型视觉路由",
    "ollama": None,
    "local_model": None,
    "bge": None,
    "embedding": None,
    "rerank": None,
    "semantic": None,
    "vosk": None,
    "mock": None,
}


def enabled():
    return (os.environ.get("PAI_OFFLINE") or "").strip().lower() in (
        "1", "on", "true", "yes", "offline")


def is_allowed(service) -> bool:
    """本地服务始终允许；云端服务须同时满足在线开关与隐私模式。"""
    key = str(service).strip().lower()
    policy = SERVICES.get(key, "未知服务")
    if policy is None:
        return True
    if enabled():
        return False
    # 延迟导入，避免 privacy_mode -> network_policy -> offline 的循环依赖。
    from pai import privacy_mode as PM
    return PM.allows_cloud(key)


def assert_allowed(service, exc=RuntimeError, label=None):
    """唯一出网闸门：离线或隐私模式不允许时拒绝。"""
    if is_allowed(service):
        return
    key = str(service).strip().lower()
    who = label or SERVICES.get(key) or key or "该服务"
    reason = "离线模式" if enabled() else "隐私模式"
    raise exc("%s：%s已关闭（云端出口未获允许）" % (reason, who))


def guard(service, exc=RuntimeError, label=None):
    return assert_allowed(service, exc=exc, label=label)


def provider_service(provider: str) -> str:
    """provider 名 -> 服务键；本地 provider 走本地服务登记，其余视为云端。"""
    name = str(provider or "").strip().lower()
    if name in SERVICES:
        return name
    return "cloud_model"


def registered_services():
    return dict(SERVICES)
