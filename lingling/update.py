"""Check for a newer Lingling and install it between two launches."""

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import sysconfig
import threading
import time
from collections.abc import Sequence
from contextlib import suppress
from pathlib import Path

from . import data_dir, net, settings, store, term

ENV_MODE = "LINGLING_UPDATE"
ENV_NO_CHECK = "LINGLING_NO_UPDATE_CHECK"
ENV_URL = "LINGLING_UPDATE_URL"
ENV_CMD = "LINGLING_UPDATE_CMD"
VERSION = re.compile(r"[vV]?\d+\.\d+\.\d+(?:\.post\d+)?(?:\+[\w.-]+)?")

UPDATE_HELP = f"""
{settings.APP} update -- move to the newest {settings.APP}

    {settings.APP} update            check, then install after exit
    {settings.APP} update --check    name the newest version, change nothing
    {settings.APP} update --now      install in this process

The default hands the install to a small helper. It waits for this
process to end, then runs pip, so the upgrade lands between two launches.
That is the only safe moment on Windows, where the running console
launcher cannot be replaced.

The launch check is quiet: a background thread, a {settings.UPDATE_TIMEOUT:g}
second timeout, and a {settings.UPDATE_CACHE_TTL / settings.SECONDS_HOUR:g}
hour cache. Offline stays silent. It only prints when there is something
to say.

    LINGLING_UPDATE=auto     check, notice, install after the session (default)
    LINGLING_UPDATE=notify   check and notice only
    LINGLING_UPDATE=off      do not check
    LINGLING_UPDATE_URL=...  another manifest endpoint
    LINGLING_UPDATE_CMD=...  your own install command
"""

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
    """Time cap."""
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
    """True once the launcher pid has exited."""
    if os.name != "nt":
        try:
            os.kill(pid, 0)
            return False
        except OSError:
            return True

    handle = ctypes.windll.kernel32.OpenProcess(
        int(os.environ["LINGLING_PROCESS_WAIT"], 0), False, pid)
    if not handle:
        return True
    try:
        return ctypes.windll.kernel32.WaitForSingleObject(
            handle, 0) != WAIT_TIMEOUT
    finally:
        ctypes.windll.kernel32.CloseHandle(handle)


deadline = time.time() + wait_seconds(os.environ.get("LINGLING_HELPER_WAIT"))
poll = float(os.environ["LINGLING_HELPER_POLL"])

while time.time() < deadline:
    if gone():
        break
    time.sleep(poll)
else:
    print("launcher still alive after the wait budget -- not installing")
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


def _safe_info(info: dict) -> dict:
    """Keep only the manifest fields the client understands."""
    result = dict(info)

    for name in ("latest", "min_supported"):
        result[name] = _version_text(info.get(name))

    for name in ("notice", "url", "source"):
        value = info.get(name)
        result[name] = value.strip() if isinstance(value, str) else None

    return result


def _blank_info() -> dict:
    """Return the manifest shape with nothing filled in."""
    return {
        "latest": None,
        "min_supported": None,
        "notice": None,
        "url": None,
        "source": None,
    }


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


def mode() -> str:
    """Return the selected update behavior: auto, notify, or off."""
    raw = (os.environ.get(ENV_MODE) or "").strip().lower()

    if raw in ("off", "0", "no", "false", "none", "disable", "disabled"):
        return "off"
    if raw in ("notify", "check", "notice", "warn", "only"):
        return "notify"

    return "auto"


def manifest_url() -> str:
    """Return the manifest endpoint, with any environment override."""
    return (os.environ.get(ENV_URL) or "").strip() or settings.MANIFEST_URL


def _override_cmd() -> list[str]:
    """Return the user's install command, split without a shell."""
    raw = (os.environ.get(ENV_CMD) or "").strip()

    if not raw:
        return []

    parts = shlex.split(raw, posix=(os.name != "nt"))
    return [part.strip('"') for part in parts if part.strip('"')]


def _get_json(url: str, timeout: float):
    """Fetch one JSON document; None on any network or format failure."""
    try:
        body = net.get(
            url,
            timeout,
            headers={"User-Agent": f"{settings.PACKAGE}/{current_version()}"},
        )
        return json.loads(body)
    except (OSError, ValueError) as exc:
        term.warn("update fetch", exc)
        return None


