"""HTTPS-only fetch helper for the updater and the tunnel installer."""

import urllib.parse
import urllib.request
from http import HTTPStatus


def get(
    url: str,
    timeout: float,
    headers: dict[str, str] | None = None,
    limit: int | None = None,
) -> bytes:
    """Fetch an https URL and return the body.

    Any other scheme is refused, so a bad setting cannot read local files.
    """
    parsed = urllib.parse.urlsplit(url)

    if parsed.scheme != "https" or not parsed.hostname:
        raise ValueError("expected an https URL, got " + repr(url))

    target = urllib.parse.urlunsplit(
        (parsed.scheme, parsed.netloc, parsed.path or "/", parsed.query, "")
    )
    request = urllib.request.Request(target, headers=headers or {})
    opener = urllib.request.build_opener()

    with opener.open(request, timeout=timeout) as response:
        final = urllib.parse.urlsplit(response.geturl())

        if final.scheme != "https":
            raise OSError("redirected away from https")
        if response.status != HTTPStatus.OK:
            raise OSError(
                "HTTP " + str(response.status) + " from " + parsed.hostname
            )
        if limit is None:
            return response.read()

        return response.read(limit + 1)
