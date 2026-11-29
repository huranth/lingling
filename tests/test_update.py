"""Update versioning, caching, and notices."""

import io
import os
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from typing import ClassVar
from unittest.mock import patch

from lingling import settings, store, update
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


class BehindTest(unittest.TestCase):
    """Decide whether this build needs an update."""

    def test_newer_release_or_higher_floor_is_behind(self):
        """A newer release or a higher floor means behind; equal does not."""
        cases = [
            ({"latest": "2.2.1"}, True),
            ({"latest": "2.2.0"}, False),
            ({"min_supported": "2.3.0"}, True),
            ({"min_supported": "2.2.0"}, False),
        ]

        for info, expected in cases:
            with self.subTest(info=info):
                self.assertEqual(update.behind(info, "2.2.0"), expected)

    def test_missing_info_is_not_behind(self):
        """No answer is not a reason to nag or install."""
        self.assertFalse(update.behind(None))
        self.assertFalse(update.behind({}))


class NoticeTest(unittest.TestCase):
    """Build the lines shown on launch."""

    def test_off_mode_is_silent(self):
        """Turning checks off silences every line."""
        info = {"latest": "9.0.0", "notice": "changed"}

        self.assertEqual(update.notice_lines(info, "2.2.0", "off"), [])

    def test_current_build_is_silent(self):
        """Nothing prints when there is nothing newer."""
        self.assertEqual(
            update.notice_lines({"latest": "2.2.0"}, "2.2.0", "auto"),
            [],
        )

    def test_auto_mode_offers_the_new_build(self):
        """Auto mode names the version and leaves the prompt to launch."""
        lines = update.notice_lines(
            {"latest": "9.0.0", "notice": "changed"},
            "2.2.0",
            "auto",
        )

        self.assertEqual(
            lines,
            [
                "changed",
                "Lingling 9.0.0 is available (you have 2.2.0).",
            ],
        )

    def test_notify_mode_adds_the_command(self):
        """Notify mode tells the user which command to run."""
        lines = update.notice_lines({"latest": "9.0.0"}, "2.2.0", "notify")

        self.assertEqual(
            lines,
            [
                "Lingling 9.0.0 is available (you have 2.2.0).",
                "Run: lingling update",
            ],
        )

    def test_below_floor_warns_before_any_version_offer(self):
        """A build below the supported floor gets the stronger warning."""
        info = {"latest": "9.0.0", "min_supported": "8.0.0"}

        lines = update.notice_lines(info, "2.2.0", "auto")

        self.assertEqual(
            lines,
            ["Lingling 2.2.0 is older than the supported floor 8.0.0."],
        )


class CacheTest(unittest.TestCase):
    """Cache answers and reuse them for the right lifetime."""

    def test_fresh_answer_is_reused(self):
        """A recent answer is fresh while its lifetime holds."""
        now = 1_000_000
        info = {"latest": "0.0.1", "checked_at": now - 10}

        self.assertTrue(update.fresh(info, now))

    def test_old_answer_is_stale(self):
        """An answer older than its lifetime is not reused."""
        now = 1_000_000
        info = {"latest": "0.0.1", "checked_at": now - 10_000_000}

        self.assertFalse(update.fresh(info, now))

    def test_bad_cache_is_not_fresh(self):
        """Missing or malformed cache data is always stale."""
        for value in (None, {}, {"checked_at": "later"}):
            self.assertFalse(update.fresh(value, 1_000_000), value)

    def test_write_then_read_cache(self):
        """A written answer comes back with a checked timestamp."""
        with temp_dir() as folder:
            update._write_cache(folder, {"latest": "2.2.0"})
            data = update.read_cache(folder)

            assert data is not None
            self.assertEqual(data["latest"], "2.2.0")
            self.assertIn("checked_at", data)

    def test_corrupt_cache_reads_as_missing(self):
        """A half-written cache is not used as an answer."""
        with temp_dir() as folder:
            store.write_text(
                update._cache_path(folder),
                "{",
            )

            self.assertIsNone(update.read_cache(folder))

    def test_check_reuses_a_fresh_cache(self):
        """A cached answer avoids a second network lookup."""
        with temp_dir() as folder:
            with patch(
                "lingling.update._lookup",
                return_value={"latest": "2.2.0"},
            ) as lookup:
                update.check(folder, force=True)
                update.check(folder)

            self.assertEqual(lookup.call_count, 1)


