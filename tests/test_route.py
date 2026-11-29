"""Route helpers: lanes, commands, environment, and cleanup."""

import json
import os
import subprocess
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from lingling import route, settings, state
from tests.support import temp_dir


class FakeProc:
    """A child process stand-in with a fixed exit code."""

    def __init__(self, code=0):
        """Set the code poll returns."""
        self.code = code
        self.terminated = False
        self.killed = False

    def poll(self):
        """Report the fixed exit code."""
        return self.code

    def terminate(self):
        """Record a polite stop."""
        self.terminated = True

    def kill(self):
        """Record a hard stop."""
        self.killed = True

    def wait(self, timeout=None):
        """Pretend the process exits at once."""
        return 0


class RunningProc(FakeProc):
    """A process that only exits when it is stopped."""

    def __init__(self):
        """Start as running."""
        super().__init__(None)

    def terminate(self):
        """Record the stop and flip poll to exited."""
        self.terminated = True
        self.code = 0


class SlowProc(FakeProc):
    """A process whose first wait times out."""

    def wait(self, timeout=None):
        """Time out until kill is called."""
        if not self.killed:
            raise subprocess.TimeoutExpired("opencode", timeout)

        return 0


class LaneTest(unittest.TestCase):
    """Choose the next free lane."""

    def pool(self):
        """Return a tiny lane list for state tests."""
        return SimpleNamespace(lanes=["a", "b", "c"])

    def lane(self, remembered, spent):
        """Return the next lane after the given state."""
        with temp_dir() as folder:
            state.remember(folder, remembered)
            for name in spent:
                state.spend(folder, name)
            return route._lane(folder, self.pool())

    def test_starts_after_the_remembered_lane(self):
        """The remembered lane is not reused first."""
        self.assertEqual(self.lane("a", []), "b")

    def test_skips_spent_lanes(self):
        """A spent lane is skipped."""
        self.assertEqual(self.lane("a", ["b"]), "c")

    def test_wraps_around(self):
        """The search wraps to the start of the prefix."""
        self.assertEqual(self.lane("c", ["a"]), "b")

    def test_exhausted_prefix_fails_loudly(self):
        """Every lane spent is an error, not a silent reuse."""
        with temp_dir() as folder:
            for lane in ("a", "b", "c"):
                state.spend(folder, lane)

            with self.assertRaises(RuntimeError):
                route._lane(folder, self.pool())


class CommandTest(unittest.TestCase):
    """Build a command line without a shell."""

    def test_plain_executable(self):
        """A normal binary is passed through with the standalone flag."""
        with patch.object(settings, "OPENCODE_STANDALONE", "--standalone"):
            self.assertEqual(
                route._command("opencode", ["--model", "m"]),
                ["opencode", "--standalone", "--model", "m"],
            )

    def test_batch_launcher_uses_cmd(self):
        """A .cmd launcher needs cmd /c on Windows."""
        with patch.object(settings, "CMD", "cmd.exe"):
            self.assertEqual(
                route._command("C:\\bin\\opencode.cmd", []),
                ["cmd.exe", "/c", "C:\\bin\\opencode.cmd", "--standalone"],
            )


class EnvTest(unittest.TestCase):
    """Build an isolated child environment."""

    def test_home_and_proxy_are_isolated(self):
        """HOME, XDG, and the proxy vars point where they should."""
        with temp_dir() as folder:
            root = Path(folder) / "ui"

            with patch.dict(os.environ, {"OPENCODE_API_KEY": "secret"}):
                env = route._env(root, "http://127.0.0.1:9")

            self.assertEqual(env["HOME"], str(root / "home"))
            self.assertEqual(env["USERPROFILE"], str(root / "home"))
            self.assertEqual(env["HTTPS_PROXY"], "http://127.0.0.1:9")
            self.assertEqual(env["NO_PROXY"], settings.NO_PROXY)
            self.assertNotIn("OPENCODE_API_KEY", env)
            self.assertTrue((root / "home").is_dir())

    def test_plugin_knobs_are_passed(self):
        """The plugin reads the same limits the watcher uses."""
        with temp_dir() as folder:
            root = Path(folder) / "ui"
            env = route._env(root, "http://127.0.0.1:9")

            self.assertEqual(
                env["LINGLING_RETRY_DELAY_MS"],
                str(settings.RETRY_DELAY_MS),
            )
            self.assertEqual(
                env["LINGLING_LIMIT_MARKERS"],
                ",".join(settings.LIMIT_MARKERS),
            )


class EventTest(unittest.TestCase):
    """Write the route log the proof console reads."""

    def test_emit_appends_one_json_line(self):
        """An event is one parseable line with a clock."""
        with temp_dir() as folder:
            emit = route._emit(folder)
            emit("start", lane="a600")
            lines = (
                (Path(folder) / settings.ROUTE_LOG)
                .read_text(encoding="utf-8")
                .splitlines()
            )
            event = json.loads(lines[0])

            self.assertEqual(len(lines), 1)
            self.assertEqual(event["kind"], "start")
            self.assertEqual(event["lane"], "a600")
            self.assertIn("clock", event)


class PluginTest(unittest.TestCase):
    """Copy the plugin next to the isolated OpenCode config."""

    def test_plugin_is_copied(self):
        """The plugin directory ends up under the config home."""
        with temp_dir() as folder:
            root = Path(folder) / "ui"

            route._plugin(root)

            target = root.joinpath(
                *settings.OPENCODE_CONFIG_HOME,
                *settings.PLUGIN_DIR,
            )

            self.assertTrue((target / "index.ts").is_file())
            self.assertTrue((target / "package.json").is_file())


class StopTest(unittest.TestCase):
    """Stop children without hanging or hiding the failure."""

    def test_stop_none_is_safe(self):
        """Cleanup may run before a child exists."""
        route._stop(None)

    def test_stop_terminates_a_running_child(self):
        """A cooperative child is asked to stop once."""
        proc = FakeProc()

        route._stop(proc)

        self.assertTrue(proc.terminated)

    def test_stop_kills_after_a_timeout(self):
        """A child that ignores terminate is killed."""
        proc = SlowProc()

        route._stop(proc)

        self.assertTrue(proc.terminated)
        self.assertTrue(proc.killed)

    def test_wait_stops_when_the_proof_console_closes(self):
        """Closing the proof console ends the session cleanly."""
        child = RunningProc()

        code = route._wait(child, FakeProc(0))

        self.assertEqual(code, 0)
        self.assertTrue(child.terminated)
