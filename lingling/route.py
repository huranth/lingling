"""Start a tunnel, proxy, watcher, and OpenCode for one session."""

import json
import os
import shutil
import subprocess
import threading
import time
from contextlib import suppress
from pathlib import Path

from . import profile, proof, settings, state, term, update
from .pool import Pool
from .proxy import Proxy
from .tunnel import Tunnel
from .watch import Actions, Signals, Watcher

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
    """Pick the next unspent lane after the remembered one."""
    data = state.load(folder)
    spent = set(data["spent"])
    last = data.get("last")

    start = pool.lanes.index(last) + 1 if last in pool.lanes else 0

    for step in range(len(pool.lanes)):
        lane = pool.lanes[(start + step) % len(pool.lanes)]

        if lane not in spent:
            return lane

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


def _bridge_env(root: Path, proxy_url: str) -> dict[str, str]:
    """Values the Python watcher hands to the two TypeScript plugins."""
    parent = root.parent

    return {
        "OPENCODE_CONFIG_DIR": str(
            root.joinpath(*settings.OPENCODE_CONFIG_HOME)
        ),
        "OPENCODE_CONFIG_CONTENT": settings.OPENCODE_CONFIG_CONTENT,
        "LINGLING_SWITCH_FILE": str(parent / settings.SWITCH_NAME),
        "LINGLING_NAME": settings.NAME,
        "LINGLING_TOAST": str(settings.TOAST_MS),
        "LINGLING_FREE_LIMIT": settings.FREE_LIMIT,
        "LINGLING_RECOVER_FILE": str(parent / settings.RECOVER_NAME),
        "LINGLING_RECOVER_POLL": str(settings.RECOVER_POLL),
        "LINGLING_RESCUE_WAIT": str(settings.RESCUE_WAIT),
        "LINGLING_RESCUE_POLL": str(settings.RESCUE_POLL),
        "LINGLING_RESCUE_CHECK": str(settings.RESCUE_CHECK),
        "LINGLING_RESCUE_SEEN": str(settings.RESCUE_SEEN),
        "LINGLING_RESCUE_TRIES": str(settings.RESCUE_TRIES),
        "LINGLING_RETRY_DELAY_MS": str(settings.RETRY_DELAY_MS),
        "LINGLING_TOKENS_K": str(settings.TOKENS_K),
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


class Session:
    """Everything one launch owns, from the tunnel to the child process."""

    def __init__(
        self, folder, data: dict, args: list[str], opencode: str
    ) -> None:
        """Load the profile and prepare this run's paths and state."""
        self.folder = Path(folder)
        self.data = data
        self.args = list(args)
        self.opencode = opencode
        self.pool = Pool(data["prefix"])
        self.lane = _lane(self.folder, self.pool)
        self.saved = state.load(self.folder)
        self.root = self.folder / settings.UI_DIR
        self.emit = _emit(self.folder)
        self.tunnel = Tunnel(self.folder, data["service"], data["prefix"])
        self.proxy: Proxy | None = None
        self.watcher: Watcher | None = None
        self.proof: subprocess.Popen | None = None
        self.child: subprocess.Popen | None = None
        self.check: update.Check | None = None
        self.log = self.folder / settings.ROUTE_LOG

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

        try:
            next_lane = _lane(self.folder, self.pool)
        except RuntimeError:
            return None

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
        stale = (
            switch,
            _sibling(switch, settings.HANDLED_SUFFIX),
            recover,
            _sibling(recover, settings.TMP_SUFFIX),
            _sibling(recover, settings.CLAIMED_SUFFIX),
            reset,
            _sibling(reset, settings.HANDLED_SUFFIX),
        )

        for item in stale:
            with suppress(OSError):
                item.unlink()

        return Signals(
            switch=str(switch),
            recover=str(recover),
            reset=str(reset),
        )

    def start(self) -> None:
        """Bring up the tunnel, proxy, watcher, and proof console."""
        self.tunnel.start()
        self.proxy = Proxy(self.lane, self.emit)
        self.proxy.start()
        self.watcher = Watcher(
            str(self.root),
            self.lane,
            self._actions(),
            self.saved.get("served", {}),
        )
        self.watcher.start()
        state.remember(self.folder, self.lane)
        self.log.touch(exist_ok=True)
        self.proof = proof.spawn(self.log, self.log.stat().st_size)
        self.emit("start", lane=self.lane)

    def check_update(self) -> None:
        """Check for a newer release and schedule it after this session."""
        self.check = update.start(self.folder)
        update.emit(self.check)

        if self.check is not None:
            update.auto_install(self.folder, self.check.info)

    def launch(self):
        """Copy the plugin, build the environment, and start OpenCode."""
        if self.proxy is None:
            raise RuntimeError("proxy was not started")

        _plugin(self.root)
        env = _env(self.root, self.proxy.url)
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
        steps = (
            ("watcher", self._stop_watcher),
            ("proof console", self._stop_proof),
            ("proxy", self._stop_proxy),
            ("tunnel", self.tunnel.stop),
        )

        for label, step in steps:
            try:
                step()
            except Exception as exc:
                term.warn(label, exc)

    def run(self) -> int:
        """Start the session, wait for OpenCode, then clean up."""
        try:
            self.start()
            self.check_update()
            self.child = self.launch()
            return _wait(self.child, self.proof)
        except KeyboardInterrupt:
            _stop(self.child)
            return 130
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            print(settings.APP + ": " + str(exc))
            return 1
        finally:
            self.stop()


def run(folder, args: list[str], opencode: str) -> int:
    """Run one OpenCode session on a fresh lane."""
    data = profile.load(folder)

    if not data:
        print(
            settings.APP
            + ": no setup profile -- run: "
            + settings.APP
            + " setup"
        )
        return 1

    return Session(folder, data, args, opencode).run()
