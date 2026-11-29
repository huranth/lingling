"""One running session per data folder."""

import os
from contextlib import suppress
from pathlib import Path

from . import settings, win32


def _read_pid(path: Path) -> int:
    """Read a lock owner, treating a missing or corrupt file as no owner."""
    try:
        return int(path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return 0


def _alive(pid: int) -> bool:
    """Return True while pid is still running; the OS is the only source."""
    if os.name == "nt":
        return win32.alive(pid)

    try:
        os.kill(pid, 0)
    except OSError:
        return False

    return True


def claim(folder: str | Path) -> int:
    """Take the session lock: 0 taken, a live pid held, -1 raced."""
    path = Path(folder) / settings.SESSION_LOCK
    path.parent.mkdir(parents=True, exist_ok=True)

    pid = _read_pid(path)

    if pid and _alive(pid):
        return pid

    with suppress(OSError):
        path.unlink()

    try:
        fd = os.open(
            path,
            os.O_CREAT | os.O_EXCL | os.O_WRONLY,
            settings.PRIVATE_MODE,
        )
    except FileExistsError:
        return -1

    try:
        os.write(fd, str(os.getpid()).encode("ascii"))
    except OSError:
        with suppress(OSError):
            path.unlink()
        raise
    finally:
        os.close(fd)

    return 0


def owner(folder: str | Path) -> int:
    """Return the live pid holding the folder, or 0 when it is free."""
    path = Path(folder) / settings.SESSION_LOCK
    pid = _read_pid(path)

    return pid if pid and _alive(pid) else 0


def release(folder: str | Path) -> None:
    """Remove the lock only when this process still owns it."""
    path = Path(folder) / settings.SESSION_LOCK

    if _read_pid(path) != os.getpid():
        return

    with suppress(OSError):
        path.unlink()
