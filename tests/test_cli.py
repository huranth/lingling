"""Command dispatch and the paths that do not start a session."""

import io
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from lingling import cli, settings
from tests.support import temp_dir


class DispatchTest(unittest.TestCase):
    """Commands that finish without a tunnel or OpenCode."""

    def run_cli(self, argv):
        """Run a command and capture its output."""
        output = io.StringIO()

        with redirect_stdout(output):
            code = cli.main(argv)

        return code, output.getvalue()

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
        self.assertEqual(
            output.strip(), settings.APP + " " + cli.__version__
        )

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
    """Start a session directly; the update runs after it ends."""

    def test_session_goes_straight_to_the_lock(self):
        """No launch prompt stands between the user and OpenCode."""
        with (
            temp_dir() as folder,
            patch("lingling.cli.shutil.which", return_value="opencode"),
            patch("lingling.cli.data_dir", return_value=Path(folder)),
            patch("lingling.cli._locked", return_value=5) as locked,
        ):
            code = cli.main([])

        self.assertEqual(code, 5)
        locked.assert_called_once()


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
