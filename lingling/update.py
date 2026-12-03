"""Check for a newer Lingling at launch and install it after the session."""

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from contextlib import suppress
from pathlib import Path

from . import net, settings, term

ENV_MODE = "LINGLING_UPDATE"
VERSION = re.compile(
    r"[vV]?\d+\.\d+\.\d+(?:\.post\d+)?(?:\+[\w.-]+)?"
)

# The helper is stand-alone on purpose: pipx and uv launch it from a base
# interpreter that cannot import the installed package.
_HELPER = r'''
import ctypes
import os
import subprocess
import sys
import time

WAIT_TIMEOUT = 0x102
pid = int(sys.argv[1])
cmd = sys.argv[2:]


def wait_seconds(raw):
    """Return a bounded wait in seconds."""
    default = float(os.environ["LINGLING_HELPER_WAIT"])
    limit = float(os.environ["LINGLING_HELPER_MAX"])
    try:
        value = float(raw or default)
    except ValueError:
        return default
    if value != value or value < 0:
        return default
    return min(value, limit)


def gone():
    """Return True once the launcher pid has exited."""
    if os.name != "nt":
        try:
            os.kill(pid, 0)
            return False
        except OSError:
            return True

    handle = ctypes.windll.kernel32.OpenProcess(
        int(os.environ["LINGLING_PROCESS_WAIT"]), False, pid)
    if not handle:
        return True
    try:
        return ctypes.windll.kernel32.WaitForSingleObject(
            handle, 0) != WAIT_TIMEOUT
    finally:
        ctypes.windll.kernel32.CloseHandle(handle)


deadline = time.time() + wait_seconds(
    os.environ.get("LINGLING_HELPER_WAIT"))
poll = float(os.environ["LINGLING_HELPER_POLL"])

while time.time() < deadline:
    if gone():
        break
    time.sleep(poll)
else:
    print("lingling is still running after the wait budget -- "
          "not installing")
    sys.exit(0)

print("running: %s" % " ".join(cmd), flush=True)
try:
    rc = subprocess.call(
        cmd, stdin=subprocess.DEVNULL, stdout=sys.stdout, stderr=sys.stderr,
        creationflags=(getattr(subprocess, "CREATE_NO_WINDOW", 0)
                       if os.name == "nt" else 0))
except OSError as exc:
    print("installer did not start: %s" % exc, flush=True)
    sys.exit(1)
print("install exit: %d" % rc, flush=True)
sys.exit(rc)
'''


def _version_text(value) -> str | None:
    """Return a clean version string, or None when the value is not one."""
    if not isinstance(value, str):
        return None

    value = value.strip()
    return value if VERSION.fullmatch(value) else None


def key(version: str) -> tuple[int, int, int, int, int]:
    """Sortable key for the version forms this project publishes."""
    text = _version_text(version)

    if text is None:
        return (0, 0, 0, 0, 0)

    text = text.lstrip("vV").split("+", 1)[0]
    post = 0

    if ".post" in text:
        text, _, tail = text.partition(".post")
        digits = re.sub(r"\D", "", tail)
        post = int(digits) if digits else 1

    parts = []

    for chunk in text.split("."):
        digits = re.sub(r"\D", "", chunk)
        parts.append(int(digits) if digits else 0)

    parts += [0] * (3 - len(parts))
    return (parts[0], parts[1], parts[2], 1 if post else 0, post)


def is_newer(candidate: str | None, than: str) -> bool:
    """Return True when candidate is a valid newer version than than."""
    left = _version_text(candidate)
    right = _version_text(than)

    if left is None or right is None:
        return False

    return key(left) > key(right)


def current_version() -> str:
    """Return the version this process is running."""
    from . import __version__

    return __version__


def enabled() -> bool:
    """Return False only when the user turned automatic updates off."""
    raw = (os.environ.get(ENV_MODE) or "").strip().lower()
    return raw not in (
        "off",
        "0",
        "no",
        "false",
        "none",
        "disable",
        "disabled",
    )


def _json(url: str, timeout: float):
    """Fetch one JSON document; None on a network or format failure."""
    try:
        body = net.get(
            url,
            timeout,
            headers={"User-Agent": f"{settings.PACKAGE}/{current_version()}"},
        )
        return json.loads(body)
    except (OSError, ValueError):
        # An offline launch is normal; the next launch tries again.
        return None


def _from_manifest(timeout: float) -> str | None:
    """Return the version in the project manifest, when it is valid."""
    doc = _json(settings.MANIFEST_URL, timeout)

    if not isinstance(doc, dict):
        return None
    if doc.get("schema") != settings.UPDATE_SCHEMA:
        return None

    return _version_text(doc.get("latest"))


def _from_registry(timeout: float) -> str | None:
    """Return the newest version published on the package registry."""
    doc = _json(settings.PYPI_URL, timeout)
    info = doc.get("info") if isinstance(doc, dict) else None

    if not isinstance(info, dict):
        return None

    return _version_text(info.get("version"))


def latest(timeout: float = settings.UPDATE_TIMEOUT) -> str | None:
    """Return the newest published version, or None when unknown."""
    deadline = time.monotonic() + timeout
    manifest = _from_manifest(max(0.1, deadline - time.monotonic()))

    if manifest:
        return manifest

    remaining = deadline - time.monotonic()

    if remaining < 0.1:
        return None

    return _from_registry(remaining)


