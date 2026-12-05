"""Command dispatch and the paths that do not start a session."""

import io
import unittest
from contextlib import contextmanager, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from lingling import cli, settings
from tests.support import temp_dir


def run_cli(argv):
    """Run one command line and capture its output."""
    output = io.StringIO()

    with redirect_stdout(output):
        code = cli.main(argv)

    return code, output.getvalue()


@contextmanager
def session_environment(claim, complete=True):
    """Patch a session command around a temporary data folder."""
    with temp_dir() as folder:
        path = Path(folder)

        with (
            patch("lingling.cli.shutil.which", return_value="opencode"),
            patch("lingling.cli.data_dir", return_value=path),
            patch("lingling.cli.lock.claim", return_value=claim),
            patch("lingling.cli.profile.complete", return_value=complete),
            patch("lingling.cli.lock.release") as release,
            patch("lingling.cli.setup.run") as setup,
        ):
            yield path, release, setup


class DispatchTest(unittest.TestCase):
    """Commands that finish without a tunnel or OpenCode."""

    def run_cli(self, argv):
        """Run a command and capture its output."""
        return run_cli(argv)

    def test_help_lists_the_commands(self):
        """Help names the session command and setup."""
        code, output = self.run_cli(["--help"])

        self.assertEqual(code, 0)
        self.assertIn("start a session", output)
        self.assertIn("setup --reset", output)
        self.assertNotIn(settings.APP + " update", output)

    def test_version_prints_only_the_version(self):
        """Version reads the package version and nothing else."""
        code, output = self.run_cli(["--version"])

        self.assertEqual(code, 0)
        self.assertEqual(output.strip(), settings.APP + " " + cli.__version__)

    def test_update_command_points_at_the_session(self):
        """The old update command explains where updates happen now."""
        code, output = self.run_cli(["update"])

        self.assertEqual(code, 0)
        self.assertIn("updates itself", output)
        self.assertIn("start a session", output)

    def test_missing_opencode_stops_before_setup(self):
        """A missing OpenCode is named before any profile work."""
        with patch("lingling.cli.shutil.which", return_value=None):
            code, output = self.run_cli([])

        self.assertEqual(code, 1)
        self.assertIn("couldn't find", output)
        self.assertIn(settings.OPENCODE, output)

    def test_busy_lock_names_the_owner(self):
        """A held lock stops setup and reports the pid."""
        with (
            patch("lingling.cli.data_dir", return_value=Path(".")),
            patch("lingling.cli.lock.claim", return_value=42),
        ):
            code, output = self.run_cli(["setup"])

        self.assertEqual(code, 1)
        self.assertIn("pid 42", output)


class SessionTest(unittest.TestCase):
    """Start a session directly; a second launch attaches."""

    def start_session(self, claim, result):
        """Run the command with a chosen lock owner and start result."""
        with (
            session_environment(claim) as (folder, release, _),
            patch("lingling.cli._start", return_value=result) as start,
        ):
            code, _ = run_cli([])

        return folder, release, start, code

    def test_free_session_claims_and_releases_the_lock(self):
        """The first launch owns the data folder and releases it on exit."""
        folder, release, start, code = self.start_session(0, 4)

        self.assertEqual(code, 4)
        start.assert_called_once_with(folder, [], "opencode")
        release.assert_called_once_with(folder)

    def test_second_session_attaches_to_the_owner(self):
        """A live lock means attach, not refuse."""
        folder, release, start, code = self.start_session(42, 3)

        self.assertEqual(code, 3)
        start.assert_called_once_with(folder, [], "opencode", attached=True)
        release.assert_not_called()

    def test_attached_session_does_not_run_setup_without_a_profile(self):
        """The second launch waits for the owner instead of racing setup."""
        with session_environment(42, complete=False) as (_, _, setup):
            code, output = run_cli([])

        self.assertEqual(code, 1)
        setup.assert_not_called()
        self.assertIn("still setting up", output)


class UninstallTest(unittest.TestCase):
    """Remove the data folder only after the checks pass."""

    def test_yes_removes_the_folder(self):
        """With --yes the folder is removed without a prompt."""
        with temp_dir() as folder:
            Path(folder, "junk.txt").write_text("x", encoding="utf-8")
            output = io.StringIO()

            with (
                patch("lingling.cli.data_dir", return_value=Path(folder)),
                redirect_stdout(output),
            ):
                code = cli.main(["uninstall", "--yes"])

            self.assertEqual(code, 0)
            self.assertFalse(Path(folder).exists())
            self.assertIn("profile removed", output.getvalue())

    def test_without_a_terminal_it_refuses(self):
        """No terminal and no --yes leaves the folder alone."""
        with temp_dir() as folder:
            output = io.StringIO()

            with (
                patch("lingling.cli.data_dir", return_value=Path(folder)),
                patch("sys.stdin.isatty", return_value=False),
                redirect_stdout(output),
            ):
                code = cli.main(["uninstall"])

            self.assertEqual(code, 1)
            self.assertTrue(Path(folder).exists())
            self.assertIn("--yes", output.getvalue())
