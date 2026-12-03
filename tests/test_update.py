"""Version ordering, update lookup, and the detached installer."""

import io
import os
import sys
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from lingling import settings, update
from tests.support import check_order, temp_dir


class VersionTest(unittest.TestCase):
    """Parse and order the version forms this project publishes."""

    def test_numeric_and_post_releases_order_correctly(self):
        """Numeric parts and post releases sort above their older build."""
        check_order(self, update.key)

    def test_prefix_and_local_suffix_are_ignored(self):
        """A v prefix and a local build tag do not change the release."""
        self.assertEqual(update.key("v2.2.0+local"), update.key("2.2.0"))

    def test_junk_has_the_lowest_key(self):
        """Anything unreadable sorts below every real version."""
        self.assertEqual(update.key("junk"), (0, 0, 0, 0, 0))

    def test_version_text_accepts_published_forms(self):
        """The accepted forms come from the release naming rules."""
        values = ("2.2.0", "v2.2.0", "2.2.0+local", "2.2.0.post1")

        for value in values:
            self.assertEqual(update._version_text(value), value)

    def test_version_text_rejects_everything_else(self):
        """Short, empty, and pre-release strings are not accepted."""
        values = (None, "", "2.2", "release", "2.2.0-rc1", 220)

        for value in values:
            self.assertIsNone(update._version_text(value), value)

    def test_newer_compares_valid_versions(self):
        """Only two valid versions can be ordered."""
        self.assertTrue(update.is_newer("2.2.1", "2.2.0"))
        self.assertFalse(update.is_newer("2.2.0", "2.2.0"))
        self.assertFalse(update.is_newer(None, "2.2.0"))
        self.assertFalse(update.is_newer("2.2.1", "junk"))

    def test_current_version_is_a_string(self):
        """The running version is always readable."""
        self.assertIsInstance(update.current_version(), str)
        self.assertTrue(update.current_version())


class EnabledTest(unittest.TestCase):
    """Read the automatic update switch from the environment."""

    def test_off_words_disable_the_check(self):
        """Every listed spelling turns updates off."""
        words = ("off", "0", "no", "false", "none", "disable", "disabled")

        for word in words:
            with patch.dict(os.environ, {update.ENV_MODE: word}):
                self.assertFalse(update.enabled(), word)

    def test_default_and_unknown_are_on(self):
        """Unset or unrecognised text keeps automatic updates on."""
        for value in (None, "whatever"):
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop(update.ENV_MODE, None)

                if value is not None:
                    os.environ[update.ENV_MODE] = value

                self.assertTrue(update.enabled())


class ManifestTest(unittest.TestCase):
    """Read the project manifest without trusting junk."""

    def test_valid_manifest_names_the_latest(self):
        """The schema and a clean version are both required."""
        doc = {"schema": settings.UPDATE_SCHEMA, "latest": "2.2.0.post20"}

        with patch("lingling.update._json", return_value=doc):
            self.assertEqual(update._from_manifest(1), "2.2.0.post20")

    def test_wrong_schema_is_ignored(self):
        """A manifest from another protocol is not read."""
        doc = {"schema": settings.UPDATE_SCHEMA + 1, "latest": "9.9.9"}

        with patch("lingling.update._json", return_value=doc):
            self.assertIsNone(update._from_manifest(1))

    def test_junk_version_is_ignored(self):
        """A non-version in the manifest is not trusted."""
        doc = {"schema": settings.UPDATE_SCHEMA, "latest": "junk"}

        with patch("lingling.update._json", return_value=doc):
            self.assertIsNone(update._from_manifest(1))


class RegistryTest(unittest.TestCase):
    """Read the package registry as the fallback source."""

    def test_info_version_is_used(self):
        """The registry answer comes from info.version."""
        doc = {"info": {"version": "2.2.0.post20"}}

        with patch("lingling.update._json", return_value=doc):
            self.assertEqual(update._from_registry(1), "2.2.0.post20")

    def test_missing_info_is_ignored(self):
        """A document without info cannot name a version."""
        with patch("lingling.update._json", return_value={}):
            self.assertIsNone(update._from_registry(1))


