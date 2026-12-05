"""Local HTTP CONNECT proxy that binds every connection to a lane."""

import select
import socket
import threading
import time
from contextlib import suppress
from typing import NamedTuple

from . import settings, term

MAX_HEAD = settings.PROXY_MAX_HEAD
HEAD_CHUNK = settings.PROXY_HEAD_CHUNK
CHUNK = settings.PROXY_CHUNK
BACKLOG = settings.PROXY_BACKLOG
SELECT = settings.PROXY_SELECT

REPLY_431 = b"HTTP/1.1 431 Header Too Large\r\n\r\n"
REPLY_405 = b"HTTP/1.1 405 Method Not Allowed\r\n\r\n"
REPLY_200 = b"HTTP/1.1 200 Connection Established\r\n\r\n"
NO_IPV6 = "no IPv6 address to bind"


class _Target(NamedTuple):
    """Where one CONNECT request wants to go."""

    host: str
    port: int


class _Spot(NamedTuple):
    """One connection: the lane it used, where it went, and its start."""

    lane: str
    target: _Target
    started: float


def cut(sock) -> None:
    """Shut a socket down so a blocked relay wakes immediately."""
    with suppress(OSError):
        sock.shutdown(socket.SHUT_RDWR)


def close(sock) -> None:
    """Close a socket, including one that is already gone."""
    if sock is None:
        return

    with suppress(OSError):
        sock.close()


def ms(started: float) -> int:
    """Milliseconds since a monotonic start."""
    return int((time.monotonic() - started) * settings.MS_SECOND)