class ModeTest(unittest.TestCase):
    """Read the update mode from the environment."""

    def test_off_and_notify_words(self):
        """Every listed spelling selects its mode."""
        cases = [
            ("off", ("off", "0", "no", "false", "none", "disabled")),
            ("notify", ("notify", "check", "notice", "warn", "only")),
        ]

        for expected, words in cases:
            for word in words:
                with patch.dict(os.environ, {"LINGLING_UPDATE": word}):
                    self.assertEqual(update.mode(), expected, word)

    def test_default_and_unknown_are_auto(self):
        """Anything else, including unset, is auto."""
        for value in (None, "whatever"):
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("LINGLING_UPDATE", None)

                if value is not None:
                    os.environ["LINGLING_UPDATE"] = value

                self.assertEqual(update.mode(), "auto")

    def test_manifest_url_override(self):
        """The endpoint override wins over the built-in default."""
        with patch.dict(os.environ, {"LINGLING_UPDATE_URL": "https://x.test"}):
            self.assertEqual(update.manifest_url(), "https://x.test")

    def test_install_command_override(self):
        """A custom install command is split without a shell."""
        with patch.dict(
            os.environ,
            {"LINGLING_UPDATE_CMD": "pip install lingling"},
        ):
            self.assertEqual(
                update.upgrade_command(),
                ["pip", "install", "lingling"],
            )


class FetchTest(unittest.TestCase):
    """Handle a missing update server without hiding it."""

    def test_fetch_failure_returns_none_and_reports(self):
        """An offline fetch is visible on stderr and yields no document."""
        stderr = io.StringIO()

        with (
            patch(
                "lingling.update.net.get",
                side_effect=OSError("offline"),
            ),
            redirect_stderr(stderr),
        ):
            self.assertIsNone(update._get_json("https://x.test", 1))

        self.assertIn("update fetch", stderr.getvalue())

    def test_quiet_fetch_failure_is_silent(self):
        """A launch check does not print network errors."""
        stderr = io.StringIO()

        with (
            patch(
                "lingling.update.net.get",
                side_effect=OSError("offline"),
            ),
            redirect_stderr(stderr),
        ):
            self.assertIsNone(
                update._get_json("https://x.test", 1, quiet=True)
            )

        self.assertEqual(stderr.getvalue(), "")

    def test_manifest_wins_when_it_has_a_version(self):
        """A manifest with a version never needs the registry."""
        manifest = {
            "latest": "2.2.1",
            "min_supported": None,
            "notice": None,
            "url": None,
            "source": "manifest",
        }

        with (
            patch("lingling.update._from_manifest", return_value=manifest),
            patch("lingling.update._from_registry") as registry,
        ):
            info = update._lookup(1)

        self.assertEqual(info["latest"], "2.2.1")
        registry.assert_not_called()

    def test_manifest_notice_survives_a_registry_answer(self):
        """A notice-only manifest still decorates the registry version."""
        manifest = {
            "latest": None,
            "min_supported": None,
            "notice": "changed",
            "url": None,
            "source": "manifest",
        }
        registry = {
            "latest": "2.2.0",
            "min_supported": None,
            "notice": None,
            "url": None,
            "source": "pypi",
        }

        with (
            patch("lingling.update._from_manifest", return_value=manifest),
            patch("lingling.update._from_registry", return_value=registry),
        ):
            info = update._lookup(1)

        self.assertEqual(info["latest"], "2.2.0")
        self.assertEqual(info["notice"], "changed")
        self.assertEqual(info["source"], "pypi")

    def test_no_answer_is_unknown(self):
        """Both sources failing leaves an honest empty answer."""
        with (
            patch("lingling.update._from_manifest", return_value=None),
            patch("lingling.update._from_registry", return_value=None),
        ):
            info = update._lookup(1)

        self.assertIsNone(info["latest"])


