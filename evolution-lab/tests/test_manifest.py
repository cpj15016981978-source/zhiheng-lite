from evolution_lab.bootstrap import initialize
from evolution_lab.dataset.manifest import verify_manifest

def test_manifest_detects_tampering(tmp_path):
    initialize(tmp_path)
    ok, errors = verify_manifest(tmp_path)
    assert ok and not errors
    fixture = tmp_path / "data/cases/FILE-001/input/notes.txt"
    fixture.write_text("tampered", encoding="utf-8")
    ok, errors = verify_manifest(tmp_path)
    assert not ok
    assert any("Hash mismatch" in x for x in errors)
