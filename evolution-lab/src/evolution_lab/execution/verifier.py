from pathlib import Path
from ..models import TaskCase

def verify_expected_files(case: TaskCase, output_dir: Path, expected_files=None) -> tuple[bool, list[str]]:
    expected = set(expected_files if expected_files is not None else case.expected_files)
    actual = {
        p.relative_to(output_dir).as_posix()
        for p in output_dir.rglob("*") if p.is_file()
    }
    missing = sorted(expected - actual)
    extra = sorted(actual - expected)
    errors = []
    if missing:
        errors.append("Missing expected files: " + ", ".join(missing))
    if extra:
        errors.append("Unexpected files: " + ", ".join(extra))
    return not errors, errors
