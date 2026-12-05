"""Install and run the WireGuard tunnel service that carries the lanes."""

import os
import shutil
import subprocess
import sys
import time
from contextlib import suppress
from pathlib import Path

from . import net, settings, store, term, win32
from .pool import Pool

PREFIX = settings.SERVICE_PREFIX
NO_WINDOW = settings.NO_WINDOW
OK = settings.OK_TEXT
READY = "ready"
ERROR = "error"
STOPPED = "stopped"
RUNNING = "RUNNING"
HALTED = "STOPPED"

INSTALL_SCRIPT = r"""
$ErrorActionPreference = 'Continue'
$log = '%(log)s'
$result = '%(result)s'
$svc = $null
try {
    $sc = '%(sc)s'
    "install %(service)s" | Set-Content -LiteralPath $log -Encoding ASCII
    $old = & '%(wg)s' /uninstalltunnelservice '%(name)s' 2>&1 | Out-String
    $oldCode = $LASTEXITCODE
    "old exit $oldCode`n$old" | Add-Content -LiteralPath $log
    $new = & '%(wg)s' /installtunnelservice '%(config)s' 2>&1 | Out-String
    $code = $LASTEXITCODE
    "install exit $code`n$new" | Add-Content -LiteralPath $log

    for ($i = 0; $i -lt %(lookup)s; $i++) {
        $svc = Get-Service -Name '%(service)s' -ErrorAction SilentlyContinue
        if ($svc) { break }
        Start-Sleep -Milliseconds %(lookup_ms)s
    }

    if (-not $svc) {
        Get-Service -Name '%(prefix)s*' -ErrorAction SilentlyContinue |
            ForEach-Object { $_.Name + ' ' + $_.Status } |
            Add-Content -LiteralPath $log
        "No tunnel service. install exit $code`n$new" |
            Set-Content -LiteralPath $result -Encoding ASCII
        exit 1
    }

    & $sc config '%(service)s' start= demand | Out-Null

    if ($svc.Status -ne 'Running') {
        Start-Service -Name '%(service)s' -ErrorAction Stop
    }

    '%(ok)s' | Set-Content -LiteralPath $result -Encoding ASCII
} catch {
    $_.Exception.Message | Set-Content -LiteralPath $result -Encoding ASCII
    exit 1
} finally {
    if ($svc) {
        & $sc stop '%(service)s' | Out-Null
    }
}
"""

UNINSTALL_SCRIPT = r"""
$ErrorActionPreference = 'Continue'
$result = '%(result)s'
try {
    $out = & '%(wg)s' /uninstalltunnelservice '%(name)s' 2>&1 |
        Out-String
    if ($LASTEXITCODE -ne 0 -and $out -notmatch 'does not exist') {
        $out | Set-Content -LiteralPath $result -Encoding ASCII
        exit 1
    }
    '%(ok)s' | Set-Content -LiteralPath $result -Encoding ASCII
} catch {
    $_.Exception.Message | Set-Content -LiteralPath $result -Encoding ASCII
    exit 1
}
"""

INSTALLER_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
try {
    Start-Process -FilePath '%(installer)s' -ArgumentList '/S' -Wait
    '%(ok)s' | Set-Content -LiteralPath '%(result)s' -Encoding ASCII
} catch {
    $_.Exception.Message |
        Set-Content -LiteralPath '%(result)s' -Encoding ASCII
    exit 1
}
"""


def _quote(text) -> str:
    """Escape a value for a single-quoted PowerShell literal."""
    return str(text).replace("'", "''")


def _run(argv: list[str], timeout: float):
    """Run a local command with a bounded wait and captured text."""
    return subprocess.run(
        argv,
        capture_output=True,
        text=True,
        timeout=timeout,
        creationflags=NO_WINDOW,
    )


def _sc(*args: str):
    """Run sc with the shared service timeout."""
    return _run([settings.SC, *args], settings.SERVICE_TIMEOUT)


def _wireguard() -> str:
    """Find the WireGuard executable, or return an empty string."""
    if settings.WIREGUARD_PATH:
        return settings.WIREGUARD_PATH

    for name in settings.WIREGUARD_NAMES:
        found = shutil.which(name)

        if found:
            return found

    standard = (
        settings.PROGRAM_FILES
        / settings.WIREGUARD_DIR
        / settings.WIREGUARD_EXE
    )

    if standard.is_file():
        return str(standard)

    return ""


def _wait_wireguard(seconds: float) -> str:
    """Poll for the executable while an installer settles."""
    deadline = time.time() + seconds

    while time.time() < deadline:
        found = _wireguard()

        if found:
            return found

        time.sleep(settings.TUNNEL_POLL)

    return ""


def _elevate(path: Path) -> str:
    """Run a script through an elevated PowerShell and return its output."""
    line = (
        f"$p = Start-Process -FilePath '{_quote(settings.POWERSHELL)}' "
        f"-ArgumentList '-NoProfile','-ExecutionPolicy','Bypass','-File',"
        f"'{_quote(path)}' -Verb RunAs -Wait -PassThru; exit $p.ExitCode"
    )
    proc = subprocess.run(
        [settings.POWERSHELL, "-NoProfile", "-Command", line],
        capture_output=True,
        text=True,
        timeout=settings.ELEVATE_TIMEOUT,
        creationflags=NO_WINDOW,
    )
    return (proc.stdout + "\n" + proc.stderr).strip()


def _read_result(result: Path, text: str) -> None:
    """Read the script's verdict and raise the clearest useful message."""
    if "cancel" in text.lower():
        raise RuntimeError("admin approval was canceled")

    try:
        answer = result.read_text(encoding="utf-8").strip()
    except OSError:
        answer = ""

    if answer != OK:
        raise RuntimeError(answer or text or "WireGuard setup failed")


