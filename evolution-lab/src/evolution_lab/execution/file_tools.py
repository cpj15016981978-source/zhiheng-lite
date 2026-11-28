import shutil
from pathlib import Path
from .workspace import Workspace

def copy_into_workspace(source: Path, workspace: Workspace, task_id: str, relative: str) -> Path:
    if not source.is_file():
        raise FileNotFoundError(source)
    target = workspace.safe_destination(task_id, relative)
    target.parent.mkdir(parents=True, exist_ok=True)
    # Recheck after parent creation; never overwrite.
    if target.exists():
        raise FileExistsError(target)
    shutil.copy2(source, target)
    return target
