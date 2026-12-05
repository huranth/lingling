"""Start a tunnel, proxy, watcher, and OpenCode for one session."""

import json
import os
import shutil
import subprocess
import sys
import threading
import time
from contextlib import suppress
from pathlib import Path
from typing import NamedTuple

from . import lock, profile, proof, settings, state, store, term, update
from .pool import Pool
from .proxy import Proxy
from .tunnel import Tunnel
from .watch import Actions, Signals, Watcher, _Start

LOCK = threading.Lock()


def _emit(folder):
    """Return an event writer that appends one JSON line per call."""
    path = Path(folder) / settings.ROUTE_LOG
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch(exist_ok=True)

    def emit(kind: str, **fields) -> None:
        """Append one event, with the clock last so a caller can override."""
        item = {
            "clock": time.strftime(settings.CLOCK_FORMAT),
            "kind": kind,
        }
        item.update(fields)

        with LOCK, open(path, "a", encoding="utf-8") as file:
            file.write(json.dumps(item, separators=(",", ":")) + "\n")

    return emit


def _lane(folder, pool: Pool) -> str:
    """Pick the freshest unspent lane, nearest after the remembered one.

    Walking the pool in order lands on whatever was tried last, and a lane
    that already answered with a limit is the worst place to start a session:
    the first request is refused and the chat looks dead before it begins.
    Choosing the lane that carried the least traffic today spends the quiet
    addresses first and leaves the busy ones for later, which is also what
    the free allowance rewards.
    """
    data = state.load(folder)
    spent = set(data["spent"])
    served = data.get("served", {})
    last = data.get("last")

    start = pool.lanes.index(last) + 1 if last in pool.lanes else 0
    order = [
        pool.lanes[(start + step) % len(pool.lanes)]
        for step in range(len(pool.lanes))
    ]
    free = [lane for lane in order if lane not in spent]

    if free:
        rank = {lane: index for index, lane in enumerate(order)}
        return min(free, key=lambda lane: (served.get(lane, 0), rank[lane]))

    raise RuntimeError(
        "every /"
        + str(settings.LANE_BITS)
        + " is spent -- wait for "
        + settings.RESET_TEXT
    )


def _base(binary: str) -> list[str]:
    """Wrap a batch launcher so Windows can execute it directly."""
    if binary.lower().endswith((".cmd", ".bat")):
        return [settings.CMD, "/c", binary]

    return [binary]


def _command(binary: str, args: list[str]) -> list[str]:
    """Build the full OpenCode command line."""
    return [*_base(binary), settings.OPENCODE_STANDALONE, *args]


def _plugin(root) -> None:
    """Replace the plugin copy so it always matches this build."""
    target = Path(root).joinpath(
        *settings.OPENCODE_CONFIG_HOME,
        *settings.PLUGIN_DIR,
    )
    source = Path(__file__).with_name(settings.PLUG_DIR)

    if target.is_dir():
        shutil.rmtree(target)
    elif target.exists():
        target.unlink()

    shutil.copytree(source, target)


def _home_env(root: Path) -> dict[str, str]:
    """Create the isolated HOME tree and return its four paths."""
    dirs = [root / name for name in settings.HOME_DIRS]

    for folder in dirs:
        folder.mkdir(parents=True, exist_ok=True)

    home = str(dirs[0])

    return {
        "HOME": home,
        "USERPROFILE": home,
        "XDG_CONFIG_HOME": str(dirs[1]),
        "XDG_DATA_HOME": str(dirs[2]),
        "XDG_CACHE_HOME": str(dirs[3]),
    }


# Numeric settings the TypeScript plugins read as text.
_NUMERIC_NAMES = (
    "RECOVER_POLL RESCUE_WAIT RESCUE_POLL RESCUE_CHECK "
    "RESCUE_SEEN RESCUE_TRIES RETRY_DELAY_MS TOKENS_K"
)


