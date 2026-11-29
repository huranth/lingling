"""Lane splitting and prefix validation."""

import ipaddress
import unittest

from lingling import settings
from lingling.pool import Pool, lane_count
from tests.support import FIRST_LANE, LANES, LAST_LANE, PREFIX


class PoolTest(unittest.TestCase):
    """Turn a routed prefix into lane addresses."""

    def test_lanes_cover_the_prefix(self):
        """A /56 yields 256 lanes from the first to the last subnet."""
        pool = Pool(PREFIX)

        self.assertEqual(len(pool.lanes), LANES)
        self.assertEqual(pool.lanes[0], FIRST_LANE)
        self.assertEqual(pool.lanes[-1], LAST_LANE)

    def test_slash_64_is_one_lane(self):
        """A /64 has exactly one lane, the host offset inside it."""
        pool = Pool("2001:db8:1:300::/64")

        self.assertEqual(pool.lanes, ["2001:db8:1:300::2"])

    def test_lane_count_matches_prefix(self):
        """The count comes from routed bits, not address math."""
        net = ipaddress.ip_network(PREFIX)

        self.assertEqual(lane_count(net), LANES)

    def test_rejects_ipv4(self):
        """Only IPv6 prefixes can carry lanes."""
        with self.assertRaises(ValueError):
            Pool("192.0.2.0/24")

    def test_rejects_prefix_below_one_lane(self):
        """A prefix longer than the lane itself has no usable lane."""
        with self.assertRaises(ValueError):
            Pool("2001:db8:1:300::/65")

    def test_rejects_oversized_prefix(self):
        """A huge prefix is refused before any subnet enumeration."""
        self.assertGreater(1 << (settings.LANE_BITS - 32), settings.MAX_LANES)

        with self.assertRaises(ValueError):
            Pool("2001:db8::/32")

    def test_rejects_empty_prefix(self):
        """An empty value fails loudly instead of becoming a default."""
        with self.assertRaises(ValueError):
            Pool("")
