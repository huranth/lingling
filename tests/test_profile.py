"""WireGuard profile parsing, validation, and storage."""

import json
import unittest

from lingling import profile, store
from tests.support import BAD, PREFIX, SAMPLE, temp_dir


class ParseTest(unittest.TestCase):
    """Read the two values setup needs and reject bad configs."""

    def test_parse_keeps_address_and_endpoint(self):
        """The tunnel address and endpoint come back unchanged."""
        parsed = profile.parse(SAMPLE)

        self.assertEqual(parsed["address"], "2001:db8:1:2::2/64")
        self.assertEqual(parsed["endpoint"], "192.0.2.1:51820")

    def test_parse_reports_every_missing_key(self):
        """Missing fields are named together in one error."""
        with self.assertRaises(ValueError) as caught:
            profile.parse("[Interface]\nPrivateKey = x\n")

        message = str(caught.exception)

        for name in ("Address", "PublicKey", "Endpoint", "AllowedIPs"):
            self.assertIn(name, message)

    def reject(self, old, new):
        """Parse the sample with one value replaced and expect a refusal."""
        with self.assertRaises(ValueError):
            profile.parse(SAMPLE.replace(old, new))

    def test_parse_rejects_ipv4_address(self):
        """The tunnel address must be IPv6."""
        self.reject("2001:db8:1:2::2/64", "192.0.2.2/24")

    def test_parse_rejects_endpoint_without_port(self):
        """An endpoint needs both host and port."""
        self.reject("192.0.2.1:51820", "192.0.2.1")

    def test_parse_rejects_port_zero(self):
        """Port zero is not a usable remote port."""
        self.reject("192.0.2.1:51820", "192.0.2.1:0")

    def test_parse_rejects_port_above_range(self):
        """A port above 65535 is refused at the edge."""
        self.reject("192.0.2.1:51820", "192.0.2.1:70000")


class PrefixTest(unittest.TestCase):
    """Normalize routed prefixes and enforce lane limits."""

    def reject(self, prefix):
        """Expect one prefix to be refused."""
        with self.assertRaises(ValueError):
            profile.prefix_network(prefix)

    def test_prefix_is_normalized(self):
        """A non-canonical prefix comes back canonical."""
        self.assertEqual(
            profile.prefix_network("2001:db8:0001:0300::/56"),
            "2001:db8:1:300::/56",
        )

    def test_rejects_ipv4_prefix(self):
        """Only IPv6 can carry lanes."""
        self.reject("192.0.2.0/24")

    def test_rejects_prefix_below_one_lane(self):
        """A /65 is smaller than the lane and cannot work."""
        self.reject("2001:db8:1:300::/65")

    def test_rejects_oversized_prefix(self):
        """A /32 would enumerate billions of lanes and is refused."""
        self.reject("2001:db8::/32")

    def test_rejects_wrong_type(self):
        """None is not a prefix, even though it is not a string."""
        self.reject(None)


class SaveTest(unittest.TestCase):
    """Store a profile and its config as one unit."""

    def test_save_drops_unknown_lines(self):
        """Only known WireGuard keys survive, with the profile beside them."""
        with temp_dir() as folder:
            profile.save(folder, BAD, PREFIX)
            text = profile.config_path(folder).read_text(encoding="utf-8")
            data = profile.load(folder)

            self.assertIn("Address = 2001:db8:1:2::2/64", text)
            self.assertNotIn("ping", text)
            assert data is not None
            self.assertEqual(data["prefix"], PREFIX)
            self.assertEqual(data["address"], "2001:db8:1:2::2/64")
            self.assertEqual(data["endpoint"], "192.0.2.1:51820")

    def test_save_rejects_bad_prefix_before_writing(self):
        """A bad prefix leaves neither file behind."""
        with temp_dir() as folder:
            with self.assertRaises(ValueError):
                profile.save(folder, SAMPLE, "192.0.2.0/24")

            self.assertFalse(profile.config_path(folder).exists())
            self.assertFalse(profile.profile_path(folder).exists())

    def test_save_rejects_missing_address_before_writing(self):
        """A config with no Address does not create a half profile."""
        text = SAMPLE.replace("Address = 2001:db8:1:2::2/64\n", "")

        with temp_dir() as folder:
            with self.assertRaises(ValueError):
                profile.save(folder, text, PREFIX)

            self.assertFalse(profile.config_path(folder).exists())

    def test_clean_rejects_a_config_with_no_known_keys(self):
        """Nothing WireGuard understands means nothing to store."""
        with self.assertRaises(ValueError):
            profile.clean("[Interface]\nUnknown = value\n")

    def test_load_rejects_corrupt_profile(self):
        """A corrupt profile reads as missing, not as a default profile."""
        with temp_dir() as folder:
            profile.save(folder, SAMPLE, PREFIX)
            store.write_text(profile.profile_path(folder), "{")

            self.assertIsNone(profile.load(folder))
            self.assertFalse(profile.complete(folder))

    def test_load_rejects_profile_without_config(self):
        """A profile alone is not enough to run."""
        with temp_dir() as folder:
            profile.save(folder, SAMPLE, PREFIX)
            profile.config_path(folder).unlink()

            self.assertIsNone(profile.load(folder))

    def test_profile_is_readable_json(self):
        """The profile is plain JSON with the expected service name."""
        with temp_dir() as folder:
            profile.save(folder, SAMPLE, PREFIX)
            data = json.loads(
                profile.profile_path(folder).read_text(encoding="utf-8")
            )

            self.assertEqual(data["service"], profile.SERVICE)
            self.assertIn("created", data)

    def test_remove_keeps_config_when_asked(self):
        """Removal can drop only the profile."""
        with temp_dir() as folder:
            profile.save(folder, SAMPLE, PREFIX)
            profile.remove(folder, config=False)

            self.assertFalse(profile.profile_path(folder).exists())
            self.assertTrue(profile.config_path(folder).exists())

    def test_remove_deletes_both_files(self):
        """The default removal deletes the profile and config."""
        with temp_dir() as folder:
            profile.save(folder, SAMPLE, PREFIX)
            profile.remove(folder)

            self.assertFalse(profile.profile_path(folder).exists())
            self.assertFalse(profile.config_path(folder).exists())