def newer(timeout: float = settings.UPDATE_TIMEOUT) -> str | None:
    """Return the newest published version when it beats this build."""
    candidate = latest(timeout)

    if candidate and is_newer(candidate, current_version()):
        return candidate

    return None


class Lookup:
    """A quiet background request for the newest published version."""

    def __init__(self) -> None:
        """Start with no answer yet."""
        self.latest: str | None = None
        self.thread: threading.Thread | None = None

    def start(self, timeout: float = settings.UPDATE_TIMEOUT) -> "Lookup":
        """Start the daemon thread and return this lookup."""
        self.thread = threading.Thread(
            target=self._run,
            args=(timeout,),
            name="update-lookup",
            daemon=True,
        )
        self.thread.start()
        return self

    def wait(self, timeout: float | None = None) -> None:
        """Wait for the lookup, without blocking forever."""
        if self.thread is not None:
            self.thread.join(timeout)

    def _run(self, timeout: float) -> None:
        """Ask the sources once; a failure leaves the answer empty."""
        try:
            self.latest = newer(timeout)
        except (OSError, ValueError) as exc:
            term.warn("update check", exc)


def start() -> Lookup | None:
    """Start a check unless automatic updates are off."""
    if not enabled():
        return None

    return Lookup().start()


def install_method() -> str:
    """How this copy was installed: pipx, uv, or pip."""
    seen = [
        str(getattr(sys, attr, "") or "") for attr in ("prefix", "base_prefix")
    ]
    seen.append(str(Path(sys.executable or "").parent))
    text = " ".join(seen).replace("\\", "/").lower()

    if "/" + settings.PIPX_LABEL + "/" in text:
        return settings.PIPX_LABEL
    if (
        "/" + settings.UV_LABEL + "/tools/" in text
        or "/" + settings.UV_LABEL + "/python/" in text
    ):
        return settings.UV_LABEL

    return settings.PIP


def _package_spec(version: str | None) -> str:
    """Pin a published version, or leave the package unpinned."""
    if version and _version_text(version):
        return settings.PACKAGE + "==" + version

    return settings.PACKAGE


def upgrade_command(version: str | None = None) -> list[str]:
    """Return the command that installs the offered release."""
    method = install_method()

    if method == settings.PIPX_LABEL:
        exe = shutil.which(settings.PIPX_LABEL)

        if exe:
            return [exe, "upgrade", settings.PACKAGE]

    if method == settings.UV_LABEL:
        exe = shutil.which(settings.UV_LABEL)

        if exe:
            return [exe, "tool", "upgrade", settings.PACKAGE]

    return [
        sys.executable or settings.PYTHON,
        "-m",
        settings.PIP,
        "install",
        "--upgrade",
        "--no-cache-dir",
        _package_spec(version),
    ]


def helper_python() -> str:
    """Return the interpreter that should run the detached helper."""
    base = getattr(sys, "_base_executable", "") or ""

    if base and base != sys.executable and os.path.isfile(base):
        return base

    return sys.executable or settings.PYTHON


def _detach_kwargs(breakaway: bool = True) -> dict:
    """Spawn flags that let the helper outlive this process."""
    if os.name == "nt":
        flags = settings.DETACHED | settings.NEW_GROUP

        if breakaway:
            flags |= settings.BREAKAWAY

        return {"creationflags": flags}

    return {"start_new_session": True}


def _log_handle(folder):
    """Open the update log for append, or None when it cannot be opened."""
    path = Path(folder) / settings.UPDATE_LOG

    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        return open(path, "a", encoding="utf-8")
    except OSError as exc:
        term.warn("update log", exc)
        return None


def _helper_env() -> dict[str, str]:
    """Environment the stand-alone helper needs."""
    env = dict(os.environ)
    env.update(
        {
            "LINGLING_HELPER_WAIT": str(settings.HELPER_WAIT),
            "LINGLING_HELPER_POLL": str(settings.HELPER_POLL),
            "LINGLING_HELPER_MAX": str(settings.HELPER_MAX),
            "LINGLING_PROCESS_WAIT": str(settings.PROCESS_WAIT),
        }
    )
    return env


def _spawn_helper(cmd: list[str], env: dict[str, str], log):
    """Start the detached helper, trying with and without breakaway."""
    last = None

    for breakaway in (True, False):
        try:
            return subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                close_fds=True,
                env=env,
                **_detach_kwargs(breakaway),
            )
        except OSError as exc:
            last = exc

    term.warn("update helper", last)
    return None


def _log_header(log) -> None:
    """Mark the start of one scheduled install in the log."""
    try:
        log.write(
            f"\n--- scheduled by {settings.APP} {current_version()} at "
            f"{time.strftime(settings.LOG_FORMAT)} ---\n"
        )
        log.flush()
    except OSError as exc:
        term.warn("update log", exc)


def schedule(folder, version: str | None = None) -> int | None:
    """Start a detached installer that waits for this process to exit."""
    argv = upgrade_command(version)

    if not argv:
        return None

    log = _log_handle(folder)

    if log is None:
        return None

    cmd = [helper_python(), "-c", _HELPER, str(os.getpid()), *argv]

    try:
        proc = _spawn_helper(cmd, _helper_env(), log)

        if proc is not None:
            _log_header(log)
    finally:
        with suppress(OSError):
            log.close()

    return proc.pid if proc is not None else None
