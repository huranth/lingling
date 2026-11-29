"""One running session per data folder."""

import os
import unittest
from pathlib import Path

from lingling import lock, settings
from tests.support import temp_dir


class LockTest(unittest.TestCase):
    """Claim and release the session lock."""

    def lock_path(self, folder) -> Path:
        """Return the lock file inside a data folder."""
        return Path(folder) / settings.SESSION_LOCK

    def test_claim_then_release(self):
        """A free folder is claimed and released cleanly."""
        with temp_dir() as folder:
            self.assertEqual(lock.claim(folder), 0)
            self.assertTrue(self.lock_path(folder).is_file())

            lock.release(folder)

            self.assertFalse(self.lock_path(folder).exists())

    def test_second_claim_reports_the_owner(self):
        """A live owner makes the second claim report its pid."""
        with temp_dir() as folder:
            self.assertEqual(lock.claim(folder), 0)
            self.assertEqual(lock.claim(folder), os.getpid())

            lock.release(folder)

    def test_stale_owner_is_replaced(self):
        """A dead pid does not keep the folder locked forever."""
        with temp_dir() as folder:
            self.lock_path(folder).write_text("99999999", encoding="ascii")

            self.assertEqual(lock.claim(folder), 0)
            self.assertEqual(
                self.lock_path(folder).read_text(encoding="utf-8"),
                str(os.getpid()),
            )

            lock.release(folder)

    def test_owner_reports_a_live_claim(self):
        """A live claim names its process."""
        with temp_dir() as folder:
            self.assertEqual(lock.claim(folder), 0)
            self.assertEqual(lock.owner(folder), os.getpid())

            lock.release(folder)

            self.assertEqual(lock.owner(folder), 0)

    def test_owner_ignores_a_stale_claim(self):
        """A dead pid is not a live owner."""
        with temp_dir() as folder:
            self.lock_path(folder).write_text(
                "99999999",
                encoding="ascii",
            )

            self.assertEqual(lock.owner(folder), 0)

    def test_release_keeps_another_owners_lock(self):
        """Only the owning process may remove the lock."""
        with temp_dir() as folder:
            self.lock_path(folder).write_text("1", encoding="ascii")

            lock.release(folder)

            self.assertTrue(self.lock_path(folder).is_file())

    def test_claim_creates_the_data_folder(self):
        """A missing data folder is created before the lock."""
        with temp_dir() as parent:
            folder = Path(parent) / "nested"

            self.assertEqual(lock.claim(folder), 0)
            self.assertTrue(self.lock_path(folder).is_file())

            lock.release(folder)
