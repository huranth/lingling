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
    update,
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
        f"    {settings.APP} update          install the newest build",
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
    data = profile.load(folder)

    if "--yes" not in args:
        if not sys.stdin.isatty():
            print("refusing to uninstall without --yes")
            return 1

        if not term.confirm(
            "Remove the " + settings.NAME + " profile and tunnel? [y/N] ",
            default=False,
        ):
            print("cancelled")
            return 0

    if data:
        try:
            tunnel.uninstall(data["service"], folder)
        except Exception as exc:
            term.warn("tunnel removal", exc)

    try:
        shutil.rmtree(folder)
    except FileNotFoundError:
        return 0
    except OSError as exc:
        term.warn("data folder removal", exc)
        return 1

    print(settings.NAME + " profile removed.")
    print(
        "Remove the package with: "
        + settings.PIP
        + " uninstall "
        + settings.PACKAGE
    )
    return 0


def _uninstall(args: list[str]) -> int:
    """Remove the saved profile and tunnel for this data folder."""
    folder = data_dir()
    return _locked(folder, lambda: _remove(folder, args))


def _setup(args: list[str]) -> int:
    """Run setup while holding the session lock."""
    folder = data_dir()
    return _locked(folder, lambda: setup.command(args))


def _start(folder, args: list[str], opencode: str) -> int:
    """Run setup first when needed, then start the session."""
    if not profile.complete(folder) and not setup.run(folder):
        return 1

    return route.run(folder, args, opencode)


def _session(args: list[str]) -> int:
    """Find OpenCode and start a session."""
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

    if profile.complete(folder) and not lock.owner(folder):
        code = update.launch_prompt(folder, args)
        if code is not None:
            return code

    return _locked(folder, lambda: _start(folder, args, opencode))


def main(argv: list[str]) -> int:
    """Dispatch one command line and return its exit code."""
    args = list(argv)
    first = args[0] if args else ""

    if first in ("setup", "--setup"):
        return _setup(args[1:])
    if first in ("update", "--update"):
        return update.update_command(args[1:])
    if first in ("uninstall", "--uninstall"):
        return _uninstall(args[1:])
    if first in ("--version", "-v"):
        print(settings.APP + " " + __version__)
        update.cached_hint(data_dir())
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
