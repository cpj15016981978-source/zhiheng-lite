from pathlib import Path

class Workspace:
    """Path-constrained workspace. All writes must remain under workspace root."""
    def __init__(self, root: Path):
        self.root = (root / "workspace").resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def task_dir(self, task_id: str) -> Path:
        if not task_id or any(c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_" for c in task_id):
            raise ValueError("Invalid task_id")
        path = (self.root / task_id).resolve()
        if self.root not in path.parents:
            raise PermissionError("Workspace path escape")
        path.mkdir(parents=True, exist_ok=True)
        return path

    def safe_path(self, task_id: str, relative: str) -> Path:
        base = self.task_dir(task_id)
        target = (base / relative).resolve()
        if target != base and base not in target.parents:
            raise PermissionError("Path escapes task workspace")
        return target

    def read(self, task_id: str, relative: str) -> str:
        return self.safe_path(task_id, relative).read_text(encoding="utf-8")

    def safe_destination(self, task_id: str, relative: str) -> Path:
        base = self.task_dir(task_id)
        target = (base / relative).resolve()
        if target != base and base not in target.parents:
            raise PermissionError("Destination escapes task workspace")
        if target.exists():
            raise FileExistsError(f"Refusing to overwrite: {target}")
        return target
