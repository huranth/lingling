"""Interactive Route64 profile setup, and flags for scripted setup."""

import shutil
import subprocess
import sys
from pathlib import Path

from . import data_dir, profile, settings, state, term, tunnel
from .pool import Pool


def _flag(args: list[str], name: str) -> str:
    """Return the value after a flag, or fail with a useful reason."""
    try:
        return args[args.index(name) + 1]
    except (ValueError, IndexError):
        raise ValueError(name + " needs a value") from None


def _read_file(path: str) -> str:
    """Read a config file after rejecting an oversized one."""
    target = Path(path).expanduser()

    if target.stat().st_size > settings.SETUP_MAX_CONFIG:
        raise ValueError(
            "config is larger than "
            + str(settings.SETUP_MAX_CONFIG)
            + " bytes"
        )

    return target.read_text(encoding="utf-8")


def _read_paste() -> str:
    """Read a pasted config until the EOF marker, with a size cap."""
    print()
    print(
        "Paste the WireGuard config. Finish with a line containing "
        + settings.SETUP_EOF
        + ":"
    )
    lines = []
    total = 0

    while True:
        try:
            line = input()
        except EOFError:
            break
        if line.strip() == settings.SETUP_EOF:
            break

        total += len(line) + 1

        if total > settings.SETUP_MAX_CONFIG:
            raise ValueError("pasted config is too large")

        lines.append(line)

    return "\n".join(lines) + "\n"


def _read_config(args: list[str]) -> str:
    """Read a config from --config, a pasted path, or pasted lines."""
    if "--config" in args:
        return _read_file(_flag(args, "--config"))

    print("Config path:")
    raw = input("> ").strip().strip('"')

    if raw and Path(raw).expanduser().is_file():
        return _read_file(raw)

    if raw and "[Interface]" in raw:
        if len(raw) > settings.SETUP_MAX_CONFIG:
            raise ValueError("pasted config is too large")
        return raw

    return _read_paste()


def _prefix(args: list[str]) -> str:
    """Read and normalize the routed prefix."""
    if "--prefix" in args:
        return profile.prefix_network(_flag(args, "--prefix"))

    print()
    print("Routed /" + str(settings.ROUTE_BITS) + " from List IP subnets:")
    print(
        "Not the config Address (the tunnel /" + str(settings.LANE_BITS) + ")."
    )
    raw = input("> ").strip()

    if not raw:
        raise ValueError("routed prefix is required")

    return profile.prefix_network(raw)


def _confirm(args: list[str]) -> bool:
    """Ask before changing the tunnel, unless --yes was passed."""
    if "--yes" in args:
        return True

    print()
    return term.confirm("Install this profile? [Y/n] ")


def _intro() -> None:
    """Explain where the two Route64 values come from."""
    print()
    print(term.paint(settings.NAME + " setup", settings.SETUP_HEAD_COLOR))
    print()
    print(
        settings.NETWORK
        + ": "
        + term.paint(settings.ROUTE64_URL, settings.SETUP_URL_COLOR)
    )
    print("Create a WireGuard tunnel and copy its config.")
    print(
        "Copy the routed /"
        + str(settings.ROUTE_BITS)
        + " from List IP subnets."
    )
    print()


def _reset(folder) -> None:
    """Remove the old tunnel and files, keeping today's state and lock."""
    data = profile.load(folder)

    if data:
        # uninstall already warns and keeps going when Windows refuses.
        tunnel.uninstall(data["service"], folder)

    folder = Path(folder)
    saved = state.load(folder) if state.path(folder).exists() else None
    folder.mkdir(parents=True, exist_ok=True)
    _wipe(folder)

    if saved:
        state.save(folder, saved)


def _wipe(folder: Path) -> None:
    """Delete everything except today's state and the session lock."""
    for item in folder.iterdir():
        if item.name in (settings.STATE_NAME, settings.SESSION_LOCK):
            continue

        try:
            shutil.rmtree(item) if item.is_dir() else item.unlink()
        except OSError as exc:
            term.warn("reset of " + item.name, exc)


def _interactive(args: list[str]) -> bool:
    """Require a terminal, or every flag a scripted setup needs."""
    if sys.stdin.isatty():
        return True

    flags = ("--config", "--prefix", "--yes")

    if all(flag in args for flag in flags):
        return True

    print(
        "setup needs a terminal, or pass "
        "--config <file> --prefix <subnet> --yes"
    )
    return False


def _validated(args: list[str]):
    """Read and validate the config and prefix, or None on bad input."""
    try:
        text = _read_config(args)
    except (OSError, ValueError) as exc:
        print("Could not read the config: " + str(exc))
        return None

    try:
        parsed = profile.parse(text)
    except ValueError as exc:
        print("Config is not valid: " + str(exc))
        return None

    print()
    print("Tunnel address  " + parsed["address"])
    print("Endpoint        " + parsed["endpoint"])

    try:
        prefix = _prefix(args)
    except (ValueError, IndexError) as exc:
        print("Prefix is not valid: " + str(exc))
        return None

    print("Rotating prefix " + prefix)
    print("Lanes           " + str(len(Pool(prefix).lanes)))

    if not _confirm(args):
        print("Nothing was changed.")
        return None

    return text, prefix


def _install(folder, text: str, prefix: str, old: dict | None) -> bool:
    """Store the profile and install the tunnel, undoing on failure."""
    try:
        profile.save(folder, text, prefix)
    except (OSError, ValueError) as exc:
        print("Could not save the profile: " + str(exc))
        return False

    try:
        tunnel.install(folder, profile.config_path(folder))
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        profile.remove(folder)
        print()
        print("Tunnel install failed: " + str(exc))
        print("Details: " + str(Path(folder) / settings.INSTALL_LOG))
        return False

    if not old or old.get("prefix") != prefix:
        state.save(folder, state.blank())

    return True


def _profile(folder, args: list[str], old: dict | None) -> bool:
    """Collect and install one profile; False when cancelled."""
    _intro()
    chosen = _validated(args)

    if chosen is None:
        return False

    text, prefix = chosen
    return _install(folder, text, prefix, old)


def run(folder, args: list[str] | None = None) -> bool:
    """Run setup, returning True when a profile is ready."""
    args = list(args or [])
    folder = Path(folder)
    old = profile.load(folder)

    if not _interactive(args):
        return False

    if "--reset" in args:
        _reset(folder)
        print("Old profile removed.")

    if profile.complete(folder) and "--reset" not in args:
        print(settings.NAME + " is already set up.")
        print("Run: " + settings.APP + " setup --reset")
        return True

    if not _profile(folder, args, old):
        return False

    print()
    print(term.paint("Setup complete.", settings.SETUP_OK_COLOR, tty=True))
    print(settings.NAME + " will start the tunnel when you open a session.")
    print("Run: " + settings.APP)
    return True


def command(args: list[str]) -> int:
    """Run setup for the default data folder and map success to a code."""
    return 0 if run(data_dir(), args) else 1