def _run_elevated(script: str, folder, result) -> None:
    """Run a PowerShell script as admin and clean up both temp files."""
    path = Path(folder) / settings.SETUP_SCRIPT
    path.write_text(script, encoding="utf-8")
    result = Path(result)

    with suppress(OSError):
        result.unlink()

    try:
        _read_result(result, _elevate(path))
    finally:
        for item in (path, result):
            with suppress(OSError):
                item.unlink()


def _installer_script(installer: Path, result: Path) -> str:
    """PowerShell that silently installs the downloaded package."""
    return INSTALLER_SCRIPT % {
        "installer": _quote(installer),
        "result": _quote(result),
        "ok": _quote(OK),
    }


def _via_winget() -> str:
    """Try winget, returning the executable when it appears."""
    if not settings.WINGET:
        return ""

    try:
        _run(
            [
                settings.WINGET,
                "install",
                "--id",
                settings.WIREGUARD_ID,
                "--exact",
                "--silent",
                "--accept-package-agreements",
                "--accept-source-agreements",
                "--disable-interactivity",
            ],
            settings.WINGET_TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        term.warn("winget", exc)
        return ""

    return _wait_wireguard(settings.WINGET_WAIT)


def _download(url: str, target: Path) -> None:
    """Download an installer with a timeout and a hard size cap."""
    limit = settings.WIREGUARD_MAX
    payload = net.get(url, settings.WIREGUARD_WAIT, limit=limit)

    if len(payload) > limit:
        raise ValueError(
            "WireGuard installer is larger than " + str(limit) + " bytes"
        )

    target.write_bytes(payload)


def _via_installer(folder) -> str:
    """Download and silently install WireGuard, returning its executable."""
    installer = Path(folder) / settings.WIREGUARD_INSTALLER
    result = Path(folder) / settings.INSTALL_RESULT

    try:
        _download(settings.WIREGUARD_URL, installer)
    except (OSError, ValueError) as exc:
        raise RuntimeError(
            "WireGuard is missing and could not be downloaded. "
            "Install it from "
            + settings.WIREGUARD_DOCS
            + " then run "
            + settings.APP
            + " again."
        ) from exc

    try:
        _run_elevated(_installer_script(installer, result), folder, result)
    finally:
        with suppress(OSError):
            installer.unlink()

    found = _wait_wireguard(settings.WIREGUARD_WAIT)

    if found:
        return found

    raise RuntimeError(
        "WireGuard was installed but "
        + settings.WIREGUARD_EXE
        + " was not found. "
        "Open WireGuard once, then run " + settings.APP + " again."
    )


def ensure_wireguard(folder) -> str:
    """Return the WireGuard executable, installing it when missing."""
    found = _wireguard()

    if found:
        return found
    if os.name != "nt":
        raise RuntimeError("WireGuard setup is Windows-only")

    print("WireGuard is not installed. Installing it now...")
    found = _via_winget()

    if found:
        return found

    return _via_installer(folder)


def install(folder, config) -> str:
    """Install the tunnel service from a config and start it once."""
    if os.name != "nt":
        raise RuntimeError("WireGuard setup is Windows-only")

    folder = Path(folder)
    wg = ensure_wireguard(folder)
    service = PREFIX + settings.SERVICE_NAME
    result = folder / settings.WIREGUARD_RESULT
    script = INSTALL_SCRIPT % {
        "log": _quote(folder / settings.INSTALL_LOG),
        "result": _quote(result),
        "sc": _quote(settings.SC),
        "service": _quote(service),
        "name": _quote(settings.SERVICE_NAME),
        "wg": _quote(wg),
        "config": _quote(config),
        "lookup": settings.SERVICE_LOOKUP,
        "lookup_ms": settings.SERVICE_LOOKUP_MS,
        "prefix": _quote(PREFIX),
        "ok": _quote(OK),
    }
    _run_elevated(script, folder, result)
    return service


def _service_name(service: str) -> str:
    """Strip the WireGuard prefix from a full service name."""
    return service[len(PREFIX) :] if service.startswith(PREFIX) else service


def uninstall(service: str, folder) -> None:
    """Remove the tunnel service; a missing service is already done."""
    if os.name != "nt":
        return

    wg = _wireguard()

    if not wg:
        return

    result = Path(folder) / settings.WIREGUARD_RESULT
    script = UNINSTALL_SCRIPT % {
        "result": _quote(result),
        "wg": _quote(wg),
        "name": _quote(_service_name(service)),
        "ok": _quote(OK),
    }

    try:
        _run_elevated(script, folder, result)
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        term.warn("tunnel removal", exc)


def _check_spawn(proc) -> None:
    """Fail loudly when Windows refused the elevation prompt."""
    text = (proc.stderr + proc.stdout).strip()

    if "cancel" in text.lower():
        raise RuntimeError("admin approval was canceled")
    if proc.returncode != 0:
        raise RuntimeError(text or "tunnel needs admin")


def write_status(path, state: str, note: str = "") -> None:
    """Record the guard's state for the parent process."""
    store.write_json(path, {"state": state, "note": note, "at": time.time()})


def _status(path, state: str, note: str = "") -> None:
    """Write guard status, reporting a failure instead of hiding it."""
    try:
        write_status(path, state, note)
    except OSError as exc:
        term.warn("tunnel status", exc)


def log_line(path, text) -> None:
    """Append one line to the tunnel log, reporting a write failure."""
    try:
        with open(path, "a", encoding="utf-8") as file:
            file.write(str(text) + "\n")
    except OSError as exc:
        term.warn("tunnel log", exc)


class Tunnel:
    """One WireGuard tunnel service, started under an elevated guard."""

    def __init__(self, folder, service: str, prefix: str) -> None:
        """Remember where status, stop, and log files live."""
        self.folder = Path(folder)
        self.service = service
        self.prefix = prefix
        self.status = str(self.folder / settings.TUNNEL_STATUS)
        self.stop_file = str(self.folder / settings.TUNNEL_STOP)
        self.log = str(self.folder / settings.TUNNEL_LOG)

    def start(self) -> None:
        """Start the guard and wait until the tunnel reports ready."""
        data = store.read_json(self.status, {})

        if data.get("state") == READY:
            self.stop()

        self._clear()
        self._spawn()
        deadline = time.time() + settings.TUNNEL_READY

        while time.time() < deadline:
            data = store.read_json(self.status, {})

            if data.get("state") == READY:
                return
            if data.get("state") == ERROR:
                raise RuntimeError(data.get("note") or "tunnel failed")

            time.sleep(settings.TUNNEL_POLL)

        raise RuntimeError("tunnel start timed out")

    def stop(self) -> None:
        """Ask the guard to stop and wait a bounded time for it."""
        data = store.read_json(self.status, {})

        if data.get("state") in (STOPPED, ERROR):
            return

        try:
            Path(self.stop_file).write_text(
                settings.STOP_TEXT, encoding="utf-8"
            )
        except OSError as exc:
            term.warn("tunnel stop", exc)
            return

        deadline = time.time() + settings.TUNNEL_STOP_WAIT

        while time.time() < deadline:
            data = store.read_json(self.status, {})

            if data.get("state") in (STOPPED, ERROR):
                return

            time.sleep(settings.TUNNEL_POLL)

        term.warn("tunnel stop", "timed out")

    def _clear(self) -> None:
        """Remove the previous status and stop file."""
        for path in (self.status, self.stop_file):
            with suppress(OSError):
                Path(path).unlink()

    def _guard_args(self) -> list[str]:
        """Build the command line the elevated guard runs on."""
        return [
            "-B",
            "-m",
            __package__ + ".tunnel",
            "--guard",
            str(os.getpid()),
            self.service,
            self.status,
            self.stop_file,
            self.log,
            self.prefix,
        ]

    def _spawn(self) -> None:
        """Start the elevated guard process through PowerShell."""
        line = subprocess.list2cmdline(self._guard_args())
        root = Path(__file__).resolve().parents[1]
        command = (
            f"Start-Process -FilePath '{_quote(sys.executable)}' "
            f"-ArgumentList '{_quote(line)}' "
            f"-WorkingDirectory '{_quote(root)}' "
            "-Verb RunAs -WindowStyle Hidden"
        )
        proc = subprocess.run(
            [settings.POWERSHELL, "-NoProfile", "-Command", command],
            capture_output=True,
            text=True,
            timeout=settings.SPAWN_TIMEOUT,
        )
        _check_spawn(proc)


def service_state(service: str) -> str:
    """Ask Windows for the service state, or "" when it cannot answer."""
    try:
        text = _sc("query", service).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        term.warn("service query", exc)
        return ""

    if RUNNING in text:
        return RUNNING
    if HALTED in text:
        return HALTED

    return ""


def wait_state(service: str, wanted: str, seconds: float) -> None:
    """Wait for a service state, failing loudly on a timeout."""
    deadline = time.time() + seconds

    while time.time() < deadline:
        if service_state(service) == wanted:
            return

        time.sleep(settings.TUNNEL_POLL)

    raise RuntimeError("tunnel not " + wanted.lower())


def set_demand(service: str) -> None:
    """Make the service manual, so it never starts at boot."""
    result = _sc("config", service, "start=", "demand")

    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or "service config failed")


