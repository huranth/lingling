"""Per-day lane state and its rollover rules."""

import unittest

from lingling import settings, state, store
from tests.support import temp_dir


class StateTest(unittest.TestCase):
    """Spend, count, remember, and reset lanes."""

    def assert_empty(self, saved):
        """Assert the fields a fresh state leaves empty."""
        self.assertEqual(saved["spent"], [])
        self.assertEqual(saved["served"], {})
        self.assertIsNone(saved["last"])

    def test_blank_starts_today(self):
        """A new day has no spent lanes, counts, or remembered lane."""
        blank = state.blank()

        self.assertEqual(blank["reset"], state.today())
        self.assert_empty(blank)

    def test_spend_count_and_remember(self):
        """Each call persists the field it owns."""
        with temp_dir() as folder:
            state.spend(folder, "a600")
            state.spend(folder, "a600")
            self.assertEqual(state.count(folder, "a600"), 1)
            self.assertEqual(state.count(folder, "a600"), 2)
            state.remember(folder, "a600")
            saved = state.load(folder)

            self.assertEqual(saved["spent"], ["a600"])
            self.assertEqual(saved["served"], {"a600": 2})
            self.assertEqual(saved["last"], "a600")

    def test_clear_forgets_everything(self):
        """Clearing returns the same shape as a new day."""
        with temp_dir() as folder:
            state.spend(folder, "a600")
            state.remember(folder, "a600")
            state.clear(folder)
            saved = state.load(folder)

            self.assert_empty(saved)

    def test_old_day_rolls_over(self):
        """State written on another day is discarded, not merged."""
        with temp_dir() as folder:
            store.write_json(
                state.path(folder),
                {
                    "reset": "2000-01-01",
                    "spent": ["old"],
                    "served": {"old": 9},
                    "last": "old",
                },
            )
            saved = state.load(folder)

            self.assertEqual(saved["reset"], state.today())
            self.assert_empty(saved)

    def test_corrupt_state_starts_fresh(self):
        """Half-written state is not treated as valid state."""
        with temp_dir() as folder:
            store.write_text(state.path(folder), "{")

            self.assertEqual(state.load(folder)["spent"], [])

    def test_wrong_field_types_are_normalized(self):
        """A list where a dict belongs does not break the next session."""
        with temp_dir() as folder:
            store.write_json(
                state.path(folder),
                {
                    "reset": state.today(),
                    "spent": "a600",
                    "served": [],
                    "last": None,
                },
            )
            saved = state.load(folder)

            self.assertEqual(saved["spent"], [])
            self.assertEqual(saved["served"], {})

    def test_state_file_uses_the_configured_name(self):
        """The path helper and the loader agree on one file name."""
        with temp_dir() as folder:
            state.save(folder, state.blank())

            self.assertEqual(
                state.path(folder).name,
                settings.STATE_NAME,
            )
            self.assertTrue(state.path(folder).is_file())
