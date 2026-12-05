"""Limit parsing and timing helpers used by the watcher."""

import unittest

from lingling import settings, watch


class LimitTest(unittest.TestCase):
    """Recognize the many ways a free-limit wall arrives."""

    def test_marker_strings(self):
        """A known marker is enough on its own."""
        self.assertTrue(watch.is_limit_error("Free usage limit reached."))
        self.assertTrue(watch.is_limit_error("freeusagelimiterror"))

    def test_typed_error(self):
        """The typed error is accepted even without matching text."""
        self.assertTrue(watch.is_limit_error({"type": settings.FREE_LIMIT}))

    def test_nested_message(self):
        """Text under data.message is read too."""
        error = {"data": {"message": "free usage limit reached"}}

        self.assertTrue(watch.is_limit_error(error))

    def test_unrelated_values(self):
        """Normal errors and empty values are not walls."""
        values: tuple = (
            None,
            "",
            "rate limited by the network",
            {},
            {"type": "other"},
        )

        for value in values:
            self.assertFalse(watch.is_limit_error(value), value)

    def test_free_without_limit_word_is_not_a_wall(self):
        """The word free alone is not enough."""
        self.assertFalse(watch.is_limit_error("free trial started"))


class FindLimitTest(unittest.TestCase):
    """Find the wall inside a stored assistant message."""

    def test_reads_the_error_slot(self):
        """A typed error in the error field is returned with its message."""
        data = {
            "error": {
                "type": settings.FREE_LIMIT,
                "message": "Free usage limit reached.",
            }
        }

        found, message = watch.find_limit(data)

        self.assertIsNotNone(found)
        self.assertEqual(message, "Free usage limit reached.")

    def test_reads_the_retry_slot(self):
        """A retry error is checked when the top-level error is empty."""
        data = {
            "retry": {
                "error": {
                    "type": settings.FREE_LIMIT,
                    "message": "Free usage limit reached.",
                }
            }
        }

        found, message = watch.find_limit(data)

        self.assertIsNotNone(found)
        self.assertEqual(message, "Free usage limit reached.")

    def test_ignores_text_outside_the_error_fields(self):
        """A message that merely mentions the wall is not the wall."""
        data = {"finish": "error", "note": "Free usage limit reached."}

        self.assertEqual(watch.find_limit(data), (None, ""))

    def test_rate_limit_on_a_free_model_is_not_a_wall(self):
        """A 429 carries neither the type nor the wording of the free wall."""
        data = {
            "finish": "error",
            "model": {"id": "deepseek-v4.1-flash-free"},
            "error": {
                "type": "provider.rate-limit",
                "message": "Rate limit exceeded.",
            },
        }

        self.assertEqual(watch.find_limit(data), (None, ""))

    def test_ignores_a_normal_message(self):
        """A completed message with no error is not a wall."""
        self.assertEqual(watch.find_limit({"finish": "stop"}), (None, ""))
        self.assertEqual(watch.find_limit({}), (None, ""))
        self.assertEqual(watch.find_limit(None), (None, ""))


class WaitTest(unittest.TestCase):
    """Convert provider wait hints to seconds."""

    def test_reads_error_wait(self):
        """A retry hint in the error field becomes seconds."""
        self.assertEqual(
            watch.wait_of({"error": {"retryAfterMs": 2000}}),
            2.0,
        )

    def test_reads_retry_wait(self):
        """A retry hint in the retry error is used when the first is empty."""
        data = {"retry": {"error": {"retryAfterMs": 5000}}}

        self.assertEqual(watch.wait_of(data), 5.0)

    def test_bad_values_become_zero(self):
        """Missing, negative, and non-numeric hints all mean no wait."""
        values: tuple = (
            {},
            {"error": {"retryAfterMs": "soon"}},
            {"error": {"retryAfterMs": -5}},
        )

        for value in values:
            self.assertEqual(watch.wait_of(value), 0.0, value)


class SizeTest(unittest.TestCase):
    """Sum prompt tokens from the two fields that carry them."""

    def test_sums_input_and_cache(self):
        """Cache reads count as prompt size."""
        data = {"tokens": {"input": 50000, "cache": {"read": 100000}}}

        self.assertEqual(watch.size_of(data), 150000)

    def test_bad_shapes_are_zero(self):
        """Missing or malformed token data never raises."""
        values: tuple = (
            {},
            {"tokens": []},
            {"tokens": {"cache": []}},
            {"tokens": {"input": "many"}},
        )

        for value in values:
            self.assertEqual(watch.size_of(value), 0, value)


class TimingTest(unittest.TestCase):
    """Format durations and choose a cooldown."""

    def test_span_uses_the_largest_unit(self):
        """Seconds, minutes, and hours are rendered without fractions."""
        self.assertEqual(watch.span(0), "0s")
        self.assertEqual(watch.span(59), "59s")
        self.assertEqual(watch.span(60), "1m 0s")
        self.assertEqual(watch.span(3661), "1h 1m")

    def test_long_wait_is_kept(self):
        """A provider's long wait wins over the short gate."""
        self.assertEqual(
            watch._cooldown(settings.WATCH_LONG + 10, 0),
            settings.WATCH_LONG + 10,
        )

    def test_short_wait_uses_the_gate(self):
        """A short hint is raised to the minimum gate."""
        self.assertEqual(watch._cooldown(1.0, 0), settings.WATCH_GATE)

    def test_repeated_holds_use_the_reset_window(self):
        """After the configured number of holds, wait for the day reset."""
        seconds = watch._cooldown(0.0, settings.WATCH_GATES)

        self.assertGreater(seconds, 0)
        self.assertLessEqual(
            seconds,
            settings.SECONDS_DAY + settings.RESET_SLACK,
        )