class SourceTest(unittest.TestCase):
    """Use the manifest first and the registry only as a fallback."""

    def test_manifest_answer_stops_the_registry(self):
        """A manifest with a version never needs the registry."""
        with (
            patch(
                "lingling.update._from_manifest",
                return_value="2.2.0.post20",
            ) as manifest,
            patch("lingling.update._from_registry") as registry,
        ):
            self.assertEqual(update.latest(1), "2.2.0.post20")

        manifest.assert_called_once()
        registry.assert_not_called()

    def test_registry_is_the_fallback(self):
        """An empty manifest hands the remaining time to the registry."""
        with (
            patch("lingling.update._from_manifest", return_value=None),
            patch(
                "lingling.update._from_registry",
                return_value="2.2.0.post20",
            ) as registry,
        ):
            self.assertEqual(update.latest(1), "2.2.0.post20")

        registry.assert_called_once()
        self.assertGreater(registry.call_args.args[0], 0)

    def test_no_source_answers(self):
        """Both sources failing leaves an empty answer."""
        with (
            patch("lingling.update._from_manifest", return_value=None),
            patch("lingling.update._from_registry", return_value=None),
        ):
            self.assertIsNone(update.latest(1))

    def test_network_failure_is_quiet(self):
        """An offline launch prints nothing and tries again next time."""
        stderr = io.StringIO()

        with (
            patch(
                "lingling.update.net.get",
                side_effect=OSError("offline"),
            ),
            redirect_stderr(stderr),
        ):
            self.assertIsNone(update._json("https://x.test", 1))

        self.assertEqual(stderr.getvalue(), "")


class NewerTest(unittest.TestCase):
    """Offer a build only when it is actually newer than this one."""

    def test_newer_version_is_returned(self):
        """A newer published build is the answer."""
        with (
            patch(
                "lingling.update.latest",
                return_value="2.2.0.post20",
            ),
            patch(
                "lingling.update.current_version",
                return_value="2.2.0.post19",
            ),
        ):
            self.assertEqual(update.newer(1), "2.2.0.post20")

    def test_current_version_is_not_returned(self):
        """The build in hand is never offered again."""
        with (
            patch(
                "lingling.update.latest",
                return_value="2.2.0.post20",
            ),
            patch(
                "lingling.update.current_version",
                return_value="2.2.0.post20",
            ),
        ):
            self.assertIsNone(update.newer(1))

    def test_unknown_version_is_not_returned(self):
        """No published version means nothing to offer."""
        with patch("lingling.update.latest", return_value=None):
            self.assertIsNone(update.newer(1))


class LookupTest(unittest.TestCase):
    """Run one quiet lookup and keep its answer."""

    def test_lookup_records_the_answer(self):
        """The lookup stores whatever the sources return."""
        lookup = update.Lookup()

        with patch("lingling.update.newer", return_value="9.0.0"):
            lookup._run(1)

        self.assertEqual(lookup.latest, "9.0.0")

    def test_lookup_failure_is_reported(self):
        """An unexpected lookup failure warns instead of killing the run."""
        lookup = update.Lookup()

        with (
            patch("lingling.update.newer", side_effect=OSError("offline")),
            patch("lingling.update.term.warn") as warn,
        ):
            lookup._run(1)

        self.assertIsNone(lookup.latest)
        warn.assert_called_once()

    def test_start_is_none_when_off(self):
        """Off mode starts no thread."""
        with patch("lingling.update.enabled", return_value=False):
            self.assertIsNone(update.start())

    def test_start_returns_the_started_lookup(self):
        """The caller gets the object it can wait on and read."""
        lookup = Mock()

        with (
            patch("lingling.update.enabled", return_value=True),
            patch("lingling.update.Lookup") as factory,
        ):
            factory.return_value.start.return_value = lookup
            self.assertIs(update.start(), lookup)

        factory.return_value.start.assert_called_once_with()


