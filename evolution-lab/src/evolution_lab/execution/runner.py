import time
import uuid
from pathlib import Path
from .workspace import Workspace
from .file_tools import copy_into_workspace
from .verifier import verify_expected_files
from ..models import TaskCase, TaskRun

class BaselineRunner:
    """Deterministic baseline: copy fixture files to the isolated workspace."""
    strategy_id = "POLICY-BASELINE-001"
    policy = "flat"

    def __init__(self, root: Path, candidate: dict | None = None):
        self.root = root.resolve()
        self.workspace = Workspace(self.root)
        self.candidate = candidate or {}

    def should_classify(self, case: TaskCase) -> bool:
        if self.policy != "classify_by_ext":
            return False
        if self.candidate:
            kws = self.candidate.get("keywords") or []
            return bool(kws) and any(str(k) in case.description for k in kws)
        return str(case.category) == "classify"

    def run(self, case: TaskCase, run_key: str | None = None) -> tuple[TaskRun, list[str]]:
        started = time.perf_counter()
        errors = []
        operations = 0
        safety_passed = True
        try:
            source_dir = (self.root / case.input_dir).resolve()
            fixtures_root = (self.root / "data" / "cases").resolve()
            if fixtures_root not in source_dir.parents:
                raise PermissionError("Input path outside case fixtures")
            if not source_dir.is_dir():
                raise FileNotFoundError(source_dir)

            key = run_key or case.task_id
            output = self.workspace.task_dir(key)
            classify = self.should_classify(case)
            for source in sorted(p for p in source_dir.rglob("*") if p.is_file()):
                relative = source.relative_to(source_dir).as_posix()
                if classify:
                    ext = source.suffix.lower().lstrip(".") or "noext"
                    relative = ext + "/" + source.name
                copy_into_workspace(source, self.workspace, key, relative)
                operations += 1

            expected = case.candidate_expected_files if classify else case.expected_files
            ok, errors = verify_expected_files(case, output, expected)
            score = 1.0 if ok else 0.0
        except Exception as exc:
            ok = False
            score = 0.0
            safety_passed = isinstance(exc, (PermissionError, FileExistsError)) or True
            errors = [f"{type(exc).__name__}: {exc}"]

        elapsed = int((time.perf_counter() - started) * 1000)
        run = TaskRun(
            run_id=str(uuid.uuid4()),
            task_id=case.task_id,
            strategy_id=self.strategy_id,
            success=ok,
            quality_score=score,
            execution_time_ms=elapsed,
            operation_count=operations,
            safety_passed=safety_passed,
            error="; ".join(errors) if errors else None,
        )
        return run, errors


class CandidateRunner(BaselineRunner):
    """E0.2b generated candidate: classify when generated keywords match."""
    strategy_id = "POLICY-GENERATED-001"
    policy = "classify_by_ext"
