"""Colored terminal text and visible warnings."""

import os
import sys
from contextlib import suppress

RESET = "\x1b[0m"


def _color_on() -> bool:
    """Honor the single NO_COLOR switch used across the tool."""
    return not os.environ.get("NO_COLOR")


def paint(text: object, color: str = "", tty: bool = False) -> str:
    """Wrap text in an ANSI color when color is allowed and wanted."""
    shown = str(text)

    if not color or not _color_on():
        return shown
    if tty and not sys.stdout.isatty():
        return shown

    return f"\x1b[{color}m{shown}{RESET}"


def confirm(prompt: str, default: bool = True) -> bool:
    """Ask a yes/no question; Enter takes the given default."""
    try:
        answer = input(prompt).strip().lower()
    except EOFError:
        return False

    if not answer:
        return default
    return answer in ("y", "yes")


def warn(context: str, error: object) -> None:
    """Report a handled failure on stderr rather than hiding it."""
    with suppress(OSError):
        print(f"{context}: {error}", file=sys.stderr, flush=True)