def _from_manifest(timeout: float) -> dict | None:
    """Read the project manifest; None when it has nothing useful."""
    doc = _get_json(manifest_url(), timeout)

    if (
        not isinstance(doc, dict)
        or doc.get("schema") != settings.UPDATE_SCHEMA
    ):
        return None

    info = _blank_info()

    for name in ("latest", "min_supported", "notice", "url"):
        info[name] = doc.get(name) or None

    info = _safe_info(info)

    if not info["latest"] and not info["notice"]:
        return None

    info["source"] = "manifest"
    return info


def _from_registry(timeout: float) -> dict | None:
    """Read the package registry; None when it cannot name a version."""
    doc = _get_json(settings.PYPI_URL, timeout)

    if not isinstance(doc, dict):
        return None

    registry = doc.get("info")
    latest = None

    if isinstance(registry, dict):
        latest = _version_text(registry.get("version"))

    if not latest:
        return None

    info = _blank_info()
    info["latest"] = latest
    info["source"] = settings.REGISTRY_SOURCE
    return info


def _lookup(timeout: float) -> dict:
    """Ask the manifest, then the registry; the manifest wins."""
    manifest = _from_manifest(timeout)
    info = _blank_info()

    if manifest:
        if manifest["latest"]:
            return manifest
        info = manifest

    registry = _from_registry(timeout)

    if registry:
        registry["notice"] = registry["notice"] or info["notice"]
        return registry

    return info


def _cache_path(folder) -> Path:
    """Where the update answer is cached."""
    return Path(folder) / settings.CACHE_NAME


def read_cache(folder) -> dict | None:
    """Load the cached answer, or None when it is absent or unreadable."""
    doc = store.read_json(_cache_path(folder), None)

    if not isinstance(doc, dict):
        return None

    return _safe_info(doc)


def _write_cache(folder, info: dict) -> None:
    """Cache an answer atomically, reporting a write failure."""
    try:
        store.write_json(
            _cache_path(folder),
            dict(info, checked_at=int(time.time())),
        )
    except OSError as exc:
        term.warn("update cache", exc)


def check(
    folder, force: bool = False, timeout: float = settings.UPDATE_TIMEOUT
) -> dict:
    """Return an update answer, using a fresh cache unless forced."""
    if not force:
        cached = read_cache(folder)

        if fresh(cached):
            return dict(cached or {})

    info = _lookup(timeout)
    _write_cache(folder, info)
    return dict(info, checked_at=int(time.time()))


def _ttl(info: dict) -> float:
    """How long this kind of answer stays fresh."""
    if behind(info):
        return settings.UPDATE_CACHE_TTL
    if info.get("latest"):
        return settings.UPDATE_UP_TTL

    return settings.UPDATE_FAIL_TTL


def fresh(info: dict | None, now: float | None = None) -> bool:
    """Return True when a cached answer is still within its lifetime."""
    if not isinstance(info, dict):
        return False

    try:
        age = (now if now is not None else time.time()) - float(
            info.get("checked_at") or 0
        )
    except (TypeError, ValueError):
        return False

    return 0 <= age < _ttl(info)


def behind(info: dict | None, current: str | None = None) -> bool:
    """Return True when this build is older than the latest or floor."""
    if not isinstance(info, dict):
        return False

    info = _safe_info(info)
    current = current or current_version()

    if is_newer(info.get("latest"), current):
        return True

    floor = info.get("min_supported")

    if not floor or str(floor) == current:
        return False

    return not is_newer(current, str(floor))


def _version_lines(
    info: dict, current: str, mode_name: str | None
) -> list[str]:
    """Return the update line, or the minimum-version warning."""
    floor = info.get("min_supported")

    if floor and not is_newer(current, str(floor)) and str(floor) != current:
        return [
            f"  you are on {current}, and this opencode needs {floor} or "
            f"newer -- update before the next session"
        ]

    latest = info.get("latest")

    if not is_newer(latest, current):
        return []

    if mode_name == "auto":
        return [
            f"  {settings.APP} {latest} is out (you are on {current}) -- it "
            f"installs when this session ends"
        ]

    return [
        f"  {settings.APP} {latest} is out (you are on {current}) -- run: "
        f"{settings.APP} update"
    ]


