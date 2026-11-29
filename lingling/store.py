"""Atomic JSON and text files shared by state, profile, and status writers."""

import json
import os
from contextlib import suppress
from pathlib import Path
from typing import Any

from . import settings


def read_json(path: str | Path, default: Any = None) -> Any:
    """Load a JSON object, or return default when absent or unreadable."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default

    return data if isinstance(data, dict) else default


def write_text(path: str | Path, text: str) -> None:
    """Write whole text through a temp sibling, so readers see one version."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + settings.TMP_SUFFIX)

    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, target)
    except OSError:
        with suppress(OSError):
            tmp.unlink()
        raise


def write_json(path: str | Path, data: object) -> None:
    """Write an object as indented JSON with a trailing newline."""
    write_text(path, json.dumps(data, indent=2) + "\n")
