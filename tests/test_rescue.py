"""Wall detection, rescue offers, and lane movement."""

import json
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

from lingling import settings
from lingling.watch import Actions, Signals, Watcher


class Harness:
    """A temporary OpenCode database wired to a watcher."""

    def __init__(self, lane, served=None, tokens=None):
        """Create the schema, record events, and build the watcher."""
        self.temp = tempfile.TemporaryDirectory(prefix="lingling-rescue-")
        self.root = self.temp.name
        db = Path(self.root).joinpath(*settings.OPENCODE_DB)
        db.parent.mkdir(parents=True)
        self.con = sqlite3.connect(db)
        self.con.execute(
            "create table session_message (id text primary key, "
            "session_id text, type text, time_created integer, "
            "time_updated integer, data text)"
        )
        self.con.execute(
            "create table session_v2 (id text primary key, parent_id text)"
        )
        self.con.commit()
        self.events = []
        self.rotated = []
        self.spent = []
        self.resets = []
        root = Path(self.root)
        self.signals = Signals(
            switch=str(root / settings.SWITCH_NAME),
            recover=str(root / settings.RECOVER_NAME),
            reset=str(root / settings.RESET_NAME),
        )
        actions = Actions(
            emit=self._emit,
            rotate=self._rotate,
            spend=self._spend,
            reset=self._reset,
            signals=self.signals,
        )
        self.watcher = Watcher(self.root, lane, actions, served)
        self.watcher.tokens.update(tokens or {})
        self.watcher.since = 0
        self.watcher.updated = 0

    def _emit(self, kind, **fields):
        """Record one watcher event."""
        self.events.append(kind)

    def _rotate(self, old):
        """Record a rotation and return a fake next lane."""
        self.rotated.append(old)
        return old + "n"

    def _spend(self, old):
        """Record a spent lane."""
        self.spent.append(old)

    def _reset(self):
        """Record a reset request."""
        self.resets.append(True)

    def row(self, mid, session, created, data):
        """Insert one assistant message."""
        self.con.execute(
            "insert into session_message "
            "(id, session_id, type, time_created, time_updated, data) "
            "values (?, ?, 'assistant', ?, ?, ?)",
            (mid, session, created, created + 1, json.dumps(data)),
        )
        self.con.commit()

    def success(self, created, tokens):
        """Return a successful assistant message."""
        return {
            "model": {"id": "m", "providerID": "p"},
            "time": {"created": created, "completed": created + 100},
            "finish": "stop",
            "content": [{"type": "text", "text": "ok"}],
            "tokens": tokens,
        }

    def limited(self, created, wait=32201000):
        """Return a free-limit assistant message."""
        return {
            "model": {"id": "m", "providerID": "p"},
            "time": {"created": created, "completed": created + 100},
            "finish": "error",
            "error": {
                "type": settings.FREE_LIMIT,
                "retryAfterMs": wait,
                "message": "Free usage limit reached.",
            },
        }

    def limit_now(self, mid, session):
        """Insert a free-limit message that lands on the live lane."""
        at = int(time.time() * settings.MS_SECOND)
        self.row(mid, session, at, self.limited(at))

    def offer(self):
        """Read the rescue offer the watcher wrote."""
        return json.loads(
            Path(self.signals.recover).read_text(encoding="utf-8")
        )

    def close(self):
        """Release the database and the folder."""
        self.con.close()
        self.temp.cleanup()


