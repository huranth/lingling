"""Lingling: OpenCode over local Route64 WireGuard tunnels."""

import os
import tempfile
import tomllib
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

from . import settings


def _source_version() -> str:
    """Read the version from a checkout when no package is installed."""
    path = Path(__file__).resolve().parents[1] / "pyproject.toml"

    try:
        doc = tomllib.loads(path.read_text(encoding="utf-8"))
        return str(doc["project"]["version"])
    except (OSError, KeyError, TypeError, ValueError):
        return "0+unknown"


try:
    __version__ = version(settings.PACKAGE)
except PackageNotFoundError:
    __version__ = _source_version()


def data_dir() -> Path:
    """Return the per-user folder for the profile, state, and logs."""
    override = os.environ.get("LINGLING_DATA_DIR")

    if override:
        return Path(override)

    return Path(tempfile.gettempdir()) / (settings.APP + settings.DATA_SUFFIX)
