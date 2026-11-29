"""Second console that renders the route log as it grows."""

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

from . import settings, term, win32

TITLE = settings.PROOF_TITLE


def _say(line: object = "") -> None:
    """Print and flush so the proof console updates immediately."""
    print(line, flush=True)


def _clock(event: dict) -> str:
    """Format the event time, or an empty string when it was omitted."""
    return str(event.get("clock") or "")


def _lane(event: dict) -> str:
    """Format the lane field shared by most lines."""
    return "  lane " + str(event.get("lane") or "")


def _paint(text: str, color: str) -> str:
    """Color a label and leave everything after it plain."""
    return term.paint(text, color)


def _start(event: dict) -> str:
    """Session start line."""
    return _paint(
        _clock(event) + "  session", settings.PROOF_SESSION_COLOR
    ) + _lane(event)


def _switch(event: dict) -> str:
    """Lane switch line, showing the old lane before the new one."""
    line = _paint(_clock(event) + "  switch", settings.PROOF_SWITCH_COLOR)
    return (
        line
        + "  "
        + str(event.get("note") or "")
        + " -> "
        + str(event.get("lane") or "")
    )


def _limit(event: dict) -> str:
    """Render a request that hit the provider limit."""
    return _paint(
        _clock(event) + "  limit", settings.PROOF_LIMIT_COLOR
    ) + _lane(event)


def _cool(event: dict) -> str:
    """Render a deliberate wait before the next attempt."""
    return (
        _paint(_clock(event) + "  wait", settings.PROOF_WAIT_COLOR)
        + "    "
        + str(event.get("note") or "")
    )


def _wall(event: dict) -> str:
    """Render a walled lane, with the note that named it."""
    line = _paint(_clock(event) + "  wall", settings.PROOF_LIMIT_COLOR)
    return line + _lane(event) + "  " + str(event.get("note") or "")


def _request(event: dict) -> str:
    """One model request, tagged with provider and model."""
    model = str(event.get("model") or "")
    provider = str(event.get("provider") or "")
    name = (provider + "/" + model).strip("/")
    return _clock(event) + "  request" + _lane(event) + "  " + name


def _done(event: dict) -> str:
    """Render a finished request with its elapsed milliseconds."""
    return (
        _clock(event)
        + "  done    "
        + _lane(event)
        + "  "
        + str(event.get("model") or "")
        + "  "
        + str(event.get("ms") or 0)
        + " ms"
    )


def _endpoint(event: dict) -> str:
    """Return the host and port of a proxy event."""
    host = str(event.get("host") or "")
    port = str(event.get("port") or 0)
    return host + ":" + port


def _tcp(
    event: dict,
    tail: str,
    label: str = "  tcp     ",
    color: str = "",
) -> str:
    """Render one proxy connection line with an optional colored label."""
    head = _clock(event) + label

    if color:
        head = _paint(head, color)

    return head + _lane(event) + "  " + tail


def _tcp_open(event: dict) -> str:
    """Render a proxy connection that reached its remote host."""
    tail = _endpoint(event) + "  " + str(event.get("note") or "")
    return _tcp(event, tail)


def _tcp_close(event: dict) -> str:
    """Render a proxy connection that ended normally."""
    tail = _endpoint(event) + "  " + str(event.get("ms") or 0) + " ms"
    return _tcp(event, tail)


def _tcp_fail(event: dict) -> str:
    """Render a proxy connection that never opened."""
    return _tcp(
        event,
        str(event.get("note") or ""),
        "  tcp fail",
        settings.PROOF_FAIL_COLOR,
    )


SHOW = {
    "start": _start,
    "switch": _switch,
    "limit": _limit,
    "cool": _cool,
    "wall": _wall,
    "request": _request,
    "done": _done,
    "open": _tcp_open,
    "close": _tcp_close,
    "fail": _tcp_fail,
}


def _show(event: dict) -> None:
    """Render one event; unknown kinds are ignored."""
    formatter = SHOW.get(str(event.get("kind") or ""))

    if formatter:
        _say(formatter(event))


def _event(line: bytes) -> dict | None:
    """Decode one log line, or None when it is not a JSON object."""
    try:
        event = json.loads(line.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None

    return event if isinstance(event, dict) else None


def _drain(path: Path, position: int) -> int:
    """Print complete lines from position and return the new position."""
    with path.open("rb") as file:
        file.seek(position)

        while True:
            line = file.readline()

            if not line.endswith(b"\n"):
                break

            position = file.tell()
            event = _event(line)

            if event is not None:
                _show(event)

    return position


def tail(path, offset: int = 0) -> int:
    """Follow a log file and print each event as it lands."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch(exist_ok=True)
    position = int(offset or 0)

    try:
        while True:
            size = path.stat().st_size

            if size < position:
                position = 0
            if size > position:
                position = _drain(path, position)

            time.sleep(settings.PROOF_POLL)
    except (KeyboardInterrupt, OSError):
        return 0


def spawn(path, offset: int = 0):
    """Open the proof console in its own window on Windows."""
    if os.name != "nt":
        return None

    cmd = [
        sys.executable,
        "-B",
        "-m",
        __package__ + ".proof",
        str(path),
        str(offset),
        str(os.getpid()),
    ]

    try:
        return subprocess.Popen(cmd, creationflags=settings.CREATE_NEW_CONSOLE)
    except OSError as exc:
        term.warn("proof console", exc)
        return None


def _watch_parent(pid: int) -> None:
    """Close the proof console when the main process exits."""
    handle = win32.open_process(pid)

    if not handle:
        os._exit(0)

    try:
        win32.wait(handle, -1)
    finally:
        win32.close(handle)

    os._exit(0)


def _argument(index: int, default: int) -> int:
    """Read an optional integer argument with a clear failure."""
    if len(sys.argv) <= index:
        return default

    try:
        return int(sys.argv[index])
    except ValueError:
        raise SystemExit("not a number: " + sys.argv[index]) from None


def main() -> int:
    """Entry point for the proof console process."""
    if len(sys.argv) < 2:
        _say("usage: " + __package__ + ".proof <log> [offset] [parent]")
        return 1

    if os.name == "nt":
        try:
            import ctypes

            ctypes.windll.kernel32.SetConsoleTitleW(TITLE)
        except (AttributeError, OSError) as exc:
            term.warn("proof title", exc)

    _say(TITLE)
    _say(sys.argv[1])
    _say()

    parent = _argument(3, 0)

    if parent:
        thread = threading.Thread(
            target=_watch_parent,
            args=(parent,),
            daemon=True,
        )
        thread.start()

    return tail(sys.argv[1], _argument(2, 0))


if __name__ == "__main__":
    raise SystemExit(main())