class RescueTest(unittest.TestCase):
    """Move on a free limit, and rescue only when a wall survives."""

    def harness(self, lane, served=None, tokens=None):
        """Build a harness that is cleaned up after the test."""
        item = Harness(lane, served, tokens)
        self.addCleanup(item.close)
        return item

    def child(self, lane):
        """Build a root chat with one completed assistant and one child."""
        now = int(time.time() * settings.MS_SECOND)
        item = self.harness(lane)
        item.con.execute(
            "insert into session_v2 (id, parent_id) values ('s-root', null)"
        )
        item.con.execute(
            "insert into session_v2 (id, parent_id) "
            "values ('s-child', 's-root')"
        )
        item.con.commit()
        item.row(
            "root-done",
            "s-root",
            now,
            item.success(now, {"input": 50000, "cache": {"read": 100000}}),
        )
        item.row("child-429", "s-child", now + 10, item.limited(now + 10))
        item.watcher.poll()
        return item, now

    def walled_child(self):
        """Build a child chat walled on the lane after its first limit."""
        item, _ = self.child("a607")
        item.limit_now("child-429-2", "s-child")
        item.watcher.poll()
        return item

    def signal(self, item, session):
        """Write a plugin switch signal for one session."""
        Path(item.signals.switch).write_text(
            json.dumps(
                {
                    "retryAfterMs": 32201000,
                    "sessionID": session,
                    "message": "Free usage limit reached.",
                }
            ),
            encoding="ascii",
        )

    def capped(self, lane, served, label):
        """Run one successful message at a given served count."""
        now = int(time.time() * settings.MS_SECOND)
        item = self.harness(lane, served={lane: served})
        item.row(label, "s-" + label, now, item.success(now, {"input": 1000}))
        item.watcher.poll()
        return item

    def limited(self, lane, served=None):
        """Build a harness whose only message hit the free limit."""
        now = int(time.time() * settings.MS_SECOND)
        item = self.harness(lane, served=served)
        item.row("one-429", "s-one", now, item.limited(now))
        item.watcher.poll()
        return item

    def moved(self, item, lane):
        """Assert one limit moved the lane without offering a rescue."""
        self.assertIn("limit", item.events)
        self.assertNotIn("wall", item.events)
        self.assertFalse(Path(item.signals.recover).exists())
        self.assertEqual(item.rotated, [lane])
        self.assertEqual(item.spent, [lane])
        self.assertEqual(item.watcher.lane, lane + "n")
        self.assertEqual(item.watcher.until, 0)

    def no_wall(self, item):
        """Assert no rescue was offered."""
        self.assertNotIn("wall", item.events)
        self.assertFalse(Path(item.signals.recover).exists())

    def stopped(self, item, lane):
        """Assert the wall kept one fresh lane and moved only once."""
        self.assertEqual(item.rotated, [lane])
        self.assertEqual(item.spent, [lane])
        self.assertEqual(item.watcher.lane, lane + "n")

    def walled(self, item, session, mid, size=150000):
        """Assert one wall and its rescue offer."""
        offer = item.offer()

        self.assertEqual(item.events.count("wall"), 1)
        self.assertEqual(offer["sessionID"], session)
        self.assertEqual(offer["messageID"], mid)
        self.assertEqual(offer["error"], "Free usage limit reached.")
        self.assertEqual(offer["size"], size)
        self.assertNotIn("transcript", offer)

    def serve(self, item, mid, session, tokens=None):
        """Insert one completed assistant message and poll."""
        now = int(time.time() * settings.MS_SECOND)
        item.row(mid, session, now, item.success(now, tokens or {}))
        item.watcher.poll()

    def big(self):
        """Build a chat with one big success, then one free limit on it."""
        now = int(time.time() * settings.MS_SECOND)
        item = self.harness("a600")
        item.row(
            "big-ok",
            "s-big",
            now,
            item.success(now, {"input": 50000, "cache": {"read": 100000}}),
        )
        item.watcher.poll()
        item.row("big-429", "s-big", now + 10, item.limited(now + 10))
        item.watcher.poll()
        return item

    def signal_harness(self):
        """Build a used lane with a known session size for signal tests."""
        return self.harness(
            "a605",
            served={"a605": 1},
            tokens={"s-sig": 150000},
        )

    def test_limit_moves_without_a_rescue(self):
        """One free limit spends the lane and moves, but is not a wall."""
        self.moved(self.limited("a600"), "a600")

    def test_limit_after_one_rotation_offers_a_rescue(self):
        """A limit on the lane we just moved to walls the session there."""
        item = self.big()
        now = int(time.time() * settings.MS_SECOND)

        # A late completion from the old lane must not hide the refusal.
        item.row("old-ok", "s-big", now - 5000, item.success(now - 5000, {}))
        item.watcher.poll()
        item.limit_now("big-429-2", "s-big")
        item.watcher.poll()

        self.walled(item, "s-big", "big-429-2")
        self.stopped(item, "a600")

    def test_child_wall_uses_the_root_session(self):
        """A wall after a lane change is offered against the root chat."""
        item = self.walled_child()

        self.walled(item, "s-root", "child-429-2")
        self.stopped(item, "a607")

    def test_one_offer_per_session(self):
        """A further wall in the same root does not offer again."""
        item = self.walled_child()
        first = item.offer()
        item.limit_now("child-429-late", "s-child")
        item.watcher.poll()

        self.assertEqual(item.offer()["messageID"], first["messageID"])
        self.assertEqual(item.events.count("wall"), 1)
        self.stopped(item, "a607")

    def test_walled_lane_stops_rotating(self):
        """A poisoned session stays put even after the probe window passes."""
        item = self.big()
        item.limit_now("big-429-2", "s-big")
        item.watcher.poll()

        self.walled(item, "s-big", "big-429-2")
        self.stopped(item, "a600")

        # The dialog is still open; a later limit must not burn another lane.
        item.watcher.probed_at -= settings.WATCH_PROBE + 1
        item.limit_now("big-429-3", "s-big")
        item.watcher.poll()

        self.assertEqual(item.events.count("wall"), 1)
        self.stopped(item, "a600")
        self.assertEqual(item.watcher.lane, "a600n")

    def test_late_limit_after_service_is_not_a_wall(self):
        """A limit minutes into a fresh lane is that lane's own quota."""
        item = self.big()
        item.watcher.probed_at -= settings.WATCH_PROBE + 1
        item.limit_now("big-429-2", "s-big")
        item.watcher.poll()

        self.no_wall(item)
        self.assertEqual(item.rotated, ["a600", "a600n"])
        self.assertEqual(item.watcher.lane, "a600nn")
        self.assertEqual(item.watcher.probe, "a600nn")

    def test_served_probe_is_not_a_wall(self):
        """A completion on the new lane proves it works, so no rescue."""
        item = self.big()
        self.serve(item, "ok-2", "s-big", {"input": 1000})

        self.assertEqual(item.watcher.probe, "")

        item.limit_now("big-429-2", "s-big")
        item.watcher.poll()

        self.no_wall(item)
        self.assertEqual(item.rotated, ["a600", "a600n"])
        self.assertEqual(item.watcher.lane, "a600nn")

    def test_soft_cap_moves_without_spending(self):
        """Reaching the soft cap moves lanes but keeps the old one."""
        item = self.capped("a602", 99, "soft-ok")

        self.assertEqual(item.rotated, ["a602"])
        self.assertEqual(item.spent, [])

    def test_day_cap_retires_the_lane(self):
        """Reaching the day cap spends the lane and moves."""
        item = self.capped("a603", 199, "day-ok")

        self.assertEqual(item.spent, ["a603"])
        self.assertEqual(item.rotated, ["a603"])

    def test_used_lane_moves_on_a_limit(self):
        """One limit is enough to move a lane that already served traffic."""
        item = self.limited("a604", served={"a604": 100})

        self.moved(item, "a604")

    def test_signal_moves_without_a_rescue(self):
        """A plugin signal moves the lane before any rescue is offered."""
        item = self.signal_harness()
        self.signal(item, "s-sig")
        item.watcher.poll()

        self.moved(item, "a605")

    def test_repeated_signal_offers_a_rescue(self):
        """A signal on the lane we just moved to walls the session there."""
        item = self.signal_harness()

        for _ in range(2):
            self.signal(item, "s-sig")
            item.watcher.poll()

        self.walled(item, "s-sig", "")
        self.stopped(item, "a605")

    def test_free_signal_does_not_wait(self):
        """A signal from a session with no history moves immediately."""
        item = self.harness("a606")
        self.signal(item, "s-q2")
        item.watcher.poll()

        self.moved(item, "a606")

    def test_reset_clears_counters(self):
        """A reset request clears counters, windows, and the signal file."""
        item = self.harness("a608", served={"a608": 50})
        item.watcher.probe = "a608n"
        item.watcher.hits.add("old-429")
        Path(item.signals.reset).write_text("{}", encoding="ascii")
        item.watcher.poll()

        self.assertEqual(item.resets, [True])
        self.assertEqual(item.watcher.served, {})
        self.assertEqual(item.watcher.walls, {})
        self.assertFalse(item.watcher.hits)
        self.assertEqual(item.watcher.probe, "")
        self.assertIsNone(item.watcher.soft)
        self.assertFalse(Path(item.signals.reset).exists())
