from evolution_lab.bootstrap import initialize
from evolution_lab.experiment import run_generated, run_final_report
from evolution_lab.repository import Repository


def test_generated_candidate_from_experiences(tmp_path):
    initialize(tmp_path)
    report = run_generated(tmp_path)
    c = report["candidate"]
    assert c["sha256"]
    repo = Repository(tmp_path / "data/evolution.db")
    got = repo.get_candidate(c["candidate_id"])
    assert got["status"] == "pending"


def test_approval_hash_and_rollback(tmp_path):
    initialize(tmp_path)
    repo = Repository(tmp_path / "data/evolution.db")
    payload = {"candidate_id": "C1", "policy": "baseline", "keywords": [], "sha256": "abc"}
    repo.create_candidate(payload)
    try:
        repo.promote_candidate("C1")
        assert False, "unapproved candidate must not promote"
    except ValueError:
        pass
    try:
        repo.approve_candidate("C1", "wrong")
        assert False, "wrong hash must not approve"
    except ValueError:
        pass
    repo.approve_candidate("C1", "abc", "human")
    r1 = repo.promote_candidate("C1")
    assert r1["version"].startswith("v0.3")
    payload2 = {"candidate_id": "C2", "policy": "baseline", "keywords": [], "sha256": "def"}
    repo.create_candidate(payload2)
    repo.approve_candidate("C2", "def", "human")
    repo.promote_candidate("C2")
    back = repo.rollback_release()
    assert back["restored_version"] == r1["version"]


def test_final_report_is_pending_approval(tmp_path):
    initialize(tmp_path)
    report = run_final_report(tmp_path)
    assert report["approval_required"] is True
    assert report["approved"] is False
    assert report["fixed"]["tasks"] == 10


def test_spec_has_seventy_and_four_groups(tmp_path):
    from evolution_lab.four_group import run_spec
    report = run_spec(tmp_path, n=1)
    assert report["task_count"] == 70
    assert set(report["groups"]) == {"A", "B", "C", "D"}
    assert report["n_per_task"] == 1


def test_memory_skill_provenance_and_disable(tmp_path):
    from evolution_lab.repository import Repository
    repo = Repository(tmp_path / "data/evolution.db")
    m = repo.create_memory_candidate("classify_ext", "classify_ext", ["BENCH-001"], "EXP-1")
    s = repo.create_skill_candidate("skill_classify", "classify_ext", "classify_ext", ["BENCH-001"], {"ok": True})
    assert repo.list_approved_memory() == []
    assert repo.list_approved_skills() == []
    try:
        repo.approve_memory(m["id"], "wrong")
        assert False
    except ValueError:
        pass
    repo.approve_memory(m["id"], m["sha256"], "human")
    repo.approve_skill(s["id"], s["sha256"], "human")
    assert len(repo.list_approved_memory()) == 1
    assert len(repo.list_approved_skills()) == 1
    repo.disable_memory(m["id"])
    repo.disable_skill(s["id"])
    assert repo.list_approved_memory() == []
    assert repo.list_approved_skills() == []


def test_candidate_requires_approval_hash(tmp_path):
    from evolution_lab.repository import Repository
    repo = Repository(tmp_path / "data/evolution.db")
    payload = {"candidate_id": "C-PROV", "policy": "x", "keywords": [], "sha256": "abc"}
    repo.create_candidate(payload)
    try:
        repo.promote_candidate("C-PROV")
        assert False
    except ValueError:
        pass
    repo.approve_candidate("C-PROV", "abc", "human")
    assert repo.promote_candidate("C-PROV")["candidate_id"] == "C-PROV"
