"""Route helpers: lanes, commands, environment, and cleanup."""

import io
import json
import os
import subprocess
import unittest
from contextlib import ExitStack, contextmanager, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from typing import NamedTuple
from unittest.mock import Mock, patch

from lingling import route, settings, state, store
from tests.support import FIRST_LANE, PREFIX, temp_dir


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

    def test_prefers_the_least_served_lane(self):
        """A quiet address is chosen before a busy one."""
        with temp_dir() as folder:
            state.remember(folder, "a")

            for _ in range(4):
                state.count(folder, "b")

            self.assertEqual(route._lane(folder, self.pool()), "c")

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


@contextmanager
def spent_pool():
    """Make the lane picker report that every address is spent."""
    with patch(
        "lingling.route._lane",
        side_effect=RuntimeError("every /64 is spent"),
    ):
        yield


def owned(folder):
    """Make a session that owns its own tunnel and proxy."""
    return route.Session(
        folder,
        {"prefix": PREFIX, "service": "svc"},
        route._Run([], "opencode"),
    )


class PoolSpentTest(unittest.TestCase):
    """A spent prefix must reach the watcher and never crash an attach."""

    def test_attach_ignores_a_spent_pool(self):
        """Join the owner's lane even when every address is spent."""
        with temp_dir() as folder, spent_pool():
            session = route.Session.attach(
                folder,
                {"prefix": PREFIX, "service": "svc"},
                route._Run([], "opencode"),
            )

        self.assertEqual(session.lane, "")

    def test_rotate_surfaces_a_spent_pool(self):
        """Raise when the pool is spent so the watcher can wall the chat."""
        with temp_dir() as folder:
            session = owned(folder)
            session.proxy = Mock(lane=FIRST_LANE)

            with spent_pool(), self.assertRaises(RuntimeError):
                session._rotate(FIRST_LANE)


class SharedSessionTest(unittest.TestCase):
    """The owner publishes a route that attached launches reuse."""

    def build(self, folder):
        """Make an attached session with a live shared descriptor."""
        Path(folder, settings.SESSION_LOCK).write_text(
            str(os.getpid()), encoding="ascii"
        )
        store.write_json(
            Path(folder) / settings.SESSION_STATE,
            {
                "pid": os.getpid(),
                "proxy": "http://127.0.0.1:9",
                "lane": FIRST_LANE,
            },
        )
        return route.Session.attach(
            folder,
            {"prefix": PREFIX, "service": "svc"},
            route._Run([], "opencode"),
        )

    def test_start_reuses_the_shared_proxy(self):
        """Attaching starts no tunnel, proxy, watcher, or proof window."""
        with temp_dir() as folder:
            session = self.build(folder)

            with (
                patch.object(session.tunnel, "start") as tunnel_start,
                patch("lingling.route.Proxy") as proxy,
                patch("lingling.route.Watcher") as watcher,
                patch("lingling.route.proof.spawn") as spawn,
            ):
                session.start()

            tunnel_start.assert_not_called()
            proxy.assert_not_called()
            watcher.assert_not_called()
            spawn.assert_not_called()
            self.assertEqual(session.proxy_url, "http://127.0.0.1:9")
            self.assertEqual(session.lane, FIRST_LANE)
            self.assertIsNone(session.proxy)
            self.assertIsNone(session.proof)

    def test_launch_skips_the_plugin_and_proof(self):
        """The owner already copied the plugin and opened the proof."""
        with temp_dir() as folder:
            session = self.build(folder)
            session.proxy_url = "http://127.0.0.1:9"

            with (
                patch("lingling.route.proof.spawn") as spawn,
                patch("lingling.route._plugin") as plugin,
                patch("lingling.route.subprocess.Popen") as popen,
                redirect_stdout(io.StringIO()),
            ):
                popen.return_value = Mock()
                session.launch()

            spawn.assert_not_called()
            plugin.assert_not_called()
            env = popen.call_args.kwargs["env"]
            self.assertEqual(env["HTTPS_PROXY"], "http://127.0.0.1:9")

    def test_stop_leaves_the_shared_services_alone(self):
        """An attached exit does not stop the owner's tunnel or proof."""
        with temp_dir() as folder:
            session = self.build(folder)

            with patch.object(session.tunnel, "stop") as tunnel_stop:
                session.stop()

            tunnel_stop.assert_not_called()
            self.assertTrue((Path(folder) / settings.SESSION_STATE).is_file())

    def test_owner_publishes_the_shared_descriptor(self):
        """The proxy is discoverable before OpenCode starts."""
        with temp_dir() as folder:
            session = owned(folder)
            session.proxy = route.Proxy(FIRST_LANE)
            session.proxy.port = 9
            session.proxy_url = session.proxy.url

            with (
                patch("lingling.route.proof.spawn"),
                patch("lingling.route._plugin"),
                patch("lingling.route.subprocess.Popen") as popen,
                redirect_stdout(io.StringIO()),
            ):
                popen.return_value = Mock()
                session.launch()

            data = store.read_json(Path(folder) / settings.SESSION_STATE, {})

            self.assertEqual(data["pid"], os.getpid())
            self.assertEqual(data["proxy"], session.proxy_url)
            self.assertEqual(data["lane"], session.lane)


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


NO_CHECK = object()


class SessionCase(NamedTuple):
    """Inputs for one scripted session run."""

    latest: object = NO_CHECK
    code: object = 0
    effect: object = None
    answer: object = True


