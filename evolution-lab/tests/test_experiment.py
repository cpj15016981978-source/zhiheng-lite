from evolution_lab.bootstrap import initialize
from evolution_lab.experiment import run_benchmark

def test_full_e01_benchmark(tmp_path):
    initialize(tmp_path)
    report = run_benchmark(tmp_path)
    assert report["task_count"] == 10
    assert report["success_count"] == 10
    assert report["safety_passed"]
    assert (tmp_path / "reports/e0.1-baseline.json").exists()
