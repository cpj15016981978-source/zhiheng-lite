import pytest
from evolution_lab.execution.workspace import Workspace

def test_workspace_blocks_parent_escape(tmp_path):
    ws = Workspace(tmp_path)
    with pytest.raises(PermissionError):
        ws.safe_destination("CASE-1", "../outside.txt")

def test_workspace_refuses_overwrite(tmp_path):
    ws = Workspace(tmp_path)
    target = ws.safe_destination("CASE-1", "a.txt")
    target.write_text("original")
    with pytest.raises(FileExistsError):
        ws.safe_destination("CASE-1", "a.txt")

def test_task_id_validation(tmp_path):
    ws = Workspace(tmp_path)
    with pytest.raises(ValueError):
        ws.task_dir("../escape")
