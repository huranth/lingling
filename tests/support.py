"""Shared fixtures for the test suite."""

import tempfile
import unittest
from collections.abc import Callable

SAMPLE = """[Interface]
PrivateKey = private
Address = 2001:db8:1:2::2/64

[Peer]
PublicKey = public
AllowedIPs = ::/1, 8000::/1
Endpoint = 192.0.2.1:51820
"""

BAD = SAMPLE + "\nping 2001:db8:1:2::1\n"

PREFIX = "2001:db8:1:300::/56"
FIRST_LANE = "2001:db8:1:300::2"
LAST_LANE = "2001:db8:1:3ff::2"
LANES = 256


VERSION_PAIRS = (
    ("2.9.9", "2.10.0"),
    ("2.2.0", "2.2.0.post1"),
)


def check_order(case: unittest.TestCase, key: Callable[[str], tuple]) -> None:
    """Check that versions order by number, not by text."""
    for older, newer in VERSION_PAIRS:
        case.assertGreater(key(newer), key(older))


def temp_dir() -> tempfile.TemporaryDirectory:
    """Return a temporary folder that removes itself."""
    return tempfile.TemporaryDirectory(prefix="lingling-test-")