class LaunchTest(unittest.TestCase):
    """Offer and install a newer build before the session starts."""

    INFO: ClassVar[dict] = {
        "latest": "2.3.0",
        "min_supported": None,
        "notice": None,
    }

    def offer(self, **options):
        """Run the launch offer with the network and install stubbed."""
        choice = options.get("choice", "auto")
        tty = options.get("tty", True)
        answer = options.get("answer", "")
        after = options.get("after", "2.3.0")
        info = options.get("info", self.INFO)
        output = io.StringIO()

        with (
            patch("lingling.update.mode", return_value=choice),
            patch("lingling.update.check", return_value=info) as check,
            patch(
                "lingling.update.current_version",
                return_value="2.2.0",
            ),
            patch("lingling.update.installed_version", return_value=after),
            patch("lingling.update.run_install") as install,
            patch("lingling.update.restart", return_value=7) as restart,
            patch("sys.stdin.isatty", return_value=tty),
            patch("builtins.input", return_value=answer) as ask,
            redirect_stdout(output),
        ):
            code = update.launch_prompt("/tmp", ["--model", "m"])

        return code, output.getvalue(), check, install, restart, ask

    def test_off_mode_does_not_check(self):
        """Off mode skips the network and prints nothing."""
        code, output, check, _, _, _ = self.offer(choice="off")

        self.assertIsNone(code)
        self.assertEqual(output, "")
        check.assert_not_called()

    def test_notify_mode_prints_the_command(self):
        """Notify mode prints the version and the command, never installs."""
        code, output, _, install, _, ask = self.offer(choice="notify")

        self.assertIsNone(code)
        self.assertIn(
            "Lingling 2.3.0 is available (you have 2.2.0).",
            output,
        )
        self.assertIn("Run: lingling update", output)
        install.assert_not_called()
        ask.assert_not_called()

    def test_non_tty_auto_prints_the_command(self):
        """A scripted launch never blocks on a prompt."""
        code, output, _, install, _, ask = self.offer(tty=False)

        self.assertIsNone(code)
        self.assertIn("Run: lingling update", output)
        install.assert_not_called()
        ask.assert_not_called()

    def test_current_build_is_silent(self):
        """No prompt when the installed build is current."""
        code, output, _, _, _, ask = self.offer(info={"latest": "2.2.0"})

        self.assertIsNone(code)
        self.assertEqual(output, "")
        ask.assert_not_called()

    def test_yes_installs_and_restarts(self):
        """Enter accepts the offer and relaunches the new build."""
        code, output, check, install, restart, _ = self.offer()

        self.assertEqual(code, 7)
        self.assertTrue(check.call_args.kwargs["quiet"])
        install.assert_called_once()
        restart.assert_called_once_with(["--model", "m"])
        self.assertIn("Updated to 2.3.0.", output)

    def test_no_continues_without_installing(self):
        """Declining starts the current build."""
        code, _, _, install, restart, _ = self.offer(answer="n")

        self.assertIsNone(code)
        install.assert_not_called()
        restart.assert_not_called()

    def test_failed_install_continues_current(self):
        """A pip that did not move the version does not restart."""
        code, output, _, install, restart, _ = self.offer(after="2.2.0")

        self.assertIsNone(code)
        install.assert_called_once()
        restart.assert_not_called()
        self.assertIn("Update failed; starting 2.2.0.", output)

    def test_no_check_switch_skips_the_lookup(self):
        """LINGLING_NO_UPDATE_CHECK silences launch even in auto mode."""
        with (
            patch.dict(os.environ, {update.ENV_NO_CHECK: "1"}),
            patch("lingling.update.check") as check,
        ):
            self.assertIsNone(update.launch_prompt("/tmp"))

        check.assert_not_called()


class RestartTest(unittest.TestCase):
    """Start the installed build with the same interpreter and arguments."""

    def test_uses_this_interpreter_and_arguments(self):
        """The child runs this Python and passes the session flags."""
        cmd = [
            sys.executable or settings.PYTHON,
            "-m",
            settings.PACKAGE,
            "--model",
            "m",
        ]

        with patch(
            "lingling.update.subprocess.call",
            return_value=7,
        ) as call:
            self.assertEqual(update.restart(["--model", "m"]), 7)

        call.assert_called_once_with(cmd)

    def test_spawn_failure_is_reported(self):
        """A failed restart says so and returns a failure code."""
        stderr = io.StringIO()

        with (
            patch(
                "lingling.update.subprocess.call",
                side_effect=OSError("boom"),
            ),
            redirect_stderr(stderr),
        ):
            self.assertEqual(update.restart(), 1)

        self.assertIn("restart: boom", stderr.getvalue())
