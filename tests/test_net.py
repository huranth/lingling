"""HTTPS-only fetching for the updater and tunnel."""

import unittest
from unittest.mock import patch

from lingling import net


class FakeResponse:
    """Minimal HTTP response for one fetch."""

    def __init__(self, status=200, body=b"ok", url="https://x.test/a?b=1"):
        """Store the status, body, and final URL this response returns."""
        self.status = status
        self.body = body
        self.url = url

    def read(self, size=-1):
        """Return the body, honouring the read size."""
        if size < 0:
            return self.body
        return self.body[:size]

    def geturl(self):
        """Return the URL this response ended on."""
        return self.url

    def __enter__(self):
        """Enter the response context."""
        return self

    def __exit__(self, *args):
        """Leave the response context."""
        return False


class FakeOpener:
    """Record the request and hand back a response."""

    def __init__(self, response):
        """Wrap the response this opener will return."""
        self.response = response
        self.request = None
        self.timeout = None

    def open(self, request, timeout=None):
        """Record the request instead of sending it."""
        self.request = request
        self.timeout = timeout
        return self.response


class UrlTest(unittest.TestCase):
    """Refuse anything that is not a plain https URL."""

    def test_rejects_other_schemes(self):
        """http, file, and a bare host are all refused."""
        for url in ("http://x.test", "file:///etc/passwd", "x.test"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                net.get(url, 1)

    def test_rejects_a_missing_host(self):
        """An https URL still needs a host."""
        with self.assertRaises(ValueError):
            net.get("https:///path", 1)


class FetchTest(unittest.TestCase):
    """Build the request and check the status."""

    def fetch(self, response=None):
        """Fetch one URL through a fake opener."""
        opener = FakeOpener(response or FakeResponse())

        with patch.object(
            net.urllib.request,
            "build_opener",
            return_value=opener,
        ):
            body = net.get(
                "https://x.test/a?b=1",
                5,
                headers={"X-Test": "1"},
                limit=4,
            )

        return opener, body

    def test_query_stays_in_the_request_url(self):
        """The query string is kept and the headers are sent."""
        opener, body = self.fetch()

        self.assertEqual(opener.request.full_url, "https://x.test/a?b=1")
        self.assertEqual(opener.request.get_method(), "GET")
        self.assertEqual(opener.request.get_header("X-test"), "1")
        self.assertEqual(opener.timeout, 5)
        self.assertEqual(body, b"ok")

    def test_error_status_is_not_returned_as_data(self):
        """A 500 response is an error, not an empty document."""
        with self.assertRaises(OSError):
            self.fetch(response=FakeResponse(status=500))

    def test_limit_reads_one_byte_past_the_cap(self):
        """The caller can still tell that the body was too large."""
        _, body = self.fetch(response=FakeResponse(body=b"123456"))

        self.assertEqual(body, b"12345")

    def test_redirect_away_from_https_is_refused(self):
        """A redirect to plain http is not treated as data."""
        response = FakeResponse(url="http://x.test/a")

        with self.assertRaises(OSError):
            self.fetch(response=response)
