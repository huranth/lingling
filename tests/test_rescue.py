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

    def refusals(self, item, session, prefix, count=None):
        """Feed quick limits on the successive fresh lanes."""
        total = settings.WATCH_WALL if count is None else count

        for index in range(total):
            item.limit_now(prefix + str(index + 2), session)
            item.watcher.poll()

    def aged_refusals(self, item, session, prefix):
        """Feed refusals with a minute between the first and the last."""
        self.refusals(item, session, prefix, settings.WATCH_WALL - 1)
        item.watcher.streak_at -= settings.WATCH_WALL_SPAN + 1
        self.refusals(item, session, prefix + "late-", 1)

    def lane_run(self, lane):
        """Lane names after one refused lane and a full wall."""
        return [lane] + [
            lane + "n" * step for step in range(1, settings.WATCH_WALL + 1)
        ]

    def walled_child(self):
        """Build a child chat whose fresh lanes kept refusing."""
        item, _ = self.child("a607")
        self.aged_refusals(item, "s-child", "child-429-")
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

    def test_success_after_a_limit_clears_the_check(self):
        """A served request on the new lane proves the limit was not a wall."""
        item = self.limited("a600")
        now = int(time.time() * settings.MS_SECOND)
        item.row("ok-2", "s-one", now, item.success(now, {"input": 1000}))
        item.watcher.poll()

        self.assertEqual(item.watcher.probe, "")
        self.assertEqual(item.watcher.strikes, 0)

        item.limit_now("one-429-2", "s-one")
        item.watcher.poll()

        self.assertNotIn("wall", item.events)
        self.assertFalse(Path(item.signals.recover).exists())
        self.assertEqual(item.rotated, ["a600", "a600n"])
        self.assertEqual(item.watcher.strikes, 0)

    def test_repeated_limit_offers_a_rescue(self):
        """Fresh lanes that keep refusing are a wall and offer help."""
        item = self.big()
        self.aged_refusals(item, "s-big", "big-429-")
        offer = item.offer()
        moved = self.lane_run("a600")

        self.assertEqual(item.events.count("wall"), 1)
        self.assertEqual(offer["sessionID"], "s-big")
        self.assertEqual(offer["messageID"], "big-429-late-2")
        self.assertEqual(offer["error"], "Free usage limit reached.")
        self.assertEqual(offer["size"], 150000)
        self.assertNotIn("transcript", offer)
        self.assertEqual(item.rotated, moved)
        self.assertEqual(
            item.watcher.lane, "a600" + "n" * (settings.WATCH_WALL + 1)
        )
        self.assertEqual(item.spent, moved)

    def test_child_wall_uses_the_root_session(self):
        """A wall after a lane change is offered against the root chat."""
        item = self.walled_child()
        offer = item.offer()
        moved = self.lane_run("a607")

        self.assertEqual(offer["sessionID"], "s-root")
        self.assertEqual(offer["size"], 150000)
        self.assertEqual(item.rotated, moved)
        self.assertEqual(item.spent, moved)

    def test_one_offer_per_session(self):
        """A further wall in the same root does not offer again."""
        item = self.walled_child()
        first = item.offer()
        item.limit_now("child-429-late", "s-child")
        item.watcher.poll()

        self.assertEqual(item.offer()["messageID"], first["messageID"])
        self.assertEqual(item.events.count("wall"), 1)

    def test_late_limit_after_service_is_not_a_wall(self):
        """A limit minutes into a fresh lane is that lane's own quota."""
        item = self.big()
        item.watcher.probed_at -= settings.WATCH_PROBE + 1
        item.limit_now("big-429-2", "s-big")
        item.watcher.poll()

        self.assertNotIn("wall", item.events)
        self.assertFalse(Path(item.signals.recover).exists())
        self.assertEqual(item.watcher.strikes, 0)
        self.assertEqual(item.watcher.probe, "a600nn")

    def test_only_a_fresh_completion_drops_a_refusal(self):
        """A completion undoes a refusal only when it began on that lane."""
        item = self.big()
        self.refusals(item, "s-big", "big-429-", 1)
        lane = next(iter(item.watcher.struck))
        since = item.watcher._lane_since(lane)
        old = {"finish": "stop", "time": {"created": since - 1}}
        new = {"finish": "stop", "time": {"created": since}}

        item.watcher._done(lane, old)
        self.assertEqual(item.watcher.strikes, 1)

        item.watcher._done(lane, new)
        self.assertEqual(item.watcher.strikes, 0)
        self.assertEqual(item.watcher.struck, {})

    def test_quick_refusals_are_not_a_wall(self):
        """Refusals bunched into a few seconds are not a wall."""
        item = self.big()
        self.refusals(item, "s-big", "big-429-")

        self.assertNotIn("wall", item.events)
        self.assertFalse(Path(item.signals.recover).exists())
        self.assertEqual(item.watcher.strikes, settings.WATCH_WALL)

    def test_old_lane_success_does_not_reset_refusals(self):
        """A completion from a lane we left says nothing about the new one."""
        item = self.big()
        self.refusals(item, "s-big", "big-429-", 1)
        now = int(time.time() * settings.MS_SECOND)
        item.row("old-ok", "s-big", now - 5000, item.success(now - 5000, {}))
        item.watcher.poll()

        self.assertEqual(item.watcher.strikes, 1)
        self.assertEqual(item.watcher.probe, "a600nn")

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
        """Signals that keep coming after the moves are a wall."""
        item = self.signal_harness()

        for index in range(settings.WATCH_WALL + 1):
            # The wall needs a refusal streak that outlives the span.
            if index == 2:
                item.watcher.streak_at -= settings.WATCH_WALL_SPAN + 1

            self.signal(item, "s-sig")
            item.watcher.poll()

        offer = item.offer()
        moved = self.lane_run("a605")

        self.assertIn("wall", item.events)
        self.assertEqual(offer["sessionID"], "s-sig")
        self.assertEqual(offer["size"], 150000)
        self.assertEqual(item.rotated, moved)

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
        item.watcher.strikes = 2
        item.watcher.struck = {"a608n": 1.0}
        item.watcher.streak_at = 1.0
        item.watcher.hits.add("old-429")
        Path(item.signals.reset).write_text("{}", encoding="ascii")
        item.watcher.poll()

        self.assertEqual(item.resets, [True])
        self.assertEqual(item.watcher.served, {})
        self.assertEqual(item.watcher.walls, {})
        self.assertFalse(item.watcher.hits)
        self.assertEqual(item.watcher.probe, "")
        self.assertEqual(item.watcher.strikes, 0)
        self.assertEqual(item.watcher.struck, {})
        self.assertEqual(item.watcher.streak_at, 0.0)
        self.assertIsNone(item.watcher.soft)
        self.assertFalse(Path(item.signals.reset).exists())