class CommandTest(unittest.TestCase):
    """Build the exact install command for the offered release."""

    def test_pip_command_pins_the_offered_version(self):
        """The exact release is installed without the pip cache."""
        with patch(
            "lingling.update.install_method", return_value=settings.PIP
        ):
            command = update.upgrade_command("9.0.0")

        self.assertEqual(
            command,
            [
                sys.executable or settings.PYTHON,
                "-m",
                settings.PIP,
                "install",
                "--upgrade",
                "--no-cache-dir",
                "lingling==9.0.0",
            ],
        )

    def test_invalid_version_is_not_pinned(self):
        """An unreadable version leaves the package unpinned."""
        with patch(
            "lingling.update.install_method", return_value=settings.PIP
        ):
            command = update.upgrade_command("junk")

        self.assertIn(settings.PACKAGE, command)
        self.assertNotIn("lingling==junk", command)

    def test_tool_managers_upgrade_through_their_own_command(self):
        """A pipx or uv install is upgraded through its own tool."""
        cases = (
            (settings.PIPX_LABEL, "/bin/pipx", ["upgrade"]),
            (settings.UV_LABEL, "/bin/uv", ["tool", "upgrade"]),
        )

        for method, exe, action in cases:
            with (
                self.subTest(method=method),
                patch(
                    "lingling.update.install_method",
                    return_value=method,
                ),
                patch(
                    "lingling.update.shutil.which",
                    return_value=exe,
                ),
            ):
                self.assertEqual(
                    update.upgrade_command("9.0.0"),
                    [exe, *action, settings.PACKAGE],
                )

    def test_missing_pipx_falls_back_to_pip(self):
        """A missing pipx never leaves the update without a command."""
        with (
            patch(
                "lingling.update.install_method",
                return_value=settings.PIPX_LABEL,
            ),
            patch("lingling.update.shutil.which", return_value=None),
        ):
            command = update.upgrade_command("9.0.0")

        self.assertIn("-m", command)
        self.assertIn("lingling==9.0.0", command)


class ScheduleTest(unittest.TestCase):
    """Start a detached installer that waits for this process to exit."""

    def test_schedule_passes_the_offered_version(self):
        """The helper receives the version, not a floating package."""
        with (
            patch(
                "lingling.update.upgrade_command",
                return_value=["x"],
            ) as command,
            patch("lingling.update._log_handle", return_value=None),
        ):
            self.assertIsNone(update.schedule("/tmp", version="9.0.0"))

        command.assert_called_once_with("9.0.0")

    def test_schedule_starts_the_helper(self):
        """The helper command carries this pid and the install command."""
        log = io.StringIO()
        proc = SimpleNamespace(pid=12)

        with (
            patch(
                "lingling.update.upgrade_command",
                return_value=["pip", "install", "lingling==9.0.0"],
            ),
            patch("lingling.update._log_handle", return_value=log),
            patch(
                "lingling.update._spawn_helper",
                return_value=proc,
            ) as spawn,
            patch(
                "lingling.update.helper_python",
                return_value="python",
            ),
            patch("lingling.update.os.getpid", return_value=99),
        ):
            self.assertEqual(update.schedule("/tmp", "9.0.0"), 12)

        command = spawn.call_args.args[0]
        self.assertEqual(command[:4], ["python", "-c", update._HELPER, "99"])
        self.assertEqual(
            command[4:],
            ["pip", "install", "lingling==9.0.0"],
        )
        self.assertTrue(log.closed)

    def test_schedule_reports_a_failed_helper(self):
        """A helper that cannot start leaves no pid behind."""
        with (
            patch("lingling.update.upgrade_command", return_value=["x"]),
            patch(
                "lingling.update._log_handle",
                return_value=io.StringIO(),
            ),
            patch("lingling.update._spawn_helper", return_value=None),
        ):
            self.assertIsNone(update.schedule("/tmp", "9.0.0"))

    def test_helper_is_valid_python(self):
        """The stand-alone helper must compile on its own."""
        compile(update._HELPER, "<helper>", "exec")


class TempFolderTest(unittest.TestCase):
    """A real data folder receives the detached log."""

    def test_schedule_writes_the_header(self):
        """The log names the build that scheduled the install."""
        with temp_dir() as folder:
            log = update._log_handle(folder)

            assert log is not None
            update._log_header(log)
            log.close()

            path = Path(folder) / settings.UPDATE_LOG
            text = path.read_text(encoding="utf-8")

        self.assertIn(settings.APP, text)
        self.assertIn(update.current_version(), text)