def start_service(service: str) -> None:
    """Start the tunnel service and let its addresses settle."""
    result = _sc("start", service)

    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or "service start failed")

    wait_state(service, RUNNING, settings.SERVICE_START)
    time.sleep(settings.SERVICE_SETTLE)


def stop_service(service: str) -> None:
    """Stop the tunnel service and wait for Windows to agree."""
    _sc("stop", service)
    wait_state(service, HALTED, settings.SERVICE_STOP)


def add_lanes(prefix: str, service: str, log) -> None:
    """Bind every lane address to the tunnel interface."""
    name = _service_name(service)
    lanes = Pool(prefix).lanes
    script = Path(log).with_name(settings.LANES_SCRIPT)
    rows = [
        'interface ipv6 add address "'
        + name
        + '" '
        + lane
        + "/"
        + str(settings.LANE_BITS)
        for lane in lanes
    ]
    store.write_text(script, "\n".join(rows) + "\n")

    try:
        result = _run(
            [settings.NETSH, "-f", str(script)],
            settings.SERVICE_TIMEOUT,
        )
    finally:
        with suppress(OSError):
            script.unlink()

    log_line(log, f"lanes {len(lanes)}; exit {result.returncode}")

    if result.returncode != 0:
        text = (result.stdout + result.stderr).strip()
        raise RuntimeError(text or "could not assign lane addresses")


