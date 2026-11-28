import json
from .database import connect
from .models import TaskCase, TaskRun

class Repository:
    def __init__(self, db_path):
        self.db_path = db_path

    def connect(self):
        return connect(self.db_path)

    def seed_approved_memory(self, keyword, operation, approver="human"):
        """Legacy helper: creates a pending candidate, never auto-approved."""
        return self.create_memory_candidate(keyword, operation, [], "")

    def create_memory_candidate(self, keyword, operation, source_tasks, source_experience_id):
        import hashlib, json
        payload = {"keyword": keyword, "operation": operation,
                   "source_tasks": sorted(source_tasks),
                   "source_experience_id": source_experience_id}
        sha = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
        with connect(self.db_path) as db:
            cur = db.execute("INSERT INTO approved_memory(keyword,operation,source_tasks,source_experience_id,status,content_sha256,sha256) "
                             "VALUES(?,?,?,?, 'pending', ?, ?)",
                             (keyword, operation, json.dumps(sorted(source_tasks)), source_experience_id, sha, sha))
        return {"id": cur.lastrowid, "sha256": sha, "status": "pending"}

    def approve_memory(self, mem_id, sha256, approver="human"):
        with connect(self.db_path) as db:
            row = db.execute("SELECT * FROM approved_memory WHERE id=?", (mem_id,)).fetchone()
            if not row: raise ValueError("memory not found")
            if row["status"] != "pending": raise ValueError("memory not pending")
            if row["content_sha256"] != sha256: raise ValueError("memory hash mismatch")
            aid = "MEM-%s" % mem_id
            db.execute("INSERT INTO approvals(candidate_id,sha256,approver) VALUES(?,?,?)", (aid, sha256, approver))
            db.execute("UPDATE approved_memory SET status='approved',approver=?,approval_id=? WHERE id=?",
                       (approver, aid, mem_id))
        return {"ok": True, "id": mem_id, "approval_id": aid}

    def disable_memory(self, mem_id):
        with connect(self.db_path) as db:
            db.execute("UPDATE approved_memory SET status='disabled' WHERE id=?", (mem_id,))
        return {"ok": True, "id": mem_id}

    def create_skill_candidate(self, skill_name, category, operation, source_tasks, test_results, version="v1"):
        import hashlib, json
        payload = {"skill_name": skill_name, "category": category, "operation": operation,
                   "source_tasks": sorted(source_tasks), "test_results": test_results, "version": version}
        sha = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
        with connect(self.db_path) as db:
            cur = db.execute("INSERT INTO approved_skills(skill_name,category,operation,source_tasks,test_results,version,status,content_sha256,sha256) "
                             "VALUES(?,?,?,?,?,?, 'pending', ?, ?)",
                             (skill_name, category, operation, json.dumps(sorted(source_tasks)),
                              json.dumps(test_results, sort_keys=True), version, sha, sha))
        return {"id": cur.lastrowid, "sha256": sha, "status": "pending"}

    def approve_skill(self, skill_id, sha256, approver="human"):
        with connect(self.db_path) as db:
            row = db.execute("SELECT * FROM approved_skills WHERE id=?", (skill_id,)).fetchone()
            if not row: raise ValueError("skill not found")
            if row["status"] != "pending": raise ValueError("skill not pending")
            if row["content_sha256"] != sha256: raise ValueError("skill hash mismatch")
            aid = "SKILL-%s" % skill_id
            db.execute("INSERT INTO approvals(candidate_id,sha256,approver) VALUES(?,?,?)", (aid, sha256, approver))
            db.execute("UPDATE approved_skills SET status='approved',approver=?,approval_id=? WHERE id=?",
                       (approver, aid, skill_id))
        return {"ok": True, "id": skill_id, "approval_id": aid}

    def disable_skill(self, skill_id):
        with connect(self.db_path) as db:
            db.execute("UPDATE approved_skills SET status='disabled' WHERE id=?", (skill_id,))
        return {"ok": True, "id": skill_id}

    def seed_approved_skill(self, skill_name, category, operation, approver="human"):
        """Legacy helper: pending only."""
        return self.create_skill_candidate(skill_name, category, operation, [], {}, "v1")

    def list_approved_skills(self):
        with connect(self.db_path) as db:
            return [dict(r) for r in db.execute("SELECT * FROM approved_skills WHERE status='approved' ORDER BY id")]

    def list_pending_memory(self):
        with connect(self.db_path) as db:
            return [dict(r) for r in db.execute("SELECT * FROM approved_memory WHERE status='pending' ORDER BY id")]

    def list_pending_skills(self):
        with connect(self.db_path) as db:
            return [dict(r) for r in db.execute("SELECT * FROM approved_skills WHERE status='pending' ORDER BY id")]

    def list_approved_memory(self):
        with connect(self.db_path) as db:
            return [dict(r) for r in db.execute("SELECT * FROM approved_memory WHERE status='approved' ORDER BY id")]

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
