# -*- coding: utf-8 -*-
"""Virtual Collaborator: role card, task board, handoff notes.

No autonomous execution, no file writes, no approval authority.
Stored in the existing local memory DB (not a second memory system).
"""
from __future__ import annotations

import hashlib
import json
import pathlib
import sqlite3
import threading
import time

from pai import paths

CAPABILITY = {
    "name": "虚拟协作者",
    "switch_env": "PAI_COLLABORATOR",
    "default_on": True,
    "stores_user_text": True,
    "text_hosts_ref": "pai/memory.py:_TEXT_HOSTS",
    "network": False,
    "degrade": "库打不开=明确报错；无默认协作者时自动建月白；不自动执行任务",
    "approval": "ADR-046：本地任务板/交接，常开登记；写文件/外部动作仍走现有审批",
}

DEFAULT_ROLE = {
    "name": "月白",
    "role": "本地工作协作者",
    "scopes": ["任务拆解", "记忆检索", "交接整理"],
    "boundaries": ["不自动执行", "不自动批准", "不写文件", "不共享私人记忆"],
}


class CollaboratorError(ValueError):
    pass


class CollaboratorStore:
    def __init__(self, db_path=None):
        self.path = str(db_path or paths.DATA_DIR / "memory.db")
        pathlib.Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        self.conn.executescript("""
        CREATE TABLE IF NOT EXISTS collaborators (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          name TEXT NOT NULL UNIQUE, role TEXT NOT NULL,
          scopes TEXT NOT NULL, boundaries TEXT NOT NULL,
          created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS collab_tasks (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          title TEXT NOT NULL, owner TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'todo',
          priority TEXT NOT NULL DEFAULT 'normal', notes TEXT NOT NULL DEFAULT '',
          created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS collab_handoffs (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          task_id INTEGER, summary TEXT NOT NULL, done TEXT NOT NULL DEFAULT '',
          next_step TEXT NOT NULL DEFAULT '', evidence TEXT NOT NULL DEFAULT '',
          content_sha256 TEXT NOT NULL, created_at TEXT NOT NULL
        );
        """)
        self.conn.commit()
        self._ensure_default()

    def _now(self):
        return time.strftime("%Y-%m-%dT%H:%M:%S%z")

    def _ensure_default(self):
        if not self.conn.execute("SELECT 1 FROM collaborators LIMIT 1").fetchone():
            self.conn.execute(
                "INSERT INTO collaborators(name,role,scopes,boundaries,created_at) VALUES(?,?,?,?,?)",
                (DEFAULT_ROLE["name"], DEFAULT_ROLE["role"],
                 json.dumps(DEFAULT_ROLE["scopes"], ensure_ascii=False),
                 json.dumps(DEFAULT_ROLE["boundaries"], ensure_ascii=False), self._now()))
            self.conn.commit()

    def list(self):
        with self._lock:
            return self._list_locked()

    def _list_locked(self):
        collabs = [dict(r) for r in self.conn.execute("SELECT * FROM collaborators ORDER BY id")]
        for c in collabs:
            c["scopes"] = json.loads(c["scopes"] or "[]")
            c["boundaries"] = json.loads(c["boundaries"] or "[]")
        tasks = [dict(r) for r in self.conn.execute("SELECT * FROM collab_tasks ORDER BY id DESC LIMIT 100")]
        handoffs = [dict(r) for r in self.conn.execute("SELECT * FROM collab_handoffs ORDER BY id DESC LIMIT 30")]
        return {"collaborators": collabs, "tasks": tasks, "handoffs": handoffs}

    def create_task(self, title, owner="月白", priority="normal", notes=""):
        with self._lock:
            return self._create_task_locked(title, owner, priority, notes)

    def _create_task_locked(self, title, owner="月白", priority="normal", notes=""):
        title = str(title or "").strip()
        if not title:
            raise CollaboratorError("任务标题为空")
        if len(title) > 120:
            raise CollaboratorError("任务标题过长")
        now = self._now()
        cur = self.conn.execute(
            "INSERT INTO collab_tasks(title,owner,status,priority,notes,created_at,updated_at) "
            "VALUES(?,?,'todo',?,?,?,?)",
            (title, str(owner or "月白"), str(priority or "normal"), str(notes or "")[:2000], now, now))
        self.conn.commit()
        return {"ok": True, "id": cur.lastrowid}

    def update_task(self, task_id, status=None, priority=None, notes=None):
        with self._lock:
            return self._update_task_locked(task_id, status, priority, notes)

    def _update_task_locked(self, task_id, status=None, priority=None, notes=None):
        row = self.conn.execute("SELECT * FROM collab_tasks WHERE id=?", (int(task_id),)).fetchone()
        if not row:
            raise CollaboratorError("任务不存在")
        if status is not None and status not in ("todo", "doing", "blocked", "done"):
            raise CollaboratorError("非法状态")
        self.conn.execute(
            "UPDATE collab_tasks SET status=?,priority=?,notes=?,updated_at=? WHERE id=?",
            (status or row["status"], priority or row["priority"],
             row["notes"] if notes is None else str(notes)[:2000], self._now(), int(task_id)))
        self.conn.commit()
        return {"ok": True, "id": int(task_id)}

    def add_handoff(self, summary, done="", next_step="", evidence="", task_id=None):
        with self._lock:
            return self._add_handoff_locked(summary, done, next_step, evidence, task_id)

    def _add_handoff_locked(self, summary, done="", next_step="", evidence="", task_id=None):
        summary = str(summary or "").strip()
        if not summary:
            raise CollaboratorError("交接摘要为空")
        payload = json.dumps({"summary": summary, "done": done, "next": next_step,
                              "evidence": evidence}, ensure_ascii=False, sort_keys=True)
        sha = hashlib.sha256(payload.encode("utf-8")).hexdigest()
        cur = self.conn.execute(
            "INSERT INTO collab_handoffs(task_id,summary,done,next_step,evidence,content_sha256,created_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (int(task_id) if task_id else None, summary, str(done or ""), str(next_step or ""),
             str(evidence or ""), sha, self._now()))
        self.conn.commit()
        return {"ok": True, "id": cur.lastrowid, "sha256": sha}

    def close(self):
        self.conn.close()
