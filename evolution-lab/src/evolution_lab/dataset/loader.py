import json
from pathlib import Path
from ..models import TaskCase

def load_cases(root: Path, suite: str | None = None) -> list[TaskCase]:
    cases_dir = root / "data" / "cases"
    result = []
    for path in sorted(cases_dir.glob("*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        case = TaskCase.from_dict(data)
        if suite is None or case.suite == suite:
            result.append(case)
    return result
