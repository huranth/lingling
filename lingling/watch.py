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
from typing import NamedTuple

from . import settings, store, term

LIMIT = settings.FREE_LIMIT
WALL = settings.WATCH_WALL
SOFT = settings.WATCH_SOFT
DAY = settings.WATCH_DAY
SETTLE = int(settings.WATCH_SETTLE * settings.MS_SECOND)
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
SQL_ROOT = (
    "with recursive up(id, parent_id) as ("
    "select id, parent_id from session_v2 where id = ? "
    "union select s.id, s.parent_id from session_v2 s "
    "join up on s.id = up.parent_id"
    ") select id from up where parent_id is null limit 1"
)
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
    halt: str = ""
    lift: str = ""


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


def _now() -> int:
    """Return the wall clock in the milliseconds OpenCode stores."""
    return int(time.time() * settings.MS_SECOND)


def _millis(value) -> int:
    """Read a millisecond timestamp, or 0 when it is not one."""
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
    """Return True when text carries a known free-plan wall marker."""
    return any(marker and marker in text for marker in MARKERS)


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

    return None, ""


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


class _Dispatch(NamedTuple):
    """One assistant message as it left: id, lane, and start time."""

    mid: str
    lane: str
    start: int


class _Refusal(NamedTuple):
    """One limit report: message id, provider wait, and text.

    A plugin signal also carries ``at`` (milliseconds since the epoch)
    and ``retry``; a database row leaves both at their defaults.
    """

    mid: str
    wait: float
    message: str
    at: int = 0
    retry: bool = False


class _Start(NamedTuple):
    """The lane a run begins on, with the counts carried from the last one."""

    lane: str
    served: dict | None = None


