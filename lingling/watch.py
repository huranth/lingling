"""Watch the OpenCode database and move a limited session to a fresh lane."""

import json
import os
import sqlite3
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from . import settings, store, term

LIMIT = settings.FREE_LIMIT
PAUSE = settings.WATCH_PAUSE
STRIKE = settings.WATCH_STRIKE
WALL = settings.WATCH_WALL
PROBE = settings.WATCH_PROBE
SOFT = settings.WATCH_SOFT
DAY = settings.WATCH_DAY
GATE = settings.WATCH_GATE
LONG = settings.WATCH_LONG
CEIL = settings.WATCH_MAX
MARKERS = tuple(m.lower() for m in settings.LIMIT_MARKERS if m)

# OpenCode owns this schema; the queries are fixed strings with bound values.
SQL_ROWS = (
    "select rowid, id, session_id, time_created, time_updated, data "
    "from session_message where type = 'assistant' "
    "and (rowid > ? or time_updated > ?) order by rowid"
)
SQL_LATEST = "select max(rowid), max(time_updated) from session_message"
SQL_PARENT = "select parent_id from session_v2 where id = ?"
SQL_RECENT = (
    "select data from session_message where session_id = ? "
    "and type = 'assistant' order by rowid desc limit ?"
)


@dataclass(frozen=True)
class Signals:
    """Paths the OpenCode plugin writes to ask for action."""

    switch: str = ""
    recover: str = ""
    reset: str = ""


@dataclass(frozen=True)
class Actions:
    """What the watcher calls when a lane finishes, fails, or resets."""

    emit: Callable[..., None]
    rotate: Callable[[str], str | None] | None = None
    spend: Callable[[str], None] | None = None
    count: Callable[[str], int] | None = None
    reset: Callable[[], None] | None = None
    signals: Signals = Signals()


def clock(value: int) -> str:
    """Format a millisecond timestamp for the proof log."""
    try:
        return datetime.fromtimestamp(value / settings.MS_SECOND).strftime(
            settings.CLOCK_FORMAT
        )
    except (OSError, OverflowError, TypeError, ValueError):
        return ""