def notice_lines(
    info: dict | None,
    current: str | None = None,
    mode_name: str | None = None,
) -> list[str]:
    """List lines that tell the user a newer build exists."""
    if not isinstance(info, dict):
        return []
    if mode_name == "off" or not behind(info, current):
        return []

    info = _safe_info(info)
    current = current or current_version()
    lines = []
    notice = (info.get("notice") or "").strip()

    if notice:
        lines.append("  " + notice)

    lines.extend(_version_lines(info, current, mode_name))
    return lines


class Check:
    """A quiet background update check."""

    def __init__(self) -> None:
        """Start with no answer yet."""
        self.info: dict | None = None

    def start(self, folder) -> "Check":
        """Start the daemon thread and return this check."""
        thread = threading.Thread(
            target=self._run,
            args=(folder,),
            name="update-check",
            daemon=True,
        )
        thread.start()
        return self

    def _run(self, folder) -> None:
        """Read a fresh cache or fetch, never blocking the session."""
        deadline = time.time() + settings.UPDATE_BUDGET

        try:
            sweep_launcher_leftovers()
            cached = read_cache(folder)

            if fresh(cached):
                self.info = dict(cached or {})
                return

            remaining = max(
                settings.UPDATE_MIN_TIMEOUT,
                min(settings.UPDATE_TIMEOUT, deadline - time.time()),
            )
            self.info = check(folder, force=True, timeout=remaining)
        except (OSError, ValueError) as exc:
            term.warn("update check", exc)
            self.info = None


def start(folder) -> Check | None:
    """Start a launch check unless the user turned it off."""
    if mode() == "off" or os.environ.get(ENV_NO_CHECK):
        return None

    return Check().start(folder)


def _say(stream, line: str) -> None:
    """Write one notice, tolerating a closed stream."""
    with suppress(OSError):
        stream.write(line + "\n")
        stream.flush()


def emit(check_obj: Check | None, stream=None) -> None:
    """Print the notices for a finished check."""
    if check_obj is None:
        return

    stream = stream or sys.stderr

    for line in notice_lines(check_obj.info, mode_name=mode()):
        _say(stream, line)


def cached_hint(folder, stream=None) -> None:
    """Print a hint from the cache without touching the network."""
    stream = stream or sys.stderr
    mode_name = "off" if mode() == "off" else "notify"

    for line in notice_lines(read_cache(folder), mode_name=mode_name):
        _say(stream, line)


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


def upgrade_command() -> list[str]:
    """Return the command that installs the newest release."""
    override = _override_cmd()

    if override:
        return override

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
        settings.PACKAGE,
    ]


def scripts_dir() -> Path:
    """Return the folder that holds console launchers."""
    try:
        path = sysconfig.get_path("scripts")
    except (KeyError, OSError):
        path = ""

    if path:
        return Path(path)

    return Path(sys.executable or "").parent


def _running_launcher() -> Path | None:
    """Return the launcher being replaced, when this run is it."""
    if os.name != "nt":
        return None

    exe = scripts_dir() / (settings.APP + ".exe")

    if not exe.is_file():
        return None

    name = Path(sys.argv[0] or "").name.lower()
    names = (settings.APP, settings.APP + ".exe")
    return exe if name in names else None


def sweep_launcher_leftovers() -> None:
    """Delete parked launchers left by an interrupted install."""
    if os.name != "nt":
        return

    try:
        stale = scripts_dir().glob(
            settings.APP + ".exe" + settings.OLD_SUFFIX + "*"
        )
    except OSError as exc:
        term.warn("launcher sweep", exc)
        return

    for path in stale:
        with suppress(OSError):
            path.unlink()


def _restore(launcher: Path | None, parked: Path | None) -> None:
    """Put the launcher back when the install did not replace it."""
    if parked is None or launcher is None:
        return

    if launcher.exists():
        with suppress(OSError):
            parked.unlink()
        return

    try:
        os.replace(parked, launcher)
    except OSError as exc:
        print("could not restore the launcher: " + str(parked))
        term.warn("launcher restore", exc)


