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
    """Offer a rescue when a lane is walled and move on."""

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

    def rescued(self, item, lane):
        """Assert a wall moved the lane and started a rescue."""
        self.assertIn("wall", item.events)
        self.assertTrue(Path(item.signals.recover).is_file())
        self.assertEqual(item.rotated, [lane])
        self.assertEqual(item.spent, [lane])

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

    def test_wall_offers_a_rescue(self):
        """A walled root session gets one rescue offer and a fresh lane."""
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
        offer = item.offer()

        self.assertIn("wall", item.events)
        self.assertTrue(Path(item.signals.recover).is_file())
        self.assertEqual(offer["sessionID"], "s-big")
        self.assertEqual(offer["error"], "Free usage limit reached.")
        self.assertNotIn("transcript", offer)
        self.assertEqual(item.rotated, ["a600"])
        self.assertEqual(item.watcher.lane, "a600n")
        self.assertEqual(item.spent, ["a600"])
        self.assertEqual(item.watcher.until, 0)

    def test_child_wall_uses_the_root_session(self):
        """A subagent wall is offered against the root chat."""
        item, _ = self.child("a607")
        offer = item.offer()

        self.assertEqual(offer["sessionID"], "s-root")
        self.assertEqual(offer["size"], 150000)
        self.assertEqual(item.rotated, ["a607"])
        self.assertEqual(item.spent, ["a607"])

    def test_one_offer_per_session(self):
        """A second wall in the same root does not offer again."""
        item, now = self.child("a607")
        item.row("child-2", "s-child", now + 20, item.limited(now + 20))
        item.watcher.poll()

        self.assertEqual(item.offer()["messageID"], "child-429")
        self.assertEqual(item.events.count("wall"), 1)

    def test_free_wall_starts_a_rescue(self):
        """A walled session with no history still rotates and spends."""
        now = int(time.time() * settings.MS_SECOND)
        item = self.harness("a601")
        item.row("q-429", "s-q", now, item.limited(now))
        item.watcher.poll()

        self.rescued(item, "a601")
        self.assertEqual(item.watcher.until, 0)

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

    def test_used_lane_moves_on_a_wall(self):
        """One wall is enough to move a lane that already served traffic."""
        now = int(time.time() * settings.MS_SECOND)
        item = self.harness("a604", served={"a604": 100})
        item.row("wall-429", "s-wall", now, item.limited(now))
        item.watcher.poll()
        item.watcher.poll()

        self.assertEqual(item.spent, ["a604"])
        self.assertEqual(item.rotated, ["a604"])

    def test_signal_starts_a_rescue(self):
        """A plugin signal carries the session, size, and wall reason."""
        item = self.harness(
            "a605",
            served={"a605": 1},
            tokens={"s-sig": 150000},
        )
        self.signal(item, "s-sig")
        item.watcher.poll()

        self.rescued(item, "a605")
        self.assertEqual(item.offer()["size"], 150000)

    def test_free_signal_does_not_wait(self):
        """A signal from a session with no history rotates immediately."""
        item = self.harness("a606")
        self.signal(item, "s-q2")
        item.watcher.poll()

        self.rescued(item, "a606")
        self.assertEqual(item.watcher.until, 0)

    def test_reset_clears_counters(self):
        """A reset request clears counters, windows, and the signal file."""
        item = self.harness("a608", served={"a608": 50})
        Path(item.signals.reset).write_text("{}", encoding="ascii")
        item.watcher.poll()

        self.assertEqual(item.resets, [True])
        self.assertEqual(item.watcher.served, {})
        self.assertEqual(item.watcher.walls, {})
        self.assertIsNone(item.watcher.soft)
        self.assertFalse(Path(item.signals.reset).exists())
