"""Manifest route that names the newest installable Lingling release."""

import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler

PACKAGE = os.environ.get("LINGLING_PACKAGE") or "lingling"
ROUTE = os.environ.get("LINGLING_API_ROUTE") or "/api/latest"
SCHEMA = int(os.environ.get("LINGLING_UPDATE_SCHEMA") or "1")
PYPI_URL = os.environ.get("LINGLING_PYPI_URL") or (
    f"https://pypi.org/pypi/{PACKAGE}/json"
)
PROJECT_URL = (
    os.environ.get("LINGLING_PROJECT_URL")
    or f"https://pypi.org/project/{PACKAGE}/"
)
PYPI_TIMEOUT = float(os.environ.get("LINGLING_PYPI_TIMEOUT") or "3.0")
NETWORK = os.environ.get("LINGLING_NETWORK") or "Route64"
TYPE = "application/json; charset=utf-8"
CDN_CACHE = (
    os.environ.get("LINGLING_CDN_CACHE")
    or "max-age=300, stale-while-revalidate=86400"
)
BROWSER_CACHE = (
    os.environ.get("LINGLING_BROWSER_CACHE") or "public, max-age=60"
)
NOTICE = os.environ.get("LINGLING_NOTICE") or (
    f"{PACKAGE.title()} uses {NETWORK}. After updating, run: {PACKAGE} setup"
)
MIN_SUPPORTED = os.environ.get("LINGLING_MIN_SUPPORTED") or None
RETIRED = {
    item.strip()
    for item in (os.environ.get("LINGLING_RETIRED") or "").split(",")
    if item.strip()
}


def _key(version: str) -> tuple:
    """Sortable key for the version forms this project publishes."""
    text = (version or "").strip().lstrip("vV").split("+", 1)[0].strip()
    post = 0

    if ".post" in text:
        text, _, tail = text.partition(".post")
        digits = re.sub(r"\D", "", tail)
        post = int(digits) if digits else 1

    parts = []

    for chunk in text.split("."):
        digits = re.sub(r"\D", "", chunk)
        parts.append(int(digits) if digits else 0)

    parts += [0] * (3 - len(parts))
    return (parts[0], parts[1], parts[2], 1 if post else 0, post)


def _fetch(url: str) -> bytes:
    """Fetch an https URL, refusing every other scheme."""
    parsed = urllib.parse.urlsplit(url)

    if parsed.scheme != "https" or not parsed.hostname:
        raise ValueError("registry URL must be https")

    target = urllib.parse.urlunsplit(
        (parsed.scheme, parsed.netloc, parsed.path or "/", parsed.query, "")
    )
    request = urllib.request.Request(
        target,
        headers={"User-Agent": PACKAGE + "-update-api"},
    )
    opener = urllib.request.build_opener()

    with opener.open(request, timeout=PYPI_TIMEOUT) as response:
        if response.status != HTTPStatus.OK:
            raise OSError("HTTP " + str(response.status))
        return response.read()


def _registry():
    """Fetch the registry document, or None when it cannot answer."""
    try:
        return json.loads(_fetch(PYPI_URL))
    except (OSError, ValueError) as exc:
        print("latest: " + str(exc), file=sys.stderr)
        return None


def _installable(version: str, files: list, retired: set) -> bool:
    """Return True when a release has a file pip still accepts."""
    if not files or version in retired:
        return False

    return not all(item.get("yanked") for item in files)


def _best_release(releases: dict, retired: set) -> str | None:
    """Newest version with at least one installable file."""
    best = None

    for version, files in releases.items():
        if not _installable(version, files or [], retired):
            continue
        if best is None or _key(version) > _key(best):
            best = version

    return best


def newest_installable() -> str | None:
    """Ask the registry for the newest release with a usable file."""
    doc = _registry()

    if not isinstance(doc, dict):
        return None

    best = _best_release(doc.get("releases") or {}, RETIRED)

    if best is not None:
        return best

    fallback = (doc.get("info") or {}).get("version")
    return None if fallback in RETIRED else fallback


def manifest() -> dict:
    """Return the JSON body the client polls on launch."""
    return {
        "schema": SCHEMA,
        "package": PACKAGE,
        "latest": newest_installable(),
        "min_supported": MIN_SUPPORTED,
        "notice": NOTICE,
        "url": PROJECT_URL,
        "checked_at": int(time.time()),
    }


class Handler(BaseHTTPRequestHandler):
    """Serve the manifest route and nothing else."""

    def _send(self, code: int, payload: dict) -> None:
        """Write one JSON response with the project cache headers."""
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", TYPE)
        self.send_header("Vercel-CDN-Cache-Control", CDN_CACHE)
        self.send_header("Cache-Control", BROWSER_CACHE)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()

        if self.command != "HEAD":
            self.wfile.write(body)

    def do_GET(self) -> None:
        """Route the request path to the manifest or a small 404."""
        path = (self.path or "").split("?", 1)[0].rstrip("/")

        if path == ROUTE:
            self._send(200, manifest())
        else:
            self._send(404, {"error": "not found", "try": ROUTE})

    def do_HEAD(self) -> None:
        """Answer HEAD with the same headers as GET."""
        self.do_GET()

    def log_message(self, fmt, *args) -> None:
        """Keep the function log quiet; the platform records requests."""
        return


# Vercel imports the lowercase name as the function entry point.
handler = Handler