def wait_parent(pid: int, stop_file: str) -> None:
    """Block until the parent exits or asks the guard to stop."""
    handle = win32.open_process(pid)

    if not handle:
        return

    try:
        while not Path(stop_file).exists():
            code = win32.wait(
                handle,
                int(settings.TUNNEL_POLL * settings.MS_SECOND),
            )

            if code == win32.WAIT_OBJECT:
                return
    finally:
        win32.close(handle)


def _guard_args() -> tuple:
    """Read the guard arguments, rejecting an incomplete command."""
    if len(sys.argv) < 8:
        raise SystemExit("usage: " + settings.APP + ".tunnel --guard ...")

    try:
        parent = int(sys.argv[2])
    except ValueError:
        raise SystemExit("parent pid is not a number") from None

    return (
        parent,
        sys.argv[3],
        sys.argv[4],
        sys.argv[5],
        sys.argv[6],
        sys.argv[7],
    )


def guard() -> int:
    """Run as admin: start the service, add lanes, and hold it open."""
    parent, service, status, stop_file, log, prefix = _guard_args()
    ready = False

    try:
        set_demand(service)
        start_service(service)
        add_lanes(prefix, service, log)
        _status(status, READY)
        ready = True
        wait_parent(parent, stop_file)
    except Exception as exc:
        _status(status, ERROR, str(exc))
        log_line(log, str(exc))
    finally:
        try:
            stop_service(service)
        except Exception as exc:
            log_line(log, str(exc))

            if ready:
                _status(status, ERROR, str(exc))
                ready = False

        if ready:
            _status(status, STOPPED)

    return 0


def main() -> int:
    """Entry point for the elevated guard process."""
    if "--guard" in sys.argv:
        return guard()

    print("usage: " + settings.APP + ".tunnel --guard ...")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
