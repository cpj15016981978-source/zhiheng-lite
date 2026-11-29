# -*- coding: utf-8 -*-
"""Encrypted memory export and guarded deletion (DPAPI on Windows)."""
from __future__ import annotations

CAPABILITY = {
    "name": "记忆加密导出与删除",
    "switch_env": "NONE",
    "default_on": True,
    "stores_user_text": False,
    "network": False,
    "degrade": "非 Windows 无 DPAPI=明确报错；不落明文导出",
    "approval": "ADR-046：本地隐私操作，导出/删除需审批 token",
}


import base64
import datetime
import hashlib
import pathlib

from pai import backup as BK
from pai import paths
from pai import providers as PR


def export_encrypted():
    """Create an encrypted .zhbackup; remove the intermediate plaintext zip."""
    made = BK.create()
    src = pathlib.Path(made["path"])
    try:
        raw = src.read_bytes()
        cipher = PR._protect(base64.b64encode(raw).decode("ascii"))
        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        out = paths.DATA_DIR / "backups" / ("memory-%s.zhbackup" % stamp)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(cipher, encoding="utf-8")
        return {"ok": True, "path": str(out), "bytes": out.stat().st_size,
                "sha256_plaintext": hashlib.sha256(raw).hexdigest()}
    finally:
        try:
            src.unlink()
        except OSError:
            pass


def delete_memory_db():
    """Export encrypted first, then remove the live DB; requires app restart."""
    db = paths.DATA_DIR / "memory.db"
    if not db.is_file():
        return {"ok": False, "error": "memory.db not found"}
    backup = export_encrypted()
    try:
        db.unlink()
    except OSError as exc:
        return {"ok": False, "error": "cannot delete while app is running: %s" % exc,
                "backup": backup}
    return {"ok": True, "deleted": str(db), "backup": backup,
            "restart_required": True}
