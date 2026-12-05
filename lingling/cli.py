"""Command line entry: pick a command, then hand it the data folder."""

import shutil
import sys
from collections.abc import Callable

from . import (
    __version__,
    data_dir,
    lock,
    profile,
    route,
    settings,
    setup,
    term,
    tunnel,
)

HELP = "\n".join(
    (
        f"{settings.APP} -- OpenCode over local {settings.NETWORK} tunnels",
        "",
        f"    {settings.APP}                 start a session",
        f"    {settings.APP} setup           set up or replace your "
        f"{settings.NETWORK} profile",
        f"    {settings.APP} setup --reset   remove the old profile,",
        "then run setup again",
        f"    {settings.APP} uninstall       remove the profile and tunnel",
        "",
        "The first launch runs setup automatically.",
        "",
    )
)


def _busy(other: int) -> int:
    """Tell the user another session holds the lock."""
    running = f" (pid {other})" if other > 0 else ""
    print(settings.APP + " is already running" + running)
    return 1


def _locked(folder, work: Callable[[], int]) -> int:
    """Run work under the session lock, or report the current owner."""
    other = lock.claim(folder)

    if other:
        return _busy(other)

    try:
        return work()
    finally:
        lock.release(folder)


def _remove(folder, args: list[str]) -> int:
    """Confirm, remove the tunnel, then delete the data folder."""
    stop = _confirm_remove(args)

    if stop is not None:
        return stop

    stop = _drop(profile.load(folder), folder)

    if stop is not None:
        return stop

    print(settings.NAME + " profile removed.")
    print(
        "Remove the package with: "
        + settings.PIP
        + " uninstall "
        + settings.PACKAGE
    )
    return 0


def _confirm_remove(args: list[str]) -> int | None:
    """Ask before uninstalling; return an exit code when nothing is removed."""
    if "--yes" in args:
        return None

    if not sys.stdin.isatty():
        print("refusing to uninstall without --yes")
        return 1

    if not term.confirm(
        "Remove the " + settings.NAME + " profile and tunnel? [y/N] ",
        default=False,
    ):
        print("cancelled")
        return 0

    return None


def _drop(data, folder) -> int | None:
    """Remove the tunnel and the data folder; return a code on failure."""
    if data:
        # uninstall already warns and keeps going when Windows refuses.
        tunnel.uninstall(data["service"], folder)

    try:
        shutil.rmtree(folder)
    except FileNotFoundError:
        return 0
    except OSError as exc:
        term.warn("data folder removal", exc)
        return 1

    return None


def _uninstall(args: list[str]) -> int:
    """Remove the saved profile and tunnel for this data folder."""
    folder = data_dir()
    return _locked(folder, lambda: _remove(folder, args))


def _setup(args: list[str]) -> int:
    """Run setup while holding the session lock."""
    folder = data_dir()
    return _locked(folder, lambda: setup.command(args))


def _start(
    folder, args: list[str], opencode: str, attached: bool = False
) -> int:
    """Run setup first when needed, then start or attach to a session."""
    if not profile.complete(folder):
        if attached:
            print(
                settings.APP
                + ": the first Lingling is still setting up; try again."
            )
            return 1

        if not setup.run(folder):
            return 1

    return route.run(folder, args, opencode, attached=attached)


def _session(args: list[str]) -> int:
    """Find OpenCode and start or attach to a session."""
    opencode = shutil.which(settings.OPENCODE)

    if opencode is None:
        print(
            settings.APP
            + ": couldn't find `"
            + settings.OPENCODE
            + "` on your PATH."
        )
        print("Install it first: " + settings.OPENCODE_URL)
        return 1

    folder = data_dir()
    other = lock.claim(folder)

    if other == 0:
        try:
            return _start(folder, args, opencode)
        finally:
            lock.release(folder)

    if other > 0:
        return _start(folder, args, opencode, attached=True)

    live = lock.owner(folder)

    if live:
        return _start(folder, args, opencode, attached=True)

    return _busy(0)


def main(argv: list[str]) -> int:
    """Dispatch one command line and return its exit code."""
    args = list(argv)
    first = args[0] if args else ""

    if first in ("setup", "--setup"):
        return _setup(args[1:])
    if first in ("update", "--update"):
        print(
            settings.APP
            + " updates itself -- start a session; when a newer version "
            "is found it asks before installing it."
        )
        return 0
    if first in ("uninstall", "--uninstall"):
        return _uninstall(args[1:])
    if first in ("--version", "-v"):
        print(settings.APP + " " + __version__)
        return 0
    if first in ("--help", "-h"):
        print(HELP)
        return 0

    return _session(args)


def entry() -> None:
    """Console entry point: turn a closed session into exit code 130."""
    try:
        sys.exit(main(sys.argv[1:]))
    except KeyboardInterrupt:
        print(settings.APP + ": closed")
        sys.exit(130)