def span(seconds: float) -> str:
    """Render a duration in the largest useful unit."""
    seconds = max(0, int(seconds))
    hour = settings.SECONDS_HOUR
    minute = settings.SECONDS_MINUTE

    if seconds >= hour:
        return (
            str(seconds // hour) + "h " + str((seconds % hour) // minute) + "m"
        )
    if seconds >= minute:
        return str(seconds // minute) + "m " + str(seconds % minute) + "s"

    return str(seconds) + "s"


def reset() -> float:
    """Seconds until the next UTC midnight, plus a small settle margin."""
    day = settings.SECONDS_DAY
    now = time.time()
    return day - (now % day) + settings.RESET_SLACK


def size_of(data: dict) -> int:
    """Prompt tokens a message used: input plus cache reads."""
    tokens = data.get("tokens") or {}

    if not isinstance(tokens, dict):
        return 0

    cache = tokens.get("cache") or {}

    if not isinstance(cache, dict):
        cache = {}

    try:
        return int(tokens.get("input") or 0) + int(cache.get("read") or 0)
    except (TypeError, ValueError):
        return 0


def _object(value) -> dict:
    """Return a dict value or an empty one."""
    return value if isinstance(value, dict) else {}


def _message(raw) -> dict:
    """Parse one message payload, tolerating invalid JSON."""
    try:
        return _object(json.loads(raw))
    except (TypeError, ValueError):
        return {}


def _json_object(text: str) -> dict:
    """Parse a JSON object, or return an empty one."""
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        return {}

    return data if isinstance(data, dict) else {}


def _seconds(value) -> float:
    """Convert a millisecond hint to non-negative seconds."""
    try:
        return max(0.0, float(value or 0)) / settings.MS_SECOND
    except (TypeError, ValueError):
        return 0.0


def _millis(value) -> int:
    """Convert a timestamp hint to non-negative milliseconds."""
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def _error_texts(error) -> list[str]:
    """Collect the text fields a limit error can hide in."""
    if isinstance(error, str):
        return [error]
    if not isinstance(error, dict):
        return []

    texts = []

    for slot in (error, _object(error.get("data"))):
        for key in ("message", "type"):
            value = slot.get(key)

            if isinstance(value, str) and value:
                texts.append(value)

    return texts


def _has_limit(text: str) -> bool:
    """Return True when text names a free-plan wall in known wording."""
    if not text:
        return False

    if any(marker and marker in text for marker in MARKERS):
        return True

    return "free" in text and any(
        word in text for word in ("limit", "exceed", "usage")
    )


def is_limit_error(error) -> bool:
    """Return True when an OpenCode error is the free-plan wall."""
    if not error:
        return False
    if isinstance(error, str):
        return _has_limit(error.lower())
    if not isinstance(error, dict):
        return False
    if error.get("type") == LIMIT:
        return True

    return _has_limit("\n".join(_error_texts(error)).lower())


def _candidates(data: dict) -> list:
    """Every error slot a message can carry."""
    found = []

    if data.get("error"):
        found.append(data["error"])

    retry = data.get("retry")

    if isinstance(retry, dict) and retry.get("error"):
        found.append(retry["error"])

    return found


def _fallback(data: dict) -> tuple:
    """Catch free-limit text that arrived outside the typed error field."""
    if data.get("finish") != "error":
        return None, ""

    try:
        blob = json.dumps(data).lower()
    except (TypeError, ValueError):
        return None, ""

    if not _has_limit(blob):
        return None, ""

    candidates = _candidates(data)
    first = candidates[0] if candidates else None

    if isinstance(first, dict):
        return first, str(first.get("message") or blob[:300])

    return True, blob[:300]


def find_limit(data: dict | None) -> tuple:
    """Return (error, message) when this message hit the free wall."""
    if not isinstance(data, dict):
        return None, ""

    for error in _candidates(data):
        if not is_limit_error(error):
            continue
        if isinstance(error, dict):
            return error, str(error.get("message") or "")
        return error, str(error)

    return _fallback(data)


def wait_of(data: dict) -> float:
    """Seconds a provider asked us to wait, from either error slot."""
    error = data.get("error")
    wait = error.get("retryAfterMs") if isinstance(error, dict) else 0

    if not wait:
        retry = data.get("retry")

        if isinstance(retry, dict):
            inner = retry.get("error")
            wait = inner.get("retryAfterMs") if isinstance(inner, dict) else 0

    return _seconds(wait)


def _cooldown(wait: float, gates: int) -> float:
    """How long to hold: provider hint, gate, then a full day."""
    if wait > LONG:
        return wait
    if wait > 0:
        return max(wait, GATE)
    if gates >= settings.WATCH_GATES:
        return reset()

    return GATE


class Watcher:
    """Follow OpenCode's message table and keep the session on a live lane."""

    def __init__(
        self,
        root,
        lane: str,
        actions: Actions,
        served: dict | None = None,
    ) -> None:
        """Start from one lane with the counts carried between runs."""
        self.path = os.path.join(root, *settings.OPENCODE_DB)
        self.signals = actions.signals
        self.lane = lane
        self.actions = actions
        self.emit = actions.emit
        self.rotate = actions.rotate
        self.spend = actions.spend
        self.count = actions.count
        self.reset_route = actions.reset
        self.served: dict[str, int] = dict(served or {})
        self.stop_event = threading.Event()
        self.thread: threading.Thread | None = None
        self.tokens: dict[str, int] = {}
        self.walls: dict[str, float] = {}
        self.hits: set[str] = set()
        self.probe: str = ""
        self.probed_at: float = 0.0
        self.strikes: int = 0
        self.struck: dict[str, float] = {}
        self.streak_at: float = 0.0
        self.seen: dict[str, bool] = {}
        self.lanes: dict[str, str] = {}
        self.refused: dict[str, set] = {}
        self.pending: tuple[str, float] | None = None
        self.soft: tuple[str, float] | None = None
        self.until: float = 0.0
        self.gates: int = 0
        self.history: list[tuple[int, str]] = [
            (int(time.time() * settings.MS_SECOND), lane)
        ]
        self.since: int = 0
        self.updated: int = 0

    def _lane_at(self, start: int) -> str:
        """Return the lane that was active at a message start time."""
        lane = self.history[0][1]

        for at, name in self.history:
            if at > start:
                break
            lane = name

        return lane

    def start(self) -> None:
        """Read the current cursor and begin polling in a daemon thread."""
        self.since, self.updated = self._latest()

        if self.served.get(self.lane, 0) >= SOFT:
            self.soft = (self.lane, time.monotonic())

        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    def stop(self) -> None:
        """Stop the poll thread, then read anything left in the log."""
        self.stop_event.set()

        if self.thread:
            self.thread.join(timeout=settings.WATCH_JOIN)

        self.poll()

    def poll(self) -> None:
        """Read new messages, handle signals, then act on due timers."""
        self._reset_signal()
        self._signal()
        rows = self._rows()

        for row in rows:
            self._show_guarded(row)

        if rows:
            self._advance(rows)

        self._due()

    def _show_guarded(self, row) -> None:
        """Render one row, remembering it even when parsing fails."""
        try:
            self._show(row)
        except (KeyError, TypeError, ValueError) as exc:
            term.warn("watch row", exc)

            if len(row) > 1:
                self.seen[row[1]] = True

    def _advance(self, rows) -> None:
        """Move the cursor past every row just read."""
        self.since = max(self.since, max(row[0] for row in rows))
        self.updated = max(
            self.updated,
            max((row[4] or 0) for row in rows),
        )

    def _loop(self) -> None:
        """Poll until stop, reporting a repeated failure only once."""
        last = ""

        while not self.stop_event.is_set():
            try:
                self.poll()
                last = ""
            except (OSError, sqlite3.Error, ValueError) as exc:
                text = str(exc)

                if text != last:
                    term.warn("watch", exc)
                    last = text

            self.stop_event.wait(settings.WATCH_POLL)

    def _open(self):
        """Open the OpenCode database read-only, or None when unavailable."""
        try:
            return sqlite3.connect(
                f"file:{self.path}?mode=ro",
                uri=True,
                timeout=settings.WATCH_TIMEOUT,
            )
        except sqlite3.Error as exc:
            term.warn("watch database", exc)
            return None

    def _rows(self):
        """Read assistant messages newer than either cursor."""
        con = self._open()

        if con is None:
            return []

        try:
            return con.execute(SQL_ROWS, (self.since, self.updated)).fetchall()
        except sqlite3.Error as exc:
            term.warn("watch query", exc)
            return []
        finally:
            con.close()

    def _latest(self) -> tuple[int, int]:
        """Return the highest row id and update time in the database."""
        con = self._open()

        if con is None:
            return 0, 0

        try:
            row = con.execute(SQL_LATEST).fetchone()
            return row[0] or 0, row[1] or 0
        except sqlite3.Error as exc:
            term.warn("watch cursor", exc)
            return 0, 0
        finally:
            con.close()

    def _paused(self) -> bool:
        """Check whether a cooldown is still holding new work."""
        return bool(self.until and time.monotonic() < self.until)

    def _show(self, row) -> None:
        """Turn one database row into request, wall, and done events."""
        _, mid, session, created, _, raw = row

        if self.seen.get(mid, False):
            return

        data = _message(raw)
        times = _object(data.get("time"))
        start = times.get("created") or created
        lane = self._row_lane(mid, start, _object(data.get("model")))
        found, message = find_limit(data)

        if found is not None and lane == self.lane:
            self._limit(lane, (mid, wait_of(data)), session, message)

        self._complete(lane, start, data, session)
        self.seen[mid] = True

    def _row_lane(self, mid: str, start: int, model: dict) -> str:
        """Assign a message to the lane active when it started."""
        if mid not in self.lanes:
            self.lanes[mid] = self._lane_at(start)

            if not self._paused():
                self.emit(
                    "request",
                    lane=self.lanes[mid],
                    clock=clock(start),
                    model=model.get("id") or "",
                    provider=model.get("providerID") or "",
                )

        return self.lanes[mid]

    def _complete(
        self,
        lane: str,
        start: int,
        data: dict,
        session: str,
    ) -> None:
        """Emit and book a finished message unless it is paused or failed."""
        done = _object(data.get("time")).get("completed")

        if not done or self._paused():
            return

        self.emit(
            "done",
            lane=lane,
            clock=clock(done),
            ms=max(0, int(done - start)),
            model=_object(data.get("model")).get("id") or "",
        )
        self._done(lane, data, session)

    def _done(self, lane: str, data: dict, session: str = "") -> None:
        """Book one finished message and retire a lane at its day cap."""
        if data.get("finish") == "error":
            return

        start = _millis(_object(data.get("time")).get("created"))
        size = size_of(data)

        if lane == self.probe:
            self.probe = ""
            self.probed_at = 0.0

        # A completion on the live lane clears the streak. One on a lane we
        # already left only proves that lane served, so drop its refusal.
        if lane == self.lane:
            self._clear_strikes()
        else:
            self._served(lane, start)

        if size and session:
            self.tokens[session] = size

        self.served[lane] = self.served.get(lane, 0) + 1

        if self.count:
            self.count(lane)

        self._clear(lane)
        self._cap(lane)

    def _cap(self, lane: str) -> None:
        """Retire at the day cap, or mark a soft move at the soft cap."""
        served = self.served.get(lane, 0)

        if served >= DAY:
            self._spend_lane(lane)
            self.soft = (lane, time.monotonic())
            return

        if (
            served >= SOFT
            and self.soft is None
            and self.pending is None
            and not self.until
        ):
            self.soft = (lane, time.monotonic())

    def _limit(
        self, lane: str, hint: tuple, session: str, message: str
    ) -> None:
        """Count distinct failures and act once the strike limit is reached."""
        if lane != self.lane:
            return

        mid, wait = hint
        seen = self.refused.setdefault(lane, set())

        if mid in seen:
            return

        seen.add(mid)

        if len(seen) < STRIKE:
            return

        self._hit(lane, self._root(session) or session, (mid, wait, message))

    def _claim(self, mid: str) -> bool:
        """Return True for a new limit message and remember it."""
        if not mid:
            return True
        if mid in self.hits:
            return False

        self.hits.add(mid)
        return True

    def _hit(self, lane: str, session: str, hint: tuple) -> None:
        """Rotate off a limit; call a wall once fresh lanes keep refusing."""
        mid, wait, message = hint

        if lane != self.lane or not self._claim(mid):
            return

        now = time.monotonic()
        self._strike(lane, now)

        self.until = 0.0
        self.gates = 0
        self._spend_lane(lane)
        self.emit("limit", lane=lane, note=message)

        fresh = self._fresh(lane)
        self.probe = fresh
        self.probed_at = now if fresh else 0.0
        ready = (
            self.strikes >= WALL
            and now - self.streak_at >= settings.WATCH_WALL_SPAN
        )

        if not fresh or ready:
            self._wall(lane, session, hint)

        if not fresh:
            self._hold(lane, wait or reset())

    def _strike(self, lane: str, now: float) -> None:
        """Count a fresh-lane refusal, or end the streak when it served."""
        if not self._refused(lane):
            self._clear_strikes()
            return

        if not self.strikes:
            self.streak_at = now

        self.strikes += 1
        self.struck[lane] = now

    def _refused(self, lane: str) -> bool:
        """Return True when a fresh lane failed before it had time to serve."""
        # A lane that served before its limit just ran out of quota and says
        # nothing about the next lane; only an immediate refusal counts.
        return (
            bool(self.probe)
            and lane == self.probe
            and time.monotonic() - self.probed_at <= PROBE
        )

    def _served(self, lane: str, start: int) -> None:
        """Drop a refusal when that same lane turns out to have served."""
        if start < self._lane_since(lane):
            return

        if self.struck.pop(lane, None) is None:
            return

        self.strikes = max(0, self.strikes - 1)
        self.streak_at = min(self.struck.values(), default=0.0)

    def _lane_since(self, lane: str) -> int:
        """Millisecond time this lane became the active one."""
        at = 0

        for when, name in self.history:
            if name == lane:
                at = when

        return at

    def _clear_strikes(self) -> None:
        """Forget the current refusal streak."""
        self.strikes = 0
        self.struck.clear()
        self.streak_at = 0.0

    def _wall(self, lane: str, session: str, hint: tuple) -> None:
        """Report lanes that keep refusing after a move and offer a rescue."""
        mid, _, message = hint

        if session and session in self.walls:
            return

        self.emit("wall", lane=lane, note=message)

        if not self.signals.recover or not session:
            return

        self.walls[session] = time.monotonic()
        self._offer(session, mid, message)

    def _spend_lane(self, lane: str) -> None:
        """Retire a limited lane, reporting a state write failure."""
        if not self.spend:
            return

        try:
            self.spend(lane)
        except OSError as exc:
            term.warn("lane spend", exc)

    def _root(self, session: str) -> str:
        """Walk parent links to the root session, with a depth cap."""
        if not session:
            return ""

        con = self._open()

        if con is None:
            return session

        try:
            current = session

            for _ in range(settings.WATCH_DEPTH):
                row = con.execute(SQL_PARENT, (current,)).fetchone()
                parent = row[0] if row else None

                if not parent or parent == current:
                    return current

                current = str(parent)

            return current
        except sqlite3.Error as exc:
            term.warn("watch session tree", exc)
            return session
        finally:
            con.close()

    def _last_size(self, session: str) -> int:
        """Prompt size from the newest messages when no live count exists."""
        con = self._open()

        if con is None:
            return 0

        try:
            rows = con.execute(
                SQL_RECENT,
                (session, settings.WATCH_RECENT),
            ).fetchall()
        except sqlite3.Error as exc:
            term.warn("watch size", exc)
            return 0
        finally:
            con.close()

        for (raw,) in rows:
            data = _json_object(raw)

            if not data:
                continue

            size = size_of(data)

            if size:
                return size

        return 0

    def _size(self, session: str) -> int:
        """Best known prompt size for a session."""
        if not session:
            return 0

        return self.tokens.get(session, 0) or self._last_size(session)

    def _fresh(self, lane: str) -> str:
        """Move to the next free lane and return it, or "" when stuck."""
        if not self.rotate:
            return ""

        try:
            next_lane = self.rotate(lane)
        except (OSError, RuntimeError) as exc:
            term.warn("lane rotate", exc)
            return ""

        if not next_lane or next_lane == lane:
            return ""

        self.lane = next_lane
        self.history.append((int(time.time() * settings.MS_SECOND), next_lane))
        return next_lane

    def _offer(self, session: str, mid: str = "", message: str = "") -> None:
        """Write the rescue request the TUI plugin picks up."""
        if not self.signals.recover or not session:
            return

        item = {
            "sessionID": session,
            "messageID": mid,
            "size": self._size(session),
            "error": message,
        }

        try:
            store.write_text(self.signals.recover, json.dumps(item))
        except OSError as exc:
            term.warn("rescue request", exc)

    def _take(self, path: str) -> str | None:
        """Move a signal aside, read it, and delete it; None when absent."""
        if not path:
            return None

        handled = path + settings.HANDLED_SUFFIX

        try:
            os.replace(path, handled)
        except OSError:
            return None

        try:
            return Path(handled).read_text(encoding="ascii")
        except (OSError, UnicodeDecodeError) as exc:
            term.warn("signal read", exc)
            return None
        finally:
            with suppress(OSError):
                os.unlink(handled)

    def _reset_signal(self) -> None:
        """Clear counters when the plugin drops a reset request."""
        if self._take(self.signals.reset) is not None:
            self._reset()

    def _reset(self) -> None:
        """Forget every count, window, and wall, then reset the profile."""
        if self.reset_route:
            try:
                self.reset_route()
            except (OSError, RuntimeError) as exc:
                term.warn("session reset", exc)

        self.soft = None
        self.pending = None
        self.until = 0.0
        self.gates = 0
        self.served.clear()
        self.tokens.clear()
        self.walls.clear()
        self.hits.clear()
        self.refused.clear()
        self.probe = ""
        self.probed_at = 0.0
        self._clear_strikes()

    def _hold(self, lane: str, wait: float = 0.0) -> None:
        """Pause before the next attempt, capped at one day."""
        now = time.monotonic()

        if self.until and now < self.until:
            return

        seconds = _cooldown(wait, self.gates)
        seconds = min(max(seconds, settings.WATCH_FLOOR), CEIL)
        self.gates += 1
        self.until = now + seconds
        self.pending = None
        self.soft = None
        self.emit("cool", lane=lane, note=span(seconds))

    def _signal(self) -> None:
        """Act on a switch request left by the OpenCode plugin."""
        text = self._take(self.signals.switch)

        if not text or not text.strip():
            return

        data = _json_object(text)
        session = str(data.get("sessionID") or "")
        hint = (
            str(data.get("messageID") or ""),
            _seconds(data.get("retryAfterMs")),
            str(data.get("message") or ""),
        )
        self._hit(self.lane, self._root(session) or session, hint)

    def _due(self) -> None:
        """Run whichever timer expired: cooldown, soft move, or day cap."""
        now = time.monotonic()

        if self.until:
            self._cooldown_due(now)
            return
        if self.soft:
            self._soft_due(now)
            return

        self._pending_due(now)

    def _cooldown_due(self, now: float) -> None:
        """Clear the cooldown once its deadline passes."""
        if now < self.until:
            return

        self.until = 0.0
        self.gates = 0

    def _soft_due(self, now: float) -> None:
        """Move off a lane that reached the soft cap."""
        if not self.soft:
            return

        lane, due = self.soft

        if now < due:
            return

        self.soft = None

        if lane == self.lane and self.rotate:
            self._move(lane, wait=False)

    def _pending_due(self, now: float) -> None:
        """Spend and move a lane whose pending deadline passed."""
        if not self.pending:
            return

        if not self.pending:
            return

        lane, due = self.pending

        if now < due:
            return

        self.pending = None

        if lane != self.lane or not self.rotate:
            return

        self._spend_lane(lane)
        self._move(lane)

    def _move(self, old: str, wait: bool = True) -> None:
        """Rotate the proxy and remember the new lane."""
        if self._fresh(old):
            return

        if wait and old == self.lane:
            self._hold(old, reset())

    def _clear(self, lane: str) -> None:
        """Forget per-lane windows after a successful request."""
        if self.pending and self.pending[0] == lane:
            self.pending = None
        if self.soft and self.soft[0] == lane:
            self.soft = None

        self.refused.pop(lane, None)

        if lane == self.lane:
            self.gates = 0
