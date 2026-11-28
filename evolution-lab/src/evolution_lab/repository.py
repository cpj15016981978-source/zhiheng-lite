import json
from .database import connect
from .models import TaskCase, TaskRun

class Repository:
    def __init__(self, db_path):
        self.db_path = db_path

    def connect(self):
        return connect(self.db_path)

    def seed_approved_memory(self, keyword, operation, approver="human"):
        import hashlib, json
        sha = hashlib.sha256(json.dumps({"keyword": keyword, "operation": operation},
                                         sort_keys=True).encode()).hexdigest()
        with connect(self.db_path) as db:
            old = db.execute("SELECT id FROM approved_memory WHERE keyword=? AND operation=?",
                             (keyword, operation)).fetchone()
            if not old:
                db.execute("INSERT INTO approved_memory(keyword,operation,approver,sha256) VALUES(?,?,?,?)",
                           (keyword, operation, approver, sha))

    def seed_approved_skill(self, skill_name, category, operation, approver="human"):
        import hashlib, json
        sha = hashlib.sha256(json.dumps({"skill": skill_name, "category": category,
                                         "operation": operation}, sort_keys=True).encode()).hexdigest()
        with connect(self.db_path) as db:
            old = db.execute("SELECT id FROM approved_skills WHERE category=? AND operation=?",
                             (category, operation)).fetchone()
            if not old:
                db.execute("INSERT INTO approved_skills(skill_name,category,operation,approver,sha256) VALUES(?,?,?,?,?)",
                           (skill_name, category, operation, approver, sha))

    def list_approved_skills(self):
        with connect(self.db_path) as db:
            return [dict(r) for r in db.execute("SELECT * FROM approved_skills ORDER BY id")]

    def list_approved_memory(self):
        with connect(self.db_path) as db:
            return [dict(r) for r in db.execute("SELECT * FROM approved_memory ORDER BY id")]

    def create_candidate(self, payload):
        import json
        cid = payload["candidate_id"]; sha = payload["sha256"]
        with connect(self.db_path) as db:
            old = db.execute("SELECT sha256,status FROM candidates WHERE candidate_id=?", (cid,)).fetchone()
            if old and old["sha256"] != sha and old["status"] != "pending":
                raise ValueError("candidate hash changed after approval")
            db.execute("INSERT OR REPLACE INTO candidates(candidate_id,payload,sha256,status) VALUES(?,?,?,COALESCE((SELECT status FROM candidates WHERE candidate_id=?),'pending'))",
                       (cid, json.dumps(payload, ensure_ascii=False), sha, cid))
        return cid

    def get_candidate(self, cid):
        import json
        with connect(self.db_path) as db:
            row = db.execute("SELECT * FROM candidates WHERE candidate_id=?", (cid,)).fetchone()
        if not row:
            return None
        out = dict(row); out["payload"] = json.loads(out["payload"]); return out

    def approve_candidate(self, cid, sha256, approver="human"):
        cand = self.get_candidate(cid)
        if not cand:
            raise ValueError("candidate not found")
        if cand["sha256"] != sha256:
            raise ValueError("candidate hash mismatch")
        with connect(self.db_path) as db:
            db.execute("INSERT INTO approvals(candidate_id,sha256,approver) VALUES(?,?,?)",
                       (cid, sha256, approver))
            db.execute("UPDATE candidates SET status='approved' WHERE candidate_id=?", (cid,))
        return {"ok": True, "candidate_id": cid, "sha256": sha256}

    def promote_candidate(self, cid):
        cand = self.get_candidate(cid)
        if not cand or cand["status"] != "approved":
            raise ValueError("candidate not approved")
        with connect(self.db_path) as db:
            appr = db.execute("SELECT sha256 FROM approvals WHERE candidate_id=? ORDER BY id DESC LIMIT 1", (cid,)).fetchone()
            if not appr or appr["sha256"] != cand["sha256"]:
                raise ValueError("approval hash mismatch")
            prev = db.execute("SELECT id FROM releases WHERE status='active' ORDER BY id DESC LIMIT 1").fetchone()
            version = "v0.3-%d" % (db.execute("SELECT COUNT(*) FROM releases").fetchone()[0] + 1)
            cur = db.execute("INSERT INTO releases(version,candidate_id,sha256,status,previous_id) VALUES(?,?,?,'active',?)",
                             (version, cid, cand["sha256"], prev["id"] if prev else None))
            if prev:
                db.execute("UPDATE releases SET status='superseded' WHERE id=?", (prev["id"],))
            return {"ok": True, "release_id": cur.lastrowid, "version": version,
                    "candidate_id": cid, "sha256": cand["sha256"]}

    def rollback_release(self):
        with connect(self.db_path) as db:
            active = db.execute("SELECT * FROM releases WHERE status='active' ORDER BY id DESC LIMIT 1").fetchone()
            if not active:
                raise ValueError("no active release")
            prev = db.execute("SELECT * FROM releases WHERE id=?", (active["previous_id"],)).fetchone() if active["previous_id"] else None
            db.execute("UPDATE releases SET status='rolled_back' WHERE id=?", (active["id"],))
            if not prev:
                raise ValueError("no previous release")
            db.execute("UPDATE releases SET status='active' WHERE id=?", (prev["id"],))
            return {"ok": True, "restored_release_id": prev["id"], "restored_version": prev["version"]}

    def register_case(self, case: TaskCase, input_hash: str):
        with connect(self.db_path) as db:
            db.execute(
                """INSERT OR REPLACE INTO task_cases
                (task_id,suite,category,description,case_json,input_hash)
                VALUES(?,?,?,?,?,?)""",
                (case.task_id, case.suite, case.category, case.description,
                 json.dumps(case.to_dict(), ensure_ascii=False), input_hash)
            )

    def add_run(self, run: TaskRun):
        with connect(self.db_path) as db:
            db.execute(
                """INSERT INTO task_runs
                (run_id,task_id,strategy_id,success,quality_score,
                 execution_time_ms,operation_count,safety_passed,error)
                VALUES(?,?,?,?,?,?,?,?,?)""",
                (run.run_id, run.task_id, run.strategy_id, int(run.success),
                 run.quality_score, run.execution_time_ms, run.operation_count,
                 int(run.safety_passed), run.error)
            )

    def add_experience(self, task_id, action, success, lesson="", run_id=""):
        with connect(self.db_path) as db:
            db.execute("INSERT INTO experiences(task_id,run_id,action,success,lesson) VALUES(?,?,?,?,?)",
                       (task_id, run_id, action, int(bool(success)), lesson))

    def add_memory_candidate(self, task_id, text):
        with connect(self.db_path) as db:
            cur = db.execute("INSERT INTO memory_candidates(task_id,text) VALUES(?,?)",
                             (task_id, text))
            return cur.lastrowid

    def list_memory_candidates(self, status=None):
        with connect(self.db_path) as db:
            if status:
                rows = db.execute("SELECT * FROM memory_candidates WHERE status=? ORDER BY id", (status,))
            else:
                rows = db.execute("SELECT * FROM memory_candidates ORDER BY id")
            return [dict(r) for r in rows]

    def add_skill_candidate(self, task_id, name, action):
        with connect(self.db_path) as db:
            cur = db.execute("INSERT INTO skill_candidates(task_id,name,action) VALUES(?,?,?)",
                             (task_id, name, action))
            return cur.lastrowid

    def list_skill_candidates(self, status=None):
        with connect(self.db_path) as db:
            if status:
                rows = db.execute("SELECT * FROM skill_candidates WHERE status=? ORDER BY id", (status,))
            else:
                rows = db.execute("SELECT * FROM skill_candidates ORDER BY id")
            return [dict(r) for r in rows]

    def list_runs(self):
        with connect(self.db_path) as db:
            return [dict(row) for row in db.execute(
                "SELECT * FROM task_runs ORDER BY created_at, run_id"
            )]
