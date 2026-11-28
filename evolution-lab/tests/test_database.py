from evolution_lab.bootstrap import initialize
from evolution_lab.dataset.loader import load_cases
from evolution_lab.repository import Repository
from evolution_lab.execution.runner import BaselineRunner

def test_run_is_persisted_in_sqlite(tmp_path):
    initialize(tmp_path)
    case = load_cases(tmp_path, "benchmark")[0]
    run, _ = BaselineRunner(tmp_path).run(case)
    repo = Repository(tmp_path / "data/evolution.db")
    repo.register_case(case, "fixture-hash")
    repo.add_run(run)
    rows = repo.list_runs()
    assert len(rows) == 1
    assert rows[0]["task_id"] == case.task_id