def run_install(timeout: float = settings.INSTALL_TIMEOUT) -> None:
    """Install in this process, parking the running launcher first."""
    argv = upgrade_command()
    launcher = _running_launcher()
    parked = None

    if launcher is not None:
        target = launcher.with_name(
            f"{launcher.name}{settings.OLD_SUFFIX}{os.getpid()}"
        )

        try:
            os.replace(launcher, target)
            parked = target
        except OSError as exc:
            print(
                "could not park the running launcher -- close "
                + settings.APP
                + " and use: "
                + settings.APP
                + " update"
            )
            term.warn("launcher park", exc)
            return

    try:
        result = subprocess.run(
            argv,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=timeout,
        )

        if result.returncode != 0:
            term.warn("install", "exit " + str(result.returncode))
    except (OSError, subprocess.SubprocessError) as exc:
        term.warn("install", exc)

    _restore(launcher, parked)


def installed_version() -> str | None:
    """Return the version installed on disk, or None when unreadable."""
    try:
        from importlib.metadata import version as _v

        return _v(settings.PACKAGE)
    except Exception as exc:
        term.warn("installed version", exc)
        return None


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


def _helper_env(delay: float | None) -> dict[str, str]:
    """Environment the stand-alone helper needs."""
    env = dict(os.environ)
    env.update(
        {
            "LINGLING_HELPER_WAIT": str(delay or settings.HELPER_WAIT),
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


def spawn_deferred(folder, delay: float | None = None):
    """Schedule the install to run after this process exits."""
    argv = upgrade_command()

    if not argv:
        return None

    log = _log_handle(folder)

    if log is None:
        return None

    cmd = [helper_python(), "-c", _HELPER, str(os.getpid()), *argv]

    try:
        proc = _spawn_helper(cmd, _helper_env(delay), log)

        if proc is not None:
            _log_header(log)
    finally:
        with suppress(OSError):
            log.close()

    return proc.pid if proc is not None else None


def auto_install(folder, info: dict | None) -> int | None:
    """Schedule an install when auto mode sees a newer build."""
    if mode() != "auto" or not behind(info):
        return None

    return spawn_deferred(folder)


def _report(current: str, info: dict) -> None:
    """Print the installed and available versions."""
    latest = info.get("latest")
    source = info.get("source") or "unknown"

    print(f"  installed  {current}")

    if latest:
        print(f"  available  {latest}  ({source})")
        return

    print(
        "  available  unknown -- "
        + manifest_url()
        + " and "
        + settings.REGISTRY_NAME
        + " both did not answer"
    )


def _install_now(latest: str) -> int:
    """Install in this process and verify that the version moved."""
    current = current_version()
    print("  installing " + latest + " in this process ...")
    run_install()
    after = installed_version()

    if after and key(after) > key(current):
        print(f"  done -- {after} is installed. Relaunch to ride it.")
        return 0

    print(f"  the install did not take (still {after or current}).")
    print(
        "  Run it from a fresh shell:\n    " + settings.APP + " update --now"
    )
    return 1


def _schedule(latest: str, quiet: bool) -> int:
    """Hand the install to a helper that waits for this process."""
    pid = spawn_deferred(data_dir())

    if pid is None:
        print("  could not schedule the install.")
        print("  Run it yourself:\n    " + " ".join(upgrade_command()))
        return 1

    print(
        f"  scheduled -- {latest} installs when this {settings.APP} exits "
        f"(helper pid {pid})."
    )

    if not quiet:
        print(f"  progress: {Path(data_dir()) / settings.UPDATE_LOG}")

    return 0


def update_command(rest: Sequence[str]) -> int:
    """Update flow: report, then install now or after exit."""
    args = list(rest)

    if "--help" in args or "-h" in args:
        print(UPDATE_HELP)
        return 0

    sweep_launcher_leftovers()
    folder = data_dir()
    current = current_version()
    info = check(folder, force=True)
    _report(current, info)

    if not info.get("latest"):
        print("  could not reach the update servers -- nothing was changed.")
        print("  install by hand:  " + " ".join(upgrade_command()))
        return 1

    if not behind(info, current):
        print("  you are on the newest " + settings.APP + " -- nothing to do.")
        return 0

    latest = info.get("latest") or "the newest release"

    if "--check" in args:
        print("  run `" + settings.APP + " update` to install it.")
        return 0

    if "--now" in args:
        return _install_now(latest)

    quiet = "-q" in args or "--quiet" in args
    return _schedule(latest, quiet)