def _bridge_env(root: Path, proxy_url: str) -> dict[str, str]:
    """Values the Python watcher hands to the two TypeScript plugins."""
    parent = root.parent
    env = {
        "OPENCODE_CONFIG_DIR": str(
            root.joinpath(*settings.OPENCODE_CONFIG_HOME)
        ),
        "OPENCODE_CONFIG_CONTENT": settings.OPENCODE_CONFIG_CONTENT,
        "LINGLING_SWITCH_FILE": str(parent / settings.SWITCH_NAME),
        "LINGLING_NAME": settings.NAME,
        "LINGLING_TOAST": str(settings.TOAST_MS),
        "LINGLING_FREE_LIMIT": settings.FREE_LIMIT,
        "LINGLING_RECOVER_FILE": str(parent / settings.RECOVER_NAME),
        "LINGLING_HALT_FILE": str(parent / settings.HALT_NAME),
        "LINGLING_LIFT_FILE": str(parent / settings.LIFT_NAME),
        "LINGLING_CLAIMED_SUFFIX": settings.CLAIMED_SUFFIX,
        "LINGLING_FAIL_EVENTS": ",".join(settings.FAIL_EVENTS),
        "LINGLING_LIMIT_MARKERS": ",".join(settings.LIMIT_MARKERS),
        "LINGLING_FREE_SUFFIX": settings.FREE_SUFFIX,
        "LINGLING_PLUGIN_WALL": settings.PLUGIN_WALL,
        "LINGLING_PLUGIN_RESCUE": settings.PLUGIN_RESCUE,
        "HTTPS_PROXY": proxy_url,
        "HTTP_PROXY": proxy_url,
        "ALL_PROXY": proxy_url,
        "NO_PROXY": settings.NO_PROXY,
        "no_proxy": settings.NO_PROXY,
    }

    for name in _NUMERIC_NAMES.split():
        env["LINGLING_" + name] = str(getattr(settings, name))

    return env


def _env(root, proxy_url: str) -> dict[str, str]:
    """Build the child environment: isolated home, proxy, plugin knobs."""
    root = Path(root)
    env = os.environ.copy()
    env.update(_home_env(root))
    env.update(_bridge_env(root, proxy_url))

    for key in settings.OPENCODE_DROP:
        env.pop(key, None)

    return env


def _stop(proc) -> None:
    """Ask OpenCode to exit, then kill it after a bounded wait."""
    if proc is None:
        return

    try:
        proc.terminate()
        proc.wait(timeout=settings.OPENCODE_STOP)
    except subprocess.TimeoutExpired:
        proc.kill()

        with suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=settings.OPENCODE_STOP)
    except OSError as exc:
        term.warn("opencode stop", exc)


def _wait(proc, proof_proc) -> int:
    """Return OpenCode's code, or 0 when the proof console closes first."""
    while True:
        code = proc.poll()

        if code is not None:
            return code

        if proof_proc is not None and proof_proc.poll() is not None:
            _stop(proc)
            return 0

        time.sleep(settings.SESSION_POLL)


def _sibling(path: Path, suffix: str) -> Path:
    """Return a file next to path with a suffix appended."""
    return path.with_name(path.name + suffix)


def _interactive() -> bool:
    """Return True when a person can answer a prompt."""
    return bool(sys.stdin) and sys.stdin.isatty()


class _Run(NamedTuple):
    """What this launch asks OpenCode for: its flags and its program."""

    args: list[str]
    opencode: str


