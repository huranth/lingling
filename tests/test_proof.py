"""Route log decoding and rendering."""

import io
import os
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from lingling import proof
from tests.support import temp_dir


class EventTest(unittest.TestCase):
    """Decode one log line into an event."""

    def test_reads_a_json_object(self):
        """A normal line becomes a dict."""
        self.assertEqual(
            proof._event(b'{"kind":"start"}\n'),
            {"kind": "start"},
        )

    def test_rejects_invalid_json(self):
        """A torn or corrupt line is skipped."""
        self.assertIsNone(proof._event(b"{not json\n"))
        self.assertIsNone(proof._event(b"\xff\n"))

    def test_rejects_a_non_object(self):
        """A JSON array is not an event."""
        self.assertIsNone(proof._event(b"[1,2]\n"))


class ShowTest(unittest.TestCase):
    """Render known events and ignore unknown ones."""

    def render(self, event):
        """Capture the console output for one event."""
        output = io.StringIO()

        with (
            patch.dict(os.environ, {"NO_COLOR": "1"}),
            redirect_stdout(output),
        ):
            proof._show(event)

        return output.getvalue()

    def test_unknown_event_is_ignored(self):
        """A kind this build does not know prints nothing."""
        self.assertEqual(self.render({"kind": "other"}), "")

    def test_start_event_names_the_lane(self):
        """A start line has the time, label, and lane."""
        text = self.render(
            {"kind": "start", "clock": "12:00:00", "lane": "a600"}
        )

        self.assertIn("12:00:00", text)
        self.assertIn("session", text)
        self.assertIn("lane a600", text)

    def test_failed_connection_names_the_reason(self):
        """A failed connection shows its error instead of a duration."""
        text = self.render(
            {
                "kind": "fail",
                "clock": "12:00:01",
                "lane": "a600",
                "note": "no IPv6 address",
            }
        )

        self.assertIn("tcp fail", text)
        self.assertIn("no IPv6 address", text)


class DrainTest(unittest.TestCase):
    """Print complete lines and stop at a partial one."""

    def drain(self, content, offset=0):
        """Write a route log, drain it, and return the position and output."""
        output = io.StringIO()

        with (
            temp_dir() as folder,
            patch.dict(os.environ, {"NO_COLOR": "1"}),
            redirect_stdout(output),
        ):
            path = Path(folder) / "route.log"
            path.write_bytes(content)
            position = proof._drain(path, offset)

        return position, output.getvalue()

    def test_reads_only_complete_lines(self):
        """A partial trailing line is left for the next poll."""
        complete = (
            b'{"kind":"start","clock":"12:00:00","lane":"a"}\n'
            b'{"kind":"done","clock":"12:00:01","lane":"a","model":"m",'
            b'"ms":5}\n'
        )

        position, text = self.drain(complete + b'{"kind":"start"')

        self.assertEqual(position, len(complete))
        self.assertEqual(text.count("lane a"), 2)
        self.assertIn("done", text)

    def test_reads_from_the_given_offset(self):
        """An offset skips events that were already shown."""
        first = b'{"kind":"start","clock":"1","lane":"a"}\n'
        second = b'{"kind":"done","clock":"2","lane":"a","ms":1}\n'

        position, text = self.drain(first + second, len(first))

        self.assertEqual(position, len(first) + len(second))
        self.assertNotIn("session", text)


class ArgumentTest(unittest.TestCase):
    """Read optional integer arguments."""

    def test_missing_argument_uses_the_default(self):
        """An absent slot falls back without touching it."""
        with patch.object(sys, "argv", ["proof", "log"]):
            self.assertEqual(proof._argument(3, 0), 0)

    def test_bad_argument_fails_loudly(self):
        """A non-numeric slot does not become zero silently."""
        with (
            patch.object(sys, "argv", ["proof", "log", "soon"]),
            self.assertRaises(SystemExit),
        ):
            proof._argument(2, 0)
