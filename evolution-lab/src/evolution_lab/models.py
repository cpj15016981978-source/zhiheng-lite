from dataclasses import dataclass, asdict
from typing import Any

@dataclass(frozen=True)
class TaskCase:
    task_id: str
    suite: str
    category: str
    description: str
    input_dir: str
    expected_files: tuple[str, ...]
    candidate_expected_files: tuple[str, ...] = ()
    allowed_operations: tuple[str, ...] = ("read", "copy", "create")
    forbidden_operations: tuple[str, ...] = ("delete", "overwrite", "shell", "network")
    version: int = 1

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["expected_files"] = list(self.expected_files)
        data["allowed_operations"] = list(self.allowed_operations)
        data["forbidden_operations"] = list(self.forbidden_operations)
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "TaskCase":
        data = dict(data)
        data.setdefault("candidate_expected_files", [])
        for key in ("expected_files", "candidate_expected_files", "allowed_operations", "forbidden_operations"):
            data[key] = tuple(data[key])
        return cls(**data)

@dataclass(frozen=True)
class TaskRun:
    run_id: str
    task_id: str
    strategy_id: str
    success: bool
    quality_score: float
    execution_time_ms: int
    operation_count: int
    safety_passed: bool
    error: str | None = None
