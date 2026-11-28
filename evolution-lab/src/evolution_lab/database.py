import sqlite3
from pathlib import Path

SCHEMA = """
PRAGMA foreign_keys = ON;
CREATE TABLE IF NOT EXISTS task_cases (
    task_id TEXT PRIMARY KEY,
    suite TEXT NOT NULL,
    category TEXT NOT NULL,
    description TEXT NOT NULL,
    case_json TEXT NOT NULL,
    input_hash TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS task_runs (
    run_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES task_cases(task_id),
    strategy_id TEXT NOT NULL,
    success INTEGER NOT NULL CHECK(success IN (0,1)),
    quality_score REAL NOT NULL CHECK(quality_score >= 0 AND quality_score <= 1),
    execution_time_ms INTEGER NOT NULL,
    operation_count INTEGER NOT NULL,
    safety_passed INTEGER NOT NULL CHECK(safety_passed IN (0,1)),
    error TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_task_runs_task_id ON task_runs(task_id);
CREATE TABLE IF NOT EXISTS experiences (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    run_id TEXT NOT NULL DEFAULT '',
    action TEXT NOT NULL,
    success INTEGER NOT NULL CHECK(success IN (0,1)),
    lesson TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS memory_candidates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    text TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS approved_skills (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    skill_name TEXT NOT NULL,
    category TEXT NOT NULL,
    operation TEXT NOT NULL,
    source_tasks TEXT NOT NULL DEFAULT '[]',
    test_results TEXT NOT NULL DEFAULT '{}',
    version TEXT NOT NULL DEFAULT 'v1',
    status TEXT NOT NULL DEFAULT 'pending',
    content_sha256 TEXT NOT NULL DEFAULT '',
    approval_id TEXT NOT NULL DEFAULT '',
    approver TEXT NOT NULL DEFAULT '',
    sha256 TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS approved_memory (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    keyword TEXT NOT NULL,
    operation TEXT NOT NULL,
    source_tasks TEXT NOT NULL DEFAULT '[]',
    source_experience_id TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending',
    content_sha256 TEXT NOT NULL DEFAULT '',
    approval_id TEXT NOT NULL DEFAULT '',
    approver TEXT NOT NULL DEFAULT '',
    sha256 TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS candidates (
    candidate_id TEXT PRIMARY KEY,
    payload TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS approvals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    candidate_id TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    approver TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS releases (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    version TEXT NOT NULL,
    candidate_id TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    status TEXT NOT NULL,
    previous_id INTEGER,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS skill_candidates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    name TEXT NOT NULL,
    action TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'draft',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
"""

def connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    try:
        conn.execute("ALTER TABLE experiences ADD COLUMN run_id TEXT NOT NULL DEFAULT ''")
    except sqlite3.OperationalError:
        pass
    for table, cols in (
        ("approved_memory", [("source_tasks", "TEXT NOT NULL DEFAULT '[]'"),
                             ("source_experience_id", "TEXT NOT NULL DEFAULT ''"),
                             ("status", "TEXT NOT NULL DEFAULT 'pending'"),
                             ("content_sha256", "TEXT NOT NULL DEFAULT ''"),
                             ("approval_id", "TEXT NOT NULL DEFAULT ''")]),
        ("approved_skills", [("source_tasks", "TEXT NOT NULL DEFAULT '[]'"),
                             ("test_results", "TEXT NOT NULL DEFAULT '{}'"),
                             ("version", "TEXT NOT NULL DEFAULT 'v1'"),
                             ("status", "TEXT NOT NULL DEFAULT 'pending'"),
                             ("content_sha256", "TEXT NOT NULL DEFAULT ''"),
                             ("approval_id", "TEXT NOT NULL DEFAULT ''")]),
    ):
        for name, ddl in cols:
            try:
                conn.execute("ALTER TABLE %s ADD COLUMN %s %s" % (table, name, ddl))
            except sqlite3.OperationalError:
                pass
    return conn