class Session:
    """Everything one launch owns, from the tunnel to the child process."""

    def __init__(self, folder, data: dict, run: _Run) -> None:
        """Load the profile and prepare this run's paths and state."""
        self.folder = Path(folder)
        self.args = list(run.args)
        self.opencode = run.opencode
        self.attached = False
        self.pool = Pool(data["prefix"])
        self.lane = ""
        self.saved = state.load(self.folder)
        self.root = self.folder / settings.UI_DIR
        self.emit = _emit(self.folder)
        self.tunnel = Tunnel(self.folder, data["service"], data["prefix"])
        self.proxy: Proxy | None = None
        self.proxy_url: str | None = None
        self.watcher: Watcher | None = None
        self.proof: subprocess.Popen | None = None
        self.proof_offset = 0
        self.child: subprocess.Popen | None = None
        self.check: update.Lookup | None = None
        self.pending_update: str | None = None
        self.offered = False
        self.log = self.folder / settings.ROUTE_LOG

    @classmethod
    def attach(cls, folder, data: dict, run: _Run) -> "Session":
        """Build a session that reuses the owning launch's proxy."""
        session = cls(folder, data, run)
        session.attached = True
        session.lane = ""
        return session

    def _actions(self) -> Actions:
        """Callbacks the watcher uses to keep state and move the proxy."""
        return Actions(
            emit=self.emit,
            rotate=self._rotate,
            spend=self._spend,
            count=self._count,
            reset=self._reset,
            signals=self._signals(),
        )

    def _spend(self, old: str) -> None:
        """Retire a lane for the rest of the day."""
        state.spend(self.folder, old)

    def _count(self, old: str) -> int:
        """Add one served request to a lane."""
        return state.count(self.folder, old)

    def _reset(self) -> None:
        """Forget the profile and counters for a fresh setup."""
        profile.remove(self.folder)
        state.clear(self.folder)

    def _rotate(self, old: str) -> str | None:
        """Move the proxy to the next free lane, or stay when none is left."""
        if self.proxy is None:
            return None
        if old != self.proxy.lane:
            return self.proxy.lane

        # A spent pool has to reach the watcher: it is the only signal that
        # the account is out, and it is what turns the next refusal into a
        # wall instead of a silent wait on a lane that cannot serve.
        next_lane = _lane(self.folder, self.pool)

        if next_lane == old:
            return old

        self.proxy.switch(next_lane)
        state.remember(self.folder, next_lane)
        self.emit("switch", lane=next_lane, note=old)
        return next_lane

    def _signals(self) -> Signals:
        """Signal paths shared with the plugin, with stale ones cleared."""
        switch = self.folder / settings.SWITCH_NAME
        recover = self.folder / settings.RECOVER_NAME
        reset = self.folder / settings.RESET_NAME
        halt = self.folder / settings.HALT_NAME
        lift = self.folder / settings.LIFT_NAME
        stale = (
            switch,
            _sibling(switch, settings.HANDLED_SUFFIX),
            recover,
            _sibling(recover, settings.TMP_SUFFIX),
            _sibling(recover, settings.CLAIMED_SUFFIX),
            reset,
            _sibling(reset, settings.HANDLED_SUFFIX),
            halt,
            lift,
            _sibling(lift, settings.HANDLED_SUFFIX),
        )

        for item in stale:
            with suppress(OSError):
                item.unlink()

        return Signals(
            switch=str(switch),
            recover=str(recover),
            reset=str(reset),
            halt=str(halt),
            lift=str(lift),
        )

    def start(self) -> None:
        """Bring up the tunnel and proxy, or attach to the shared one."""
        if self.attached:
            shared = self._shared()
            self.lane = shared["lane"]
            self.proxy_url = shared["proxy"]
            self.log.touch(exist_ok=True)
            self.emit("start", lane=self.lane, note="attached")
            return

        # Picked here, not in the constructor: an attached launch joins the
        # owner's lane and must not touch the pool at all.
        self.lane = _lane(self.folder, self.pool)
        self.tunnel.start()
        self.proxy = Proxy(self.lane, self.emit)
        self.proxy.start()
        self.proxy_url = self.proxy.url
        self.watcher = Watcher(
            str(self.root),
            _Start(self.lane, self.saved.get("served", {})),
            self._actions(),
        )
        self.watcher.start()
        state.remember(self.folder, self.lane)
        self.log.touch(exist_ok=True)
        self.proof_offset = self.log.stat().st_size
        self.emit("start", lane=self.lane)

    def _shared(self) -> dict[str, str]:
        """Wait for the owning session to publish its proxy and lane."""
        path = self.folder / settings.SESSION_STATE
        deadline = time.time() + settings.TUNNEL_READY

        while time.time() < deadline:
            owner = lock.owner(self.folder)

            if not owner:
                raise RuntimeError("the first Lingling has exited")

            data = store.read_json(path, {})

            if data.get("pid") == owner:
                proxy = data.get("proxy")
                lane = data.get("lane")

                if (
                    isinstance(proxy, str)
                    and proxy.startswith("http://")
                    and isinstance(lane, str)
                    and lane
                ):
                    return {"proxy": proxy, "lane": lane}

            time.sleep(settings.TUNNEL_POLL)

        raise RuntimeError("the first Lingling is still starting; try again")

    def _publish(self) -> None:
        """Publish this session's proxy so later launches can attach."""
        if not self.proxy_url:
            raise RuntimeError("proxy was not started")

        store.write_json(
            self.folder / settings.SESSION_STATE,
            {
                "pid": os.getpid(),
                "proxy": self.proxy_url,
                "lane": self.lane,
            },
        )

    def _remove_shared(self) -> None:
        """Remove the descriptor only when this process wrote it."""
        path = self.folder / settings.SESSION_STATE
        data = store.read_json(path, {})

        if data.get("pid") != os.getpid():
            return

        with suppress(OSError):
            path.unlink()

    def launch(self):
        """Copy the plugin, build the environment, and start OpenCode."""
        proxy_url = self.proxy_url

        if not proxy_url:
            raise RuntimeError("proxy was not started")

        if not self.attached:
            if self.proxy is None:
                raise RuntimeError("proxy was not started")

            self.proof = proof.spawn(self.log, self.proof_offset)
            _plugin(self.root)

            try:
                self._publish()
            except OSError as exc:
                term.warn("shared session", exc)

        env = _env(self.root, proxy_url)
        print(settings.APP + ": lane " + self.lane)
        print(settings.APP + ": starting OpenCode")

        return subprocess.Popen(
            _command(self.opencode, self.args),
            env=env,
        )

    def _stop_watcher(self) -> None:
        """Stop the watcher when one started."""
        if self.watcher:
            self.watcher.stop()

    def _stop_proof(self) -> None:
        """Stop the proof console when one started."""
        if not self.proof:
            return

        self.proof.terminate()
        self.proof.wait(timeout=settings.PROOF_STOP)

    def _stop_proxy(self) -> None:
        """Stop the proxy when one started."""
        if self.proxy:
            self.proxy.stop()

    def stop(self) -> None:
        """Stop everything started, reporting rather than hiding failures."""
        if self.attached:
            return

        steps = (
            ("watcher", self._stop_watcher),
            ("proof console", self._stop_proof),
            ("proxy", self._stop_proxy),
            ("tunnel", self.tunnel.stop),
        )

        try:
            for label, step in steps:
                try:
                    step()
                except Exception as exc:
                    term.warn(label, exc)
        finally:
            self._remove_shared()

    def start_update(self) -> None:
        """Start a quiet update check while the tunnel comes up."""
        if self.attached:
            return

        self.check = update.start()

    def _notice(self, version: str) -> None:
        """Show the one line every update offer starts with."""
        current = update.current_version()
        print()
        print(f"{settings.NAME} {version} is available (you're on {current}).")

    def _offer(self, version: str, question: str) -> bool:
        """Show the notice and ask once; False when declined or headless."""
        self._notice(version)
        self.offered = True

        if not _interactive():
            print("Update skipped: no terminal to confirm.")
            return False

        if term.confirm(question, default=True):
            return True

        print("Skipped.")
        return False

    def confirm_update(self) -> None:
        """Ask before the session whether to update when it ends."""
        if self.check is None:
            return

        self.check.wait(settings.UPDATE_TIMEOUT)
        version = self.check.latest

        if not version:
            return

        if self._offer(version, "Update after this session? [Y/n] "):
            self.pending_update = version
            print("Updating when the session ends.")

    def finish_update(self) -> None:
        """Install the accepted build, or offer a check that arrived late."""
        if self.check is None:
            return

        if not self.pending_update:
            if self.offered:
                return

            self.check.wait(settings.UPDATE_TIMEOUT)
            version = self.check.latest

            if not version:
                return
            if not self._offer(version, "Update before you go? [Y/n] "):
                return

            self.pending_update = version

        self._install_update(self.pending_update)

    def _install_update(self, version: str) -> None:
        """Start the detached install that runs after this process exits."""
        try:
            pid = update.schedule(self.folder, version)
        except Exception as exc:
            # Updates are optional; a failure must not hide the session result.
            term.warn("update", exc)
            return

        if pid is None:
            log = self.folder / settings.UPDATE_LOG
            term.warn("update", "could not start the update; see " + str(log))
            return

        print(f"Updating to {version} after {settings.NAME} exits.")

    def run(self) -> int:
        """Start the session, wait for OpenCode, then clean up."""
        try:
            self.start_update()
            self.start()
            self.confirm_update()
            self.child = self.launch()
            return _wait(self.child, self.proof)
        except KeyboardInterrupt:
            _stop(self.child)
            return 130
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            print(settings.APP + ": " + str(exc))
            return 1
        finally:
            try:
                self.stop()
            finally:
                self.finish_update()


def run(
    folder,
    args: list[str],
    opencode: str,
    attached: bool = False,
) -> int:
    """Run one OpenCode session on a fresh lane, or attach to the owner."""
    data = profile.load(folder)

    if not data:
        print(
            settings.APP
            + ": no setup profile -- run: "
            + settings.APP
            + " setup"
        )
        return 1

    run = _Run(list(args), opencode)
    session = (
        Session.attach(folder, data, run)
        if attached
        else Session(folder, data, run)
    )
    return session.run()
