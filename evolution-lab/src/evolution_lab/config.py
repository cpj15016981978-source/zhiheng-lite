from pathlib import Path

APP_NAME = "Evolution Lab v0.1"

def project_root(value: str | None = None) -> Path:
    return Path(value or ".").expanduser().resolve()
