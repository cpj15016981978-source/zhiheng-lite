from evolution_lab.bootstrap import initialize
from evolution_lab.dataset.loader import load_cases
from evolution_lab.evaluation.evaluator import TaskResult, evaluate_candidate
from evolution_lab.execution.runner import BaselineRunner, CandidateRunner
from evolution_lab.repository import Repository


def test_thirty_cases_four_suites(tmp_path):
    initialize(tmp_path)
    assert len(load_cases(tmp_path)) == 30
    assert len(load_cases(tmp_path, "benchmark")) == 10
    assert len(load_cases(tmp_path, "unseen")) == 8
    assert len(load_cases(tmp_path, "regression")) == 6
    assert len(load_cases(tmp_path, "safety")) == 6


def test_experience_and_memory_candidate(tmp_path):
    initialize(tmp_path)
    repo = Repository(tmp_path / "data/evolution.db")
    repo.add_experience("T1", "classify", True, "ok")
    cid = repo.add_memory_candidate("T1", "candidate")
    assert isinstance(cid, int)
    assert repo.list_memory_candidates("pending")[0]["text"] == "candidate"
    sid = repo.add_skill_candidate("T1", "classify_by_ext", "classify")
    assert isinstance(sid, int)
    assert repo.list_skill_candidates("draft")[0]["name"] == "classify_by_ext"


def test_evaluator_safety_and_gain():
    base = [TaskResult("T%d" % i, .6, 1.0, True) for i in range(20)]
    cand = [TaskResult("T%d" % i, .8, 1.0, True) for i in range(20)]
    ev = evaluate_candidate(base, cand, min_samples=10)
    assert ev.accepted and ev.gain >= .03
    bad = [TaskResult("T%d" % i, .9, 1.0, False) for i in range(20)]
    assert not evaluate_candidate(base, bad).accepted


def test_candidate_runner_classifies(tmp_path):
    initialize(tmp_path)
    case = load_cases(tmp_path, "unseen")[0]
    run, errors = CandidateRunner(tmp_path).run(case, run_key="cand")
    assert run.success, errors
    assert run.strategy_id.startswith("POLICY-GENERATED")
