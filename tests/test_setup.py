"""Setup flow, validation, and failure cleanup."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from lingling import profile, settings, setup, state
from tests.support import PREFIX, SAMPLE


class SetupTest(unittest.TestCase):
    """Drive setup without a terminal or a real tunnel."""

    def setUp(self):
        """Create a data folder and a valid entry config."""
        self.temp = tempfile.TemporaryDirectory(prefix="lingling-setup-")
        self.folder = Path(self.temp.name)
        self.entry = self.folder / "entry.conf"
        self.entry.write_text(SAMPLE, encoding="utf-8")
        self.args = [
            "--config",
            str(self.entry),
            "--prefix",
            PREFIX,
            "--yes",
        ]

    def tearDown(self):
        """Remove the temporary folder."""
        self.temp.cleanup()

    def test_missing_flag_value_fails_loudly(self):
        """A flag with no value names the flag instead of crashing."""
        with self.assertRaises(ValueError) as caught:
            setup._flag(["--config"], "--config")

        self.assertIn("--config", str(caught.exception))

    def test_scripted_setup_needs_every_flag(self):
        """Without a terminal, a partial command changes nothing."""
        with patch("sys.stdin.isatty", return_value=False):
            ok = setup.run(self.folder, ["--config", str(self.entry)])

        self.assertFalse(ok)
        self.assertFalse(profile.complete(self.folder))

    def test_setup_saves_a_profile(self):
        """A complete scripted command installs the profile."""
        with (
            patch("sys.stdin.isatty", return_value=False),
            patch.object(setup.tunnel, "install", return_value="svc"),
        ):
            ok = setup.run(self.folder, self.args)

        self.assertTrue(ok)
        self.assertTrue(profile.complete(self.folder))
        self.assertTrue(state.path(self.folder).is_file())

    def test_install_failure_keeps_no_profile(self):
        """A failed tunnel install removes the config it just wrote."""
        with (
            patch("sys.stdin.isatty", return_value=False),
            patch.object(
                setup.tunnel,
                "install",
                side_effect=RuntimeError("boom"),
            ),
        ):
            ok = setup.run(self.folder, self.args)

        self.assertFalse(ok)
        self.assertFalse(profile.complete(self.folder))
        self.assertFalse(profile.config_path(self.folder).exists())

    def test_declined_confirm_changes_nothing(self):
        """Answering no leaves no profile behind."""
        with (
            patch("sys.stdin.isatty", return_value=True),
            patch("builtins.input", return_value="n"),
        ):
            ok = setup.run(
                self.folder,
                ["--config", str(self.entry), "--prefix", PREFIX],
            )

        self.assertFalse(ok)
        self.assertFalse(profile.complete(self.folder))

    def test_already_set_up_returns_true(self):
        """A complete profile is reported without asking again."""
        profile.save(self.folder, SAMPLE, PREFIX)

        with patch("sys.stdin.isatty", return_value=True):
            ok = setup.run(self.folder, [])

        self.assertTrue(ok)

    def test_bad_config_is_refused(self):
        """A file without WireGuard keys never reaches the tunnel."""
        self.entry.write_text("not a config\n", encoding="utf-8")

        with patch("sys.stdin.isatty", return_value=False):
            ok = setup.run(self.folder, self.args)

        self.assertFalse(ok)
        self.assertFalse(profile.complete(self.folder))

    def test_oversized_config_is_refused(self):
        """A config larger than the cap is rejected before reading it."""
        self.entry.write_text(
            "x" * (settings.SETUP_MAX_CONFIG + 1),
            encoding="utf-8",
        )

        with self.assertRaises(ValueError):
            setup._read_file(str(self.entry))

    def test_reset_keeps_state_and_lock(self):
        """Reset clears files but keeps today's counters and the lock."""
        state.spend(self.folder, "a600")
        lock_file = self.folder / settings.SESSION_LOCK
        lock_file.write_text("1", encoding="ascii")
        junk = self.folder / "junk.txt"
        junk.write_text("x", encoding="utf-8")

        setup._reset(self.folder)

        self.assertTrue(state.path(self.folder).is_file())
        self.assertTrue(lock_file.is_file())
        self.assertFalse(junk.exists())