class Proxy:
    """Accept local CONNECT requests and relay them from one lane."""

    def __init__(self, lane: str, events=None) -> None:
        """Record the first lane; the port is bound in start()."""
        self.lane = lane
        self.events = events
        self.server: socket.socket | None = None
        self.port: int | None = None
        self.lock = threading.Lock()
        self.active: set[tuple] = set()
        self.generation = 0

    def start(self) -> None:
        """Bind an ephemeral local port and accept in a daemon thread."""
        family = (
            socket.AF_INET6 if ":" in settings.PROXY_HOST else socket.AF_INET
        )
        server = socket.socket(family, socket.SOCK_STREAM)

        try:
            server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            server.bind((settings.PROXY_HOST, 0))
            server.listen(BACKLOG)
        except OSError:
            server.close()
            raise

        self.server = server
        self.port = server.getsockname()[1]
        threading.Thread(target=self._loop, daemon=True).start()

    def stop(self) -> None:
        """Stop accepting and cut every relay in flight."""
        if self.server:
            self.server.close()
            self.server = None

        self._cut_all()

    def switch(self, lane: str) -> None:
        """Move new connections to lane and cut the ones on the old one."""
        with self.lock:
            self.lane = lane
            self.generation += 1

        self._cut_all()

    @property
    def url(self) -> str:
        """The proxy URL handed to OpenCode."""
        host = settings.PROXY_HOST

        if ":" in host and not host.startswith("["):
            host = "[" + host + "]"

        return f"http://{host}:{self.port}"

    def _cut_all(self) -> None:
        """Cut every tracked pair, leaving the set empty."""
        with self.lock:
            pairs = list(self.active)
            self.active.clear()

        for left, right in pairs:
            cut(left)
            cut(right)

    def _loop(self) -> None:
        """Accept until the listening socket is closed."""
        server = self.server

        while server is not None:
            try:
                client, _ = server.accept()
            except OSError:
                return

            threading.Thread(
                target=self._handle,
                args=(client,),
                daemon=True,
            ).start()

    @staticmethod
    def _head(client) -> bytes | None:
        """Read request headers up to the blank line, or reject them."""
        head = b""

        while True:
            if len(head) > MAX_HEAD:
                client.sendall(REPLY_431)
                return None
            if b"\r\n\r\n" in head:
                return head

            part = client.recv(HEAD_CHUNK)

            if not part:
                return None

            head += part

    @staticmethod
    def _target(head: bytes) -> _Target:
        """Parse a CONNECT target, rejecting every other method."""
        line = head.split(b"\r\n", 1)[0].decode("latin1")
        method, target, _ = line.split(" ", 2)

        if method != "CONNECT":
            raise ValueError("method")

        host, _, port = target.rpartition(":")

        if not host or not port.isdigit():
            raise ValueError("target")

        number = int(port)

        if not 1 <= number <= 65535:
            raise ValueError("port")

        return _Target(host.strip("[]"), number)

    @staticmethod
    def _connect(host: str, port: int, lane: str):
        """Open one TCP connection bound to lane, trying IPv6 addresses."""
        infos = socket.getaddrinfo(
            host,
            port,
            socket.AF_UNSPEC,
            socket.SOCK_STREAM,
        )
        fault = None

        for family, kind, proto, _, addr in infos:
            if family != socket.AF_INET6:
                continue

            sock = socket.socket(family, kind, proto)

            try:
                sock.bind((lane, 0))
                sock.connect(addr)
                return sock
            except OSError as exc:
                fault = exc
                sock.close()

        if fault:
            raise fault

        raise OSError(NO_IPV6)

    @staticmethod
    def _pipe(left, right) -> None:
        """Relay bytes both ways until either side closes."""
        while True:
            ready, _, _ = select.select([left, right], [], [], SELECT)

            for sock in ready:
                data = sock.recv(CHUNK)

                if not data:
                    return

                other = right if sock is left else left
                other.sendall(data)

    def _handle(self, client) -> None:
        """Serve one CONNECT request and record how it ended."""
        started = time.monotonic()

        try:
            head = self._head(client)
        except OSError as exc:
            self._note(
                "fail",
                lane="",
                host="",
                port=0,
                ms=ms(started),
                note=str(exc),
            )
            close(client)
            return

        if head is None:
            close(client)
            return

        try:
            target = self._target(head)
        except ValueError:
            client.sendall(REPLY_405)
            close(client)
            return

        self._serve(client, target, started)

    def _serve(self, client, target: _Target, started: float) -> None:
        """Connect, acknowledge, and relay one request."""
        remote = None
        spot = _Spot("", target, started)
        opened = False
        failed = False

        try:
            with self.lock:
                spot = _Spot(self.lane, target, started)
                generation = self.generation

            remote = self._connect(target.host, target.port, spot.lane)

            if not self._track(client, remote, generation):
                return

            opened = True
            self._open(client, remote, spot)
            self._pipe(client, remote)
        except (OSError, ValueError) as exc:
            failed = True
            self._fault(exc, spot, opened)
        finally:
            self._untrack(client, remote)
            close(client)
            close(remote)

            if opened and not failed:
                self._note(
                    "close",
                    lane=spot.lane,
                    host=target.host,
                    port=target.port,
                    ms=ms(started),
                )

    def _open(self, client, remote, spot: _Spot) -> None:
        """Record the address family and let the client stream."""
        family = "ipv6" if remote.family == socket.AF_INET6 else "ipv4"
        self._note(
            "open",
            lane=spot.lane,
            host=spot.target.host,
            port=spot.target.port,
            note=family,
        )
        client.sendall(REPLY_200)

    def _fault(self, exc: Exception, spot: _Spot, opened: bool) -> None:
        """Record a connection that was refused or dropped mid-stream."""
        self._note(
            "close" if opened else "fail",
            lane=spot.lane,
            host=spot.target.host,
            port=spot.target.port,
            ms=ms(spot.started),
            note="reset" if opened else str(exc),
        )

    def _track(self, client, remote, generation: int) -> bool:
        """Track a pair only when no switch happened while it connected."""
        with self.lock:
            if generation != self.generation:
                return False

            self.active.add((client, remote))
            return True

    def _untrack(self, client, remote) -> None:
        """Forget a pair after its relay ends."""
        with self.lock:
            self.active.discard((client, remote))

    def _note(self, kind: str, **fields) -> None:
        """Offer one event to the log; never break a relay over it."""
        if self.events is None:
            return

        # A failed log line must not take down a working connection.
        try:
            self.events(kind, **fields)
        except Exception as exc:
            term.warn("proxy event", exc)