class SessionMocks(NamedTuple):
    """Mocks the update path calls during a scripted run."""

    check: object
    code: object
    tty: bool
    output: io.StringIO
    start: Mock
    launch: Mock
    stop: Mock
    begin: Mock
    schedule: Mock
    warn: Mock
    confirm: Mock


class SessionUpdateTest(unittest.TestCase):
    """Check at launch, ask, then install only after a yes."""

    def make_session(self):
        """Build the smallest Session the update path touches."""
        session = object.__new__(route.Session)
        session.folder = Path("/tmp")
        session.child = None
        session.proof = None
        session.check = None
        session.pending_update = None
        session.offered = False
        session.attached = False
        return session

    def run_session(self, case):
        """Run a session with the update boundary mocked."""
        session = self.make_session()
        check = None if case.latest is NO_CHECK else Mock(latest=case.latest)
        tty = case.answer is not None
        output = io.StringIO()
        mocks = SessionMocks(
            check=check,
            code=case.code,
            tty=tty,
            output=output,
            start=Mock(),
            launch=Mock(return_value=Mock()),
            stop=Mock(),
            begin=Mock(return_value=check),
            schedule=Mock(return_value=3, side_effect=case.effect),
            warn=Mock(),
            confirm=Mock(return_value=bool(case.answer)),
        )

        with self.patched(mocks):
            result = session.run()

        return SimpleNamespace(result=result, **mocks._asdict())

    @contextmanager
    def patched(self, mocks):
        """Patch every collaborator the update path touches."""
        with ExitStack() as stack:
            for patcher in (
                patch.object(route.Session, "start", mocks.start),
                patch.object(route.Session, "launch", mocks.launch),
                patch("lingling.route.update.start", mocks.begin),
                patch("lingling.route._wait", return_value=mocks.code),
                patch.object(route.Session, "stop", mocks.stop),
                patch("lingling.route.update.schedule", mocks.schedule),
                patch("lingling.route.term.warn", mocks.warn),
                patch("lingling.route._interactive", return_value=mocks.tty),
                patch("lingling.route.term.confirm", mocks.confirm),
                redirect_stdout(mocks.output),
            ):
                stack.enter_context(patcher)
            yield

    def test_accepted_update_does_not_stop_the_session(self):
        """The session still starts and runs when the update is accepted."""
        run = self.run_session(SessionCase("9.0.0", 7))

        self.assertEqual(run.result, 7)
        run.start.assert_called_once()
        run.launch.assert_called_once()
        run.begin.assert_called_once_with()
        run.check.wait.assert_called_once()
        run.stop.assert_called_once()
        run.confirm.assert_called_once()
        self.assertIn("after this session", run.confirm.call_args.args[0])
        run.schedule.assert_called_once_with(Path("/tmp"), "9.0.0")
        self.assertIn("9.0.0", run.output.getvalue())
        self.assertIn("is available", run.output.getvalue())

    def test_quiet_modes_start_without_scheduling(self):
        """No newer build and no check both leave the session alone."""
        cases = (("no update", None), ("no check", NO_CHECK))

        for label, latest in cases:
            with self.subTest(label=label):
                run = self.run_session(SessionCase(latest))

                self.assertEqual(run.result, 0)
                run.launch.assert_called_once()
                run.schedule.assert_not_called()
                run.confirm.assert_not_called()
                self.assertEqual(run.output.getvalue(), "")

    def test_schedule_failure_keeps_the_session_result_and_stops(self):
        """A failed schedule never hides the result or skips cleanup."""
        run = self.run_session(
            SessionCase("9.0.0", 7, effect=OSError("closed"))
        )

        self.assertEqual(run.result, 7)
        run.launch.assert_called_once()
        run.stop.assert_called_once()
        run.warn.assert_called_once()

    def test_declined_update_is_not_installed(self):
        """A no answer leaves the build alone and starts the session."""
        run = self.run_session(SessionCase("9.0.0", 0, answer=False))

        self.assertEqual(run.result, 0)
        run.launch.assert_called_once()
        run.confirm.assert_called_once()
        run.schedule.assert_not_called()
        self.assertIn("9.0.0", run.output.getvalue())

    def test_no_terminal_skips_the_update(self):
        """Without a terminal there is no safe way to ask."""
        run = self.run_session(SessionCase("9.0.0", 0, answer=None))

        self.assertEqual(run.result, 0)
        run.launch.assert_called_once()
        run.confirm.assert_not_called()
        run.schedule.assert_not_called()
        self.assertIn("no terminal", run.output.getvalue().lower())

    def test_attached_session_skips_the_update_check(self):
        """A second window does not race the owner's updater."""
        session = self.make_session()
        session.attached = True

        with patch("lingling.route.update.start") as start:
            session.start_update()

        start.assert_not_called()
        self.assertIsNone(session.check)

    def test_late_check_is_offered_after_the_session(self):
        """A check that missed launch still gets one offer at the end."""
        session = self.make_session()
        session.check = Mock(latest="9.0.0")
        output = io.StringIO()

        with (
            patch(
                "lingling.route.update.schedule", return_value=3
            ) as schedule,
            patch("lingling.route.term.confirm", return_value=True) as confirm,
            patch("lingling.route._interactive", return_value=True),
            redirect_stdout(output),
        ):
            session.finish_update()

        confirm.assert_called_once()
        schedule.assert_called_once_with(Path("/tmp"), "9.0.0")
        self.assertIn("before you go", confirm.call_args.args[0].lower())
        self.assertIn("9.0.0", output.getvalue())
