"""Every path, name, timing, and limit, overridable with LINGLING_*."""

import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any, cast

from . import term

_FILE = Path(__file__).with_name("defaults.env")
_KINDS = ("text", "int", "float", "csv", "tool")

# Environment names that do not follow LINGLING_<SETTING>.
_ALIASES = {
    "LINGLING_OPENCODE_CONFIG": "OPENCODE_CONFIG_HOME",
    "LINGLING_PROFILE": "PROFILE_NAME",
    "LINGLING_HALT": "HALT_NAME",
    "LINGLING_LIFT": "LIFT_NAME",
    "LINGLING_RECOVER": "RECOVER_NAME",
    "LINGLING_RESET": "RESET_NAME",
    "LINGLING_RESET_LABEL": "RESET_TEXT",
    "LINGLING_STATE": "STATE_NAME",
    "LINGLING_SWITCH": "SWITCH_NAME",
    "LINGLING_TOAST": "TOAST_MS",
    "LINGLING_UPDATE_URL": "MANIFEST_URL",
    "LINGLING_WIREGUARD": "WIREGUARD_PATH",
}


def _text(name, default):
    """Read a string override, falling back when it is empty."""
    value = os.environ.get(name)
    return value if value else default


def _num(name, default, cast=float):
    """Read a numeric override, warning when it is not a number."""
    raw = os.environ.get(name)

    if not raw:
        return default

    try:
        return cast(raw)
    except (TypeError, ValueError):
        term.warn(name, "not a number; using " + str(default))
        return default


def _tool(name, default):
    """Resolve a helper executable, preferring PATH."""
    return _text(name, shutil.which(default) or default)


def _csv(raw: str) -> tuple[str, ...]:
    """Split comma-separated text into non-empty items."""
    return tuple(item.strip() for item in raw.split(",") if item.strip())


def _tuple(name, default):
    """Read a comma-separated override as a tuple of non-empty items."""
    raw = os.environ.get(name)

    if not raw:
        return default

    return _csv(raw)


def _name(env: str) -> str:
    """Map an environment name to its module setting name."""
    return _ALIASES.get(env, env.removeprefix("LINGLING_"))


def _read(path: Path) -> dict[str, str]:
    """Read KEY=type:value lines from a defaults file."""
    pairs = {}

    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()

        if not line or line.startswith("#"):
            continue

        name, sep, raw = line.partition("=")

        if not sep:
            raise ValueError("bad defaults line: " + line)

        pairs[name.strip()] = raw.strip()

    return pairs


def _typed(raw: str) -> tuple[str, str]:
    """Split a typed default into its kind and value."""
    kind, sep, value = raw.partition(":")

    if not sep or kind not in _KINDS:
        raise ValueError("bad default value: " + raw)

    return kind, value


def _load(path: Path = _FILE) -> dict[str, object]:
    """Read defaults, then apply environment overrides."""
    values: dict[str, object] = {}

    for env, raw in _read(path).items():
        kind, text = _typed(raw)

        if kind == "int":
            values[_name(env)] = _num(env, int(text, 0), int)
        elif kind == "float":
            values[_name(env)] = _num(env, float(text))
        elif kind == "csv":
            values[_name(env)] = _tuple(env, _csv(text))
        elif kind == "tool":
            values[_name(env)] = _tool(env, text)
        else:
            values[_name(env)] = _text(env, text)

    return values


_VALUES = _load()
globals().update(_VALUES)

APP = _text("LINGLING_APP", "lingling")
NAME = _text("LINGLING_NAME", APP.title())
PACKAGE = _text("LINGLING_PACKAGE", APP)
SERVICE_PREFIX = _text("LINGLING_SERVICE_PREFIX", "WireGuardTunnel$")
_raw_service = _text("LINGLING_SERVICE", APP)
SERVICE_NAME = re.sub(r"[^A-Za-z0-9_.-]", "", _raw_service) or APP
SERVICE = SERVICE_PREFIX + SERVICE_NAME
CONFIG_NAME = _text("LINGLING_CONFIG", SERVICE_NAME + ".conf")
PROOF_TITLE = _text("LINGLING_PROOF_TITLE", NAME + " proof")
# The newline cannot live in a one-line config value.
STOP_TEXT = _text("LINGLING_STOP_TEXT", "stop\n")
PYPI_URL = _text("LINGLING_PYPI_URL", f"https://pypi.org/pypi/{PACKAGE}/json")
LANE_BITS = cast(int, _VALUES["LANE_BITS"])

# Windows exposes this variable with mixed case.
PROGRAM_FILES_KEY = "ProgramFiles"
PROGRAM_FILES = Path(
    _text(
        "LINGLING_PROGRAM_FILES",
        os.environ.get(PROGRAM_FILES_KEY) or r"C:\Program Files",
    )
)
CMD = _text("LINGLING_CMD", os.environ.get("COMSPEC") or "cmd.exe")

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
CREATE_NEW_CONSOLE = getattr(subprocess, "CREATE_NEW_CONSOLE", 0x00000010)
DETACHED = getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
NEW_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
BREAKAWAY = getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000)


def __getattr__(name: str) -> Any:
    """Read a setting that was loaded from the config file."""
    try:
        return _VALUES[name]
    except KeyError as exc:
        raise AttributeError(name) from exc
