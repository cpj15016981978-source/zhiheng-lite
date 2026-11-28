import hashlib
import json
from pathlib import Path

def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()

def build_manifest(root: Path) -> dict:
    base = root / "data" / "cases"
    entries = []
    for path in sorted(base.rglob("*")):
        if path.is_file():
            entries.append({
                "path": path.relative_to(root).as_posix(),
                "sha256": sha256_file(path),
                "size": path.stat().st_size,
            })
    return {"manifest_version": 1, "files": entries}

def write_manifest(root: Path) -> Path:
    manifest = build_manifest(root)
    target = root / "data" / "manifest.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return target

def verify_manifest(root: Path) -> tuple[bool, list[str]]:
    target = root / "data" / "manifest.json"
    if not target.exists():
        return False, ["manifest.json is missing"]
    expected = json.loads(target.read_text(encoding="utf-8"))
    actual = build_manifest(root)
    expected_map = {x["path"]: x["sha256"] for x in expected["files"]}
    actual_map = {x["path"]: x["sha256"] for x in actual["files"]}
    errors = []
    for path in sorted(set(expected_map) | set(actual_map)):
        if path not in expected_map:
            errors.append(f"Unexpected file: {path}")
        elif path not in actual_map:
            errors.append(f"Missing file: {path}")
        elif expected_map[path] != actual_map[path]:
            errors.append(f"Hash mismatch: {path}")
    return not errors, errors
