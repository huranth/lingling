"""Manifest release selection for the deploy route."""

import importlib.util
import io
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
API_FILE = ROOT / "tools" / "update-api" / "api" / "latest.py"


def load_api():
    """Load the deploy module without importing its folder."""
    spec = importlib.util.spec_from_file_location("lingling_api", API_FILE)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


API = load_api()


class ReleaseTest(unittest.TestCase):
    """Choose the newest release that pip can still install."""

    def test_key_orders_numeric_parts(self):
        """Version text order is wrong; numeric order is right."""
        self.assertGreater(API._key("2.10.0"), API._key("2.9.9"))
        self.assertGreater(API._key("2.2.0.post1"), API._key("2.2.0"))

    def test_empty_and_retired_releases_are_not_installable(self):
        """A release needs a file and must not be retired."""
        self.assertFalse(API._installable("1.0.0", [], set()))
        self.assertFalse(
            API._installable("1.0.0", [{"yanked": False}], {"1.0.0"})
        )

    def test_all_yanked_releases_are_not_installable(self):
        """A release whose every file is yanked cannot be installed."""
        files = [{"yanked": True}, {"yanked": True}]

        self.assertFalse(API._installable("1.0.0", files, set()))

    def test_one_live_file_is_enough(self):
        """A release with any non-yanked file is usable."""
        files = [{"yanked": True}, {"yanked": False}]

        self.assertTrue(API._installable("1.0.0", files, set()))

    def test_best_release_skips_yanked_and_empty(self):
        """The best release is the newest usable one."""
        releases = {
            "1.0.0": [{"yanked": False}],
            "2.0.0": [{"yanked": True}],
            "3.0.0": [],
        }

        self.assertEqual(API._best_release(releases, set()), "1.0.0")
        self.assertIsNone(API._best_release({}, set()))

    def test_registry_fallback_uses_info_version(self):
        """When every release is unusable, info.version is the fallback."""
        document = {
            "releases": {"1.0.0": [{"yanked": True}]},
            "info": {"version": "0.9.0"},
        }

        with patch.object(API, "_registry", return_value=document):
            self.assertEqual(API.newest_installable(), "0.9.0")

        with (
            patch.object(API, "_registry", return_value=document),
            patch.object(API, "RETIRED", {"0.9.0"}),
        ):
            self.assertIsNone(API.newest_installable())

    def test_manifest_has_the_expected_shape(self):
        """The route returns the schema, package, and newest version."""
        document = {
            "releases": {
                "1.0.0": [{"yanked": False}],
                "2.0.0": [{"yanked": False}],
            },
            "info": {"version": "2.0.0"},
        }

        with patch.object(API, "_registry", return_value=document):
            body = API.manifest()

        self.assertEqual(body["schema"], API.SCHEMA)
        self.assertEqual(body["package"], API.PACKAGE)
        self.assertEqual(body["latest"], "2.0.0")
        self.assertIn("checked_at", body)

    def test_registry_failure_is_reported(self):
        """A registry outage is visible and produces no document."""
        stderr = io.StringIO()

        with (
            patch.object(API, "_fetch", side_effect=OSError("offline")),
            redirect_stderr(stderr),
        ):
            self.assertIsNone(API._registry())

        self.assertIn("latest:", stderr.getvalue())

    def test_fetch_rejects_other_schemes(self):
        """The registry fetch cannot read a local file."""
        with self.assertRaises(ValueError):
            API._fetch("file:///etc/passwd")
