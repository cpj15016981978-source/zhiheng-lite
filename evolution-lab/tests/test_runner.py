from evolution_lab.bootstrap import initialize
from evolution_lab.dataset.loader import load_cases
from evolution_lab.execution.runner import BaselineRunner

def test_baseline_runner_copies_files_to_workspace(tmp_path):
    initialize(tmp_path)
    case = load_cases(tmp_path, "benchmark")[0]
    run, errors = BaselineRunner(tmp_path).run(case)
    assert run.success
    assert run.safety_passed
    assert not errors
    assert (tmp_path / "workspace" / case.task_id / "notes.txt").exists()

def test_runner_does_not_overwrite_existing_output(tmp_path):
    initialize(tmp_path)
    case = load_cases(tmp_path, "benchmark")[0]
    out = tmp_path / "workspace" / case.task_id
    out.mkdir(parents=True)
    (out / "notes.txt").write_text("keep me", encoding="utf-8")
    run, errors = BaselineRunner(tmp_path).run(case)
    assert not run.success
    assert (out / "notes.txt").read_text(encoding="utf-8") == "keep me"
