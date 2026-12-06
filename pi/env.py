from __future__ import annotations

import os
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
ROOT_DOTENV_PATH = REPO_ROOT / ".env"


def load_root_dotenv(path: Path | None = None) -> None:
    """Load simple KEY=VALUE pairs from the single root .env without overriding process env."""
    dotenv_path = ROOT_DOTENV_PATH if path is None else path
    if not dotenv_path.is_file():
        return

    for raw_line in dotenv_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip("'\"")
        if key and key not in os.environ:
            os.environ[key] = value
