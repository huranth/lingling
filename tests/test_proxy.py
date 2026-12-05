"""CONNECT parsing, proxy URLs, and connection tracking."""

import io
import socket
import unittest
from contextlib import redirect_stderr
from typing import cast
from unittest.mock import patch

from lingling import proxy, settings


class FakeSocket:
    """A socket stand-in that records calls and replays chunks."""

    def __init__(self, chunks=()):
        """Start with the chunks this socket will return."""
        self.chunks = list(chunks)
        self.sent = []
        self.closed = False
        self.shutdowns = 0

    def recv(self, size):
        """Return the next chunk, then EOF."""
        return self.chunks.pop(0) if self.chunks else b""

    def sendall(self, data):
        """Record one outgoing payload."""
        self.sent.append(data)

    def shutdown(self, _how):
        """Record one shutdown."""
        self.shutdowns += 1

    def close(self):
        """Record the close."""
        self.closed = True


class HeadTest(unittest.TestCase):
    """Read and bound request headers."""

    def test_reads_until_the_blank_line(self):
        """Headers split across reads still reach the terminator."""
        sock = FakeSocket(
            [
                b"CONNECT example.com:443 HTTP/1.1\r\n",
                b"Host: example.com\r\n\r\n",
            ]
        )
        head = proxy.Proxy._head(sock)

        assert head is not None
        self.assertTrue(head.endswith(b"\r\n\r\n"))

    def test_rejects_an_oversized_header(self):
        """A header past the cap is answered with 431 and dropped."""
        sock = FakeSocket([b"x" * (settings.PROXY_MAX_HEAD + 1)])
        head = proxy.Proxy._head(sock)

        self.assertIsNone(head)
        self.assertEqual(sock.sent, [proxy.REPLY_431])

    def test_eof_before_the_blank_line_is_silent(self):
        """A client that disappears is not answered."""
        sock = FakeSocket()

        self.assertIsNone(proxy.Proxy._head(sock))
        self.assertEqual(sock.sent, [])


class TargetTest(unittest.TestCase):
    """Parse the CONNECT target."""

    def test_ipv4_target(self):
        """A host and port are split at the last colon."""
        target = proxy.Proxy._target(
            b"CONNECT example.com:443 HTTP/1.1\r\n\r\n"
        )

        self.assertEqual(target, ("example.com", 443))

    def test_ipv6_target_loses_its_brackets(self):
        """Bracketed IPv6 addresses keep their inner colons."""
        target = proxy.Proxy._target(
            b"CONNECT [2001:db8::1]:443 HTTP/1.1\r\n\r\n"
        )

        self.assertEqual(target, ("2001:db8::1", 443))

    def test_rejects_other_methods(self):
        """Only CONNECT is proxied."""
        with self.assertRaises(ValueError):
            proxy.Proxy._target(b"GET / HTTP/1.1\r\n\r\n")

    def test_rejects_a_bad_port(self):
        """Ports must be numeric and inside the TCP range."""
        values = (
            b"CONNECT example.com:abc HTTP/1.1\r\n\r\n",
            b"CONNECT example.com:0 HTTP/1.1\r\n\r\n",
            b"CONNECT example.com:70000 HTTP/1.1\r\n\r\n",
            b"CONNECT :443 HTTP/1.1\r\n\r\n",
        )

        for value in values:
            with self.assertRaises(ValueError, msg=value):
                proxy.Proxy._target(value)


class LifecycleTest(unittest.TestCase):
    """Move lanes and cut connections without leaking sockets."""

    def url(self, host):
        """Return the proxy URL for one configured host."""
        item = proxy.Proxy("a")
        item.port = 1234

        with patch.object(settings, "PROXY_HOST", host):
            return item.url

    def test_url_for_ipv4_host(self):
        """An IPv4 proxy URL is plain."""
        self.assertEqual(self.url("127.0.0.1"), "http://127.0.0.1:1234")

    def test_url_brackets_ipv6_host(self):
        """An IPv6 proxy URL is bracketed."""
        self.assertEqual(self.url("::1"), "http://[::1]:1234")

    def test_switch_moves_and_cuts(self):
        """A switch changes the lane and cuts every tracked pair."""
        left = FakeSocket()
        right = FakeSocket()
        item = proxy.Proxy("a")
        item.active.add((left, right))

        item.switch("b")

        self.assertEqual(item.lane, "b")
        self.assertEqual(item.generation, 1)
        self.assertEqual(item.active, set())
        self.assertEqual(left.shutdowns, 1)
        self.assertEqual(right.shutdowns, 1)

    def test_stop_closes_the_listener(self):
        """Stopping closes the listening socket."""
        server = FakeSocket()
        item = proxy.Proxy("a")
        item.server = cast(socket.socket, server)

        item.stop()

        self.assertIsNone(item.server)
        self.assertTrue(server.closed)

    def test_track_refuses_a_stale_generation(self):
        """A connection that raced a switch is not tracked."""
        left = FakeSocket()
        right = FakeSocket()
        item = proxy.Proxy("a")

        self.assertTrue(item._track(left, right, 0))
        self.assertIn((left, right), item.active)
        self.assertFalse(item._track(left, right, 1))

        item._untrack(left, right)

        self.assertEqual(item.active, set())

    def test_note_without_a_listener_is_quiet(self):
        """No event callback means no event work."""
        proxy.Proxy("a")._note("open", lane="a")

    def test_note_reports_a_failing_callback(self):
        """A log failure is visible and does not break the relay."""

        def fail(*args, **fields):
            """Fail like a full disk."""
            raise OSError("disk")

        stderr = io.StringIO()
        item = proxy.Proxy("a", fail)

        with redirect_stderr(stderr):
            item._note("open", lane="a")

        self.assertIn("proxy event", stderr.getvalue())