class Watcher:
    """Follow OpenCode's message table and keep the session on a live lane."""

    def __init__(self, root, start: _Start, actions: Actions) -> None:
        """Start from one lane with the counts carried between runs."""
        self.path = os.path.join(root, *settings.OPENCODE_DB)
        self.signals = actions.signals
        self.lane = start.lane
        self.actions = actions
        self.emit = actions.emit
        self.rotate = actions.rotate
        self.spend = actions.spend
        self.count = actions.count
        self.reset_route = actions.reset
        self.served: dict[str, int] = dict(start.served or {})
        self.stop_event = threading.Event()
        self.thread: threading.Thread | None = None
        self._empty(start.lane)

    def _empty(self, lane: str) -> None:
        """Clear everything a run learns: walls, strikes, timers, rows."""
        self.tokens: dict[str, int] = {}
        self.walls: dict[str, float] = {}
        self.halted: list[str] = []
        self.dry = False
        self.hits: set[str] = set()
        self.moved: set[str] = set()
        self.struck: int = 0
        self.done: set[str] = set()
        self.lanes: dict[str, str] = {}
        self.refused: set[str] = set()
        self.rows: dict[str, int] = {}
        self.switched: int = 0
        self.pending: tuple[str, float] | None = None
        self.soft: tuple[str, float] | None = None
        self.until: float = 0.0
        self.gates: int = 0
        self.history: list[tuple[int, str]] = [(_now(), lane)]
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
        self._lift_signal()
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
                self.done.add(row[1])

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
        data = _message(raw)
        times = _object(data.get("time"))
        start = times.get("created") or created
        lane = self._row_lane(mid, start, _object(data.get("model")))

        # The row is written when the request is dispatched, so its start is
        # the moment the request left for the provider. Every refusal a chat
        # reports is matched against it: a signal says when the answer came
        # back, which can be long after the lane under it was retired.
        if session:
            self.rows[session] = max(self.rows.get(session, 0), start)
        found, message = find_limit(data)

        # The refusal is booked against the lane that carried it even when
        # the plugin signal already moved us off that lane: a wall is counted
        # in distinct lanes, and poll() reads the signal before these rows.
        row = _Dispatch(mid, lane, start)

        if found is not None:
            self._limit(row, _Refusal(mid, wait_of(data), message), session)

        self._complete(row, data, session)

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

    def _complete(self, row: _Dispatch, data: dict, session: str) -> None:
        """Emit and book a finished message unless it is paused or failed.

        A row is read once when its request is dispatched and again each time
        it changes, so the same message comes back on every later poll. Only
        the first read that finds it finished counts.
        """
        done = _object(data.get("time")).get("completed")

        if not done or row.mid in self.done or self._paused():
            return

        if row.mid:
            self.done.add(row.mid)

        self.emit(
            "done",
            lane=row.lane,
            clock=clock(done),
            ms=max(0, int(done - row.start)),
            model=_object(data.get("model")).get("id") or "",
        )
        self._done(row, data, session)

    def _done(self, row: _Dispatch, data: dict, session: str) -> None:
        """Book one finished message and retire a lane at its day cap."""
        if data.get("finish") == "error":
            return

        lane, start = row.lane, row.start
        size = size_of(data)

        # Only a success on the lane we rotated to proves the rotation worked.
        # A sibling's success on a lane we already left, or a reply that was
        # already in flight, says nothing about the fresh lane.
        if lane == self.lane and self.struck and start > self.struck:
            self.refused.clear()
            self.struck = 0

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

    def _limit(self, row: _Dispatch, hint: _Refusal, session: str) -> None:
        """Record a refusal, then move or wall once the session can't work."""
        mid, message = hint.mid, hint.message
        lane, start = row.lane, row.start

        # A row refusal is read after the signal that already moved us off its
        # lane, and after a lift the retired lanes are missing from the count.
        # Charging a request that left before the last rotation re-walls a
        # prefix that is serving: the wave it belongs to is already counted.
        if self._late(start):
            return

        if not self._claim(mid) or self._walled():
            return

        if self._strike(lane, start):
            self._wall(lane, session, hint)
            return

        if lane != self.lane or mid in self.moved:
            return

        if not self._move_off(lane, mid, message):
            self._wall(lane, session, hint)

    def _late(self, start: int) -> bool:
        """Check whether a request left before the last rotation."""
        return bool(self.switched) and start < self.switched

    def _strike(self, lane: str, start: int) -> bool:
        """Record a refused lane; True once two fresh lanes have refused.

        The free limit is granted per source address, so a lane that already
        served something today is simply spent: its refusal says nothing
        about the account. Only a lane that carried nothing can show the
        provider is refusing the whole prefix, and a spent lane breaks the
        chain because it is not evidence of anything.
        """
        if self.served.get(lane, 0):
            return False

        self.refused.add(lane)
        self.struck = max(self.struck, start)

        # The address carried nothing today and the provider refused it, so
        # the lane is dead for the day: retiring it here is what keeps the
        # next launch from starting on an address that already said no.
        self._spend_lane(lane)

        return len(self.refused) >= WALL

    def _claim(self, mid: str) -> bool:
        """Return True for a new limit message and remember it."""
        if not mid:
            return True
        if mid in self.hits:
            return False

        self.hits.add(mid)
        return True

    def _sent(self, session: str, hint: _Refusal) -> int:
        """Return when the refused request left for the provider.

        A retry is dispatched after the delay we asked the server to wait, so
        it left on whatever lane was live by then. Everything else is matched
        against the start of its own row, which is written at dispatch.
        """
        if hint.retry:
            return self.switched

        return self.rows.get(session, 0) or (hint.at - SETTLE)

    def _stale(self, session: str, hint: _Refusal) -> bool:
        """Check whether a report describes a request sent before a switch."""
        if not self.switched:
            return False

        return self._sent(session, hint) < self.switched

    def _hit(self, lane: str, session: str, hint: _Refusal) -> None:
        """Book a plugin refusal on its lane, then move or wall.

        The free limit follows the provider account, so a lane is only proved
        dead by a request that was dispatched to it. A report describing a
        request sent before the switch belongs to the lane already retired;
        charging that one to the fresh lane is what turned a single refusal
        into a wall.
        """
        mid, message = hint.mid, hint.message

        if lane != self.lane or mid in self.moved or self._walled():
            return

        if self._stale(session, hint):
            return

        # poll() reads the signal file before the database rows, so the row
        # for this same refusal arrives after the lane has already moved and
        # no longer matches it. Counting the strike here is the only way two
        # refused lanes ever add up; without it a walled chat rotates until
        # the prefix runs dry.
        if self._strike(lane, hint.at or _now()):
            self._wall(lane, session, hint)
            return

        # A signal refusal retires the lane the same way a row refusal does,
        # so a pool that ran dry must wall from here too.
        if not self._move_off(lane, mid, message):
            self._wall(lane, session, hint)

    def _move_off(self, lane: str, mid: str, message: str) -> bool:
        """Emit the limit, retire the lane, and move to a fresh one."""
        # Once a wall is latched every lane is refused, so a move here would
        # only spend a fresh address on a request that cannot succeed.
        if self.walls:
            return False

        self.until = 0.0
        self.gates = 0
        self.emit("limit", lane=lane, note=message)

        if mid:
            self.moved.add(mid)

        self._spend_lane(lane)

        if self._fresh(lane):
            return True

        # A reload that failed is not a wall: nothing proves the account is
        # out, and one refused lane used to wall a prefix that was serving.
        # The lane is retired, so the next refusal tries the move again.
        return not self.dry

    def _wall(self, lane: str, session: str, hint: _Refusal) -> None:
        """Latch the wall and rescue the chat that owns the refused lane."""
        mid, message = hint.mid, hint.message

        # One wall per run: the limit follows the account, not the lane, so
        # the next chat refused is the same wall and needs no second rescue.
        if self.walls:
            return

        self.emit("wall", lane=lane, note=message)

        root = self._root(session) or session
        self.walls[root] = time.monotonic()

        if not root:
            return

        self._offer(root, mid, message)

        # Every chat is stopped, the walled one included: the rescue dialog is
        # a question, not a pause in the traffic. Leaving the root free let
        # the terminal keep firing requests at a dead lane under the dialog,
        # which reads exactly like a wall that is not real.
        if session:
            self._mark(session)

        if root != session:
            self._mark(root)

    def _walled(self) -> bool:
        """Return True once a fresh lane has refused any chat."""
        return bool(self.walls)

    def _spend_lane(self, lane: str) -> None:
        """Retire a limited lane, reporting a state write failure."""
        if not self.spend:
            return

        try:
            self.spend(lane)
        except OSError as exc:
            term.warn("lane spend", exc)

    def _root(self, session: str) -> str:
        """Return the chat a session belongs to, or "" when unknown."""
        if not session:
            return ""

        con = self._open()

        if con is None:
            return session

        try:
            row = con.execute(SQL_ROOT, (session,)).fetchone()
        except sqlite3.Error as exc:
            term.warn("watch session tree", exc)
            return session
        finally:
            con.close()

        return str(row[0]) if row and row[0] else ""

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
        self.dry = False

        if not self.rotate:
            return ""

        try:
            next_lane = self.rotate(lane)
        except RuntimeError as exc:
            # The pool raises only when every single lane is spent: that is
            # the account being out, not a bad reload.
            term.warn("lane rotate", exc)
            self.dry = True
            return ""
        except OSError as exc:
            term.warn("lane rotate", exc)
            return ""

        if not next_lane or next_lane == lane:
            return ""

        self.lane = next_lane
        self.switched = _now()
        self.history.append((self.switched, next_lane))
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
            # The provider's own wording is copied into the record, so a
            # smart quote must not throw the whole refusal away.
            return Path(handled).read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            term.warn("signal read", exc)
            return None
        finally:
            with suppress(OSError):
                os.unlink(handled)

    def _records(self, path: str) -> list[dict]:
        """Move a signal aside and return every record it holds.

        One refusal per line: a chat that spawns thirty agents replies with
        thirty refusals at once, and a file that holds a single record drops
        all but the last one written.
        """
        text = self._take(path)

        if not text:
            return []

        found = []

        for line in text.splitlines():
            data = _json_object(line)

            if data:
                found.append(data)

        return found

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
        self._clear_walls()
        self.hits.clear()
        self.moved.clear()
        self.struck = 0
        self.refused.clear()
        self.switched = 0

    def _lift_signal(self) -> None:
        """Release a wall after the user accepted the rescue."""
        if self._take(self.signals.lift) is not None:
            self._lift()

    def _lift(self) -> None:
        """Let a rescued chat rotate again without forgetting lane spends."""
        self.walls.clear()
        self.refused.clear()
        self.struck = 0
        self.hits.clear()
        self.moved.clear()
        # Requests that left before the click belong to the wave the wall
        # stopped; only a retry dispatched after it may rotate again.
        self.switched = _now()

        # The wall held every chat, so the hold comes off with the wall: the
        # fresh session would otherwise start stopped and never send a turn.
        self.halted.clear()

        if self.signals.halt:
            with suppress(OSError):
                os.unlink(self.signals.halt)

    def _mark(self, session: str) -> None:
        """Record the walled session so its own retries stop."""
        if not self.signals.halt or not session or session in self.halted:
            return

        self.halted.append(session)
        self.halted = self.halted[-settings.RESCUE_SEEN :]

        try:
            store.write_json(
                self.signals.halt,
                {"all": True, "sessions": self.halted},
            )
        except OSError as exc:
            term.warn("wall halt", exc)

    def _clear_walls(self) -> None:
        """Forget every walled chat and lift their retry stop."""
        self.walls.clear()
        self.halted.clear()

        if not self.signals.halt:
            return

        with suppress(OSError):
            os.unlink(self.signals.halt)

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
        """Act on the switch requests left by the OpenCode plugin."""
        for data in self._records(self.signals.switch):
            self._refusal(data)

    def _refusal(self, data: dict) -> None:
        """Book one refusal report against the lane that carried it."""
        session = str(data.get("sessionID") or "")
        mid = str(data.get("messageID") or "")
        at = _millis(data.get("at"))

        # A retry can land after the lane already moved; charge it to the
        # lane that was live when it failed, never to the fresh one.
        lane = self._lane_at(at) if at else self.lane
        hint = _Refusal(
            mid,
            _seconds(data.get("retryAfterMs")),
            str(data.get("message") or ""),
            at,
            bool(data.get("retry")),
        )

        self._hit(lane, session, hint)

    def _due(self) -> None:
        """Run whichever timer expired: cooldown, soft move, or day cap."""
        now = time.monotonic()

        # A latched wall holds every timer: a soft or pending move would burn
        # a fresh lane on a chat the provider has already refused.
        if self.walls:
            return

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

        if lane == self.lane:
            self.gates = 0
