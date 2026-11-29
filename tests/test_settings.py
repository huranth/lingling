"""Defaults file parsing and environment overrides."""

import importlib
import os
import unittest
from pathlib import Path
from unittest.mock import patch

from lingling import settings
from tests.support import temp_dir


def reload_with(**values):
    """Reload settings with temporary environment values."""
    with patch.dict(os.environ, values):
        return importlib.reload(settings)


class DefaultTest(unittest.TestCase):
    """Read typed defaults from the packaged file."""

    def test_values_keep_their_types(self):
        """Text, numbers, tuples, and modes keep their shapes."""
        self.assertEqual(settings.NETWORK, "Route64")
        self.assertEqual(settings.MAX_LANES, 65536)
        self.assertEqual(settings.WATCH_GATE, 300.0)
        self.assertEqual(settings.PRIVATE_MODE, 0o600)
        self.assertEqual(
            settings.OPENCODE_DB, ("data", "opencode", "opencode.db")
        )
        self.assertEqual(settings.FAIL_EVENTS[0], "session.step.failed")

    def test_tools_resolve_to_a_command(self):
        """A tool setting is a usable command, not an empty string."""
        self.assertTrue(settings.POWERSHELL)
        self.assertTrue(settings.SC)


class LoaderTest(unittest.TestCase):
    """Reject a defaults file that cannot be read correctly."""

    def test_malformed_defaults_are_rejected(self):
        """A bad line or unknown type stops the loader."""
        cases = ("LINGLING_X text\n", "LINGLING_X=nope:1\n")

        for text in cases:
            with temp_dir() as folder:
                path = Path(folder) / "defaults.env"
                path.write_text(text, encoding="utf-8")

                with self.assertRaises(ValueError):
                    settings._load(path)


class OverrideTest(unittest.TestCase):
    """Reload the module under controlled environment values."""

    def setUp(self):
        """Reload once more after the test to drop its overrides."""
        self.addCleanup(importlib.reload, settings)

    def test_environment_wins(self):
        """A set variable replaces the packaged default."""
        module = reload_with(LINGLING_MAX_LANES="12")

        self.assertEqual(module.MAX_LANES, 12)

    def test_empty_text_falls_back(self):
        """An empty string does not blank out a name."""
        module = reload_with(LINGLING_NETWORK="")

        self.assertEqual(module.NETWORK, "Route64")

    def test_bad_number_warns_and_keeps_the_default(self):
        """A non-numeric override is reported, not used."""
        with patch("lingling.settings.term.warn") as warn:
            module = reload_with(LINGLING_MAX_LANES="many")

        self.assertEqual(module.MAX_LANES, 65536)
        warn.assert_called_once()

    def test_csv_override_is_split(self):
        """A comma-separated override becomes a clean tuple."""
        module = reload_with(LINGLING_HOME_DIRS="one, two")

        self.assertEqual(module.HOME_DIRS, ("one", "two"))
