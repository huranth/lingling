"""Wall detection, rescue offers, and lane movement."""

import json
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from typing import NamedTuple

from lingling import settings
from lingling.watch import Actions, Signals, Watcher, _Start

# The size a rescued chat reports; every wall assert uses the same one.
SIZE = 150000


class _Tell(NamedTuple):
    """What one plugin switch signal says."""

    mid: str = ""
    at: int | None = None
    retry: bool = False


NO_TELL = _Tell()
# ^ The default signal: no message id, now, not a retry.


class _Sent(NamedTuple):
    """One assistant message: which chat it belongs to and what it says."""

    mid: str
    session: str
    data: dict


class _Beat(NamedTuple):
    """One step of a retried refusal: when it started and how far in."""

    now: int
    step: int
    retry: bool = False


def now_ms():
    """Return the current time in milliseconds."""
    return int(time.time() * settings.MS_SECOND)


class Harness:
    """A temporary OpenCode database wired to a watcher."""

    def __init__(self, lane, served=None, tokens=None):
        """Create the schema, record events, and build the watcher."""
        self.temp = tempfile.TemporaryDirectory(prefix="lingling-rescue-")
        self.root = self.temp.name
        self.con = self._schema(Path(self.root))
        self.events = []
        self.rotated = []
        self.spent = []
        self.resets = []
        self.signals = self._signals(Path(self.root))
        start = _Start(lane, served)
        self.watcher = Watcher(self.root, start, self._actions())
        self.watcher.tokens.update(tokens or {})
        self.watcher.since = 0
        self.watcher.updated = 0

    def _schema(self, root):
        """Create the two OpenCode tables the watcher reads."""
        db = root.joinpath(*settings.OPENCODE_DB)
        db.parent.mkdir(parents=True)
        con = sqlite3.connect(db)
        con.execute(
            "create table session_message (id text primary key, "
            "session_id text, type text, time_created integer, "
            "time_updated integer, data text)"
        )
        con.execute(
            "create table session_v2 (id text primary key, parent_id text)"
        )
        con.commit()
        return con

    def _signals(self, root):
        """Point every signal the watcher watches at this temp folder."""
        return Signals(
            switch=str(root / settings.SWITCH_NAME),
            recover=str(root / settings.RECOVER_NAME),
            reset=str(root / settings.RESET_NAME),
            halt=str(root / settings.HALT_NAME),
            lift=str(root / settings.LIFT_NAME),
        )

    def _actions(self):
        """Wire the watcher to this harness's recorders."""
        return Actions(
            emit=self._emit,
            rotate=self._rotate,
            spend=self._spend,
            reset=self._reset,
            signals=self.signals,
        )

    def _emit(self, kind, **fields):
        """Record one watcher event."""
        self.events.append(kind)

    def _rotate(self, old):
        """Record a rotation and return a fake next lane."""
        self.rotated.append(old)
        return old + "n"

    def _spend(self, old):
        """Record a spent lane, once, like the real ledger."""
        if old not in self.spent:
            self.spent.append(old)

    def _reset(self):
        """Record a reset request."""
        self.resets.append(True)

    def row(self, mid, session, data):
        """Insert one assistant message at the time it carries."""
        created = data["time"]["created"]
        self.con.execute(
            "insert into session_message "
            "(id, session_id, type, time_created, time_updated, data) "
            "values (?, ?, 'assistant', ?, ?, ?)",
            (mid, session, created, created + 1, json.dumps(data)),
        )
        self.con.commit()

    def settle(self, mid, data, updated):
        """Rewrite a row the provider finished after the first read."""
        self.con.execute(
            "update session_message set time_updated = ?, data = ? "
            "where id = ?",
            (updated, json.dumps(data), mid),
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
        at = now_ms()
        self.row(mid, session, self.limited(at))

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

    def add_session(self, item, session, parent=None):
        """Add a chat row, optionally under a parent."""
        item.con.execute(
            "insert into session_v2 (id, parent_id) values (?, ?)",
            (session, parent),
        )
        item.con.commit()

    def child(self, lane):
        """Build a root chat with one completed assistant and one child."""
        now = now_ms()
        item = self.harness(lane)
        self.add_session(item, "s-root")
        self.add_session(item, "s-child", "s-root")
        item.row(
            "root-done",
            "s-root",
            item.success(now, {"input": 50000, "cache": {"read": 100000}}),
        )
        item.row("child-429", "s-child", item.limited(now + 10))
        item.watcher.poll()
        return item, now

    def wall_off(self, item, session, prefix):
        """Refuse lane after lane until the account-wide wall latches.

        The lane that served the chat only retires when it refuses: its
        allowance was spent, which says nothing about the account. Two lanes
        that carried nothing at all is what proves the prefix is out.
        """
        index = 2

        while "wall" not in item.events and index < 8:
            item.limit_now(f"{prefix}-{index}", session)
            item.watcher.poll()
            index += 1

        return item

    def walled_child(self):
        """Build a child chat that two lanes with nothing left refused."""
        item, _ = self.child("a607")
        return self.wall_off(item, "s-child", "child-429")

    def walled_root(self):
        """Build a root chat walled after two fresh lanes refused."""
        item = self.big()
        return self.wall_off(item, "s-big", "big-429")

    def signal(self, item, session, tell=NO_TELL):
        """Write a plugin switch signal for one session."""
        when = now_ms() if tell.at is None else tell.at
        Path(item.signals.switch).write_text(
            json.dumps(
                {
                    "at": when,
                    "retry": tell.retry,
                    "retryAfterMs": 32201000,
                    "sessionID": session,
                    "messageID": tell.mid,
                    "message": "Free usage limit reached.",
                }
            ),
            encoding="ascii",
        )

    def pending(self, created):
        """Return a dispatched request that has not answered yet."""
        return {
            "model": {"id": "m", "providerID": "p"},
            "time": {"created": created},
        }

    def capped(self, lane, served, label):
        """Run one successful message at a given served count."""
        now = now_ms()
        item = self.harness(lane, served={lane: served})
        item.row(label, "s-" + label, item.success(now, {"input": 1000}))
        item.watcher.poll()
        return item

    def limited(self, lane, served=None):
        """Build a harness whose only message hit the free limit."""
        now = now_ms()
        item = self.harness(lane, served=served)
        item.row("one-429", "s-one", item.limited(now))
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
        """Assert the wall retired three lanes and then stayed put."""
        self.assertEqual(item.rotated, [lane, lane + "n"])
        self.assertEqual(item.spent, [lane, lane + "n", lane + "nn"])
        self.assertEqual(item.watcher.lane, lane + "nn")

    def walled(self, item, session, mid):
        """Assert one wall and its rescue offer."""
        offer = item.offer()

        self.assertEqual(item.events.count("wall"), 1)
        self.assertEqual(offer["sessionID"], session)
        self.assertEqual(offer["messageID"], mid)
        self.assertEqual(offer["error"], "Free usage limit reached.")
        self.assertEqual(offer["size"], SIZE)
        self.assertNotIn("transcript", offer)

    def serve(self, item, sent: _Sent):
        """Insert one completed assistant message and poll."""
        item.row(sent.mid, sent.session, sent.data)
        item.watcher.poll()

    def big(self):
        """Build a chat with one big success, then one free limit on it."""
        now = now_ms()
        item = self.harness("a600")
        self.add_session(item, "s-big")
        item.row(
            "big-ok",
            "s-big",
            item.success(now, {"input": 50000, "cache": {"read": 100000}}),
        )
        item.watcher.poll()
        item.row("big-429", "s-big", item.limited(now + 10))
        item.watcher.poll()
        return item

    def signal_harness(self):
        """Build a used lane with a known session size for signal tests."""
        item = self.harness(
            "a605",
            served={"a605": 1},
            tokens={"s-sig": 150000},
        )
        self.add_session(item, "s-sig")
        return item

    def start_signal(self):
        """Build a used lane, write its first switch signal, and poll."""
        item = self.signal_harness()
        now = now_ms()
        self.signal(item, "s-sig", _Tell("m1", at=now))
        item.watcher.poll()
        return item, now

    def moved_lane(self):
        """Build a used lane and move it with one plugin signal."""
        item, now = self.start_signal()
        self.moved(item, "a605")
        return item, now

    def two_refusals(self, item, now, retry=False):
        """Send steps two and three, checking no wall is up after the first."""
        self.refuse(item, _Beat(now, 2, retry))
        self.no_wall(item)
        self.refuse(item, _Beat(now, 3, retry))

    def refuse(self, item, beat):
        """Send one retry signal for a step and read the watcher once."""
        at = beat.now + (beat.step - 1) * 4000
        tell = _Tell(f"m{beat.step}", at=at, retry=beat.retry)
        self.signal(item, "s-sig", tell)
        item.watcher.poll()

    def refusal_row(self, item, now, step):
        """Sign a refusal and add the late row that reports it, then poll."""
        sent = now + (step - 1) * 4000
        seen = now + (step - 1) * 2000
        mid = "sig-429" if step == 1 else f"sig-429-{step}"
        self.signal(item, "s-sig", _Tell(f"m{step}", at=sent))
        item.row(mid, "s-sig", item.limited(seen))
        item.watcher.poll()

    def retried_wall(self):
        """Drive three retried signals on one chat until the wall latches."""
        item, now = self.start_signal()
        self.refuse(item, _Beat(now, 2, retry=True))
        self.refuse(item, _Beat(now, 3, retry=True))
        self.assertEqual(item.events.count("wall"), 1)
        return item, now

    def send(self, item, name):
        """Write an empty signal file and poll the watcher."""
        Path(getattr(item.signals, name)).write_text("{}", encoding="ascii")
        item.watcher.poll()

    def cleared(self, item, name):
        """Write a signal file and assert every hold was cleared."""
        self.send(item, name)
        self.assertEqual(item.watcher.walls, {})
        self.assertEqual(item.watcher.halted, [])

    def failed_rotate(self, item, now, error):
        """Make rotation fail, then record a refusal on the live lane."""

        def broken(old):
            raise error

        item.watcher.rotate = broken
        item.row("one-429", "s-one", item.limited(now))
        item.watcher.poll()

    def wall_raised(self, item, lane="a605"):
        """Assert one wall was raised and retired two fresh lanes."""
        self.assertEqual(item.events.count("wall"), 1)
        self.assertEqual(item.rotated, [lane, lane + "n"])

    def retired_two(self, item, lane="a605"):
        """Assert one wall retired every lane it tried and stopped there."""
        self.wall_raised(item, lane)
        self.assertEqual(item.spent, [lane, lane + "n", lane + "nn"])
        self.assertEqual(item.watcher.lane, lane + "nn")

    def stayed(self, item, lane="a605"):
        """Assert no further lane moved and no wall was raised."""
        self.assertEqual(item.rotated, [lane])
        self.no_wall(item)

    def recovered(self, item):
        """Assert the rescue offer file exists."""
        self.assertTrue(Path(item.signals.recover).exists())

    def test_limit_moves_without_a_rescue(self):
        """One free limit spends the lane and moves, but is not a wall."""
        self.moved(self.limited("a600"), "a600")

    def test_limit_after_one_rotation_offers_a_rescue(self):
        """A limit on the lane we just moved to walls the session there."""
        item = self.big()
        now = now_ms()

        # A late completion from the old lane must not hide the refusal.
        item.row("old-ok", "s-big", item.success(now - 5000, {}))
        item.watcher.poll()
        self.wall_off(item, "s-big", "big-429")

        self.walled(item, "s-big", "big-429-3")
        self.stopped(item, "a600")

    def test_child_wall_rescues_the_chat(self):
        """A walled subagent walls the account, so the chat is rescued.

        Every subagent shares the provider account: a fresh lane that refuses
        a child refuses the chat too. Counting per session let a chat-spawning
        agent reset the count on each new child and drain the prefix.
        """
        item = self.walled_child()
        halt = Path(item.signals.halt)
        held = json.loads(halt.read_text(encoding="utf-8"))

        self.walled(item, "s-root", "child-429-3")
        self.assertTrue(held["all"])
        self.assertEqual(held["sessions"], ["s-child", "s-root"])

        self.add_session(item, "s-peer", "s-root")
        item.limit_now("peer-429", "s-peer")
        item.watcher.poll()

        self.stopped(item, "a607")
        self.assertEqual(item.events.count("wall"), 1)

    def test_churning_children_still_wall(self):
        """A new child per refusal cannot reset the lane count.

        The live database showed one chat spawning dozens of children, each
        refused on a fresh lane. Keyed by session, every child began at one
        refused lane, so the wall never armed and the prefix drained.
        """
        item = self.big()
        self.add_session(item, "s-kid1", "s-big")
        self.add_session(item, "s-kid2", "s-big")

        item.limit_now("kid1-429", "s-kid1")
        item.watcher.poll()
        item.limit_now("kid2-429", "s-kid2")
        item.watcher.poll()

        self.walled(item, "s-big", "kid2-429")
        self.stopped(item, "a600")
        self.assertEqual(item.events.count("wall"), 1)

    def test_root_wall_stops_its_own_retries(self):
        """A wall stops the traffic: the chat itself is held, not just kids."""
        item = self.walled_root()
        halt = Path(item.signals.halt)

        self.assertTrue(halt.exists())
        self.assertEqual(item.watcher.until, 0)
        self.assertEqual(item.watcher.gates, 0)

        self.cleared(item, "reset")

    def test_root_wall_quiets_its_children(self):
        """A walled chat stops its subagents from burning more lanes."""
        item = self.walled_root()
        self.add_session(item, "s-kid", "s-big")
        item.limit_now("kid-429", "s-kid")
        item.watcher.poll()

        self.assertNotIn("s-kid", item.watcher.walls)
        self.assertEqual(item.watcher.lane, "a600nn")
        self.assertEqual(item.events.count("wall"), 1)

    def test_new_chat_waits_for_the_lift(self):
        """Only the rescue's Continue releases a wall, not a new chat."""
        item = self.walled_root()
        self.add_session(item, "s-new")
        item.limit_now("new-429", "s-new")
        item.watcher.poll()

        self.assertEqual(item.events.count("wall"), 1)
        self.assertEqual(item.watcher.lane, "a600nn")
        self.assertEqual(item.rotated, ["a600", "a600n"])

    def test_a_lift_lets_the_rescue_rotate(self):
        """Accepting the rescue moves past the dead lane without a reset."""
        item = self.walled_child()
        self.cleared(item, "lift")
        self.assertFalse(Path(item.signals.halt).exists())

        item.limit_now("new-429", "s-new")
        item.watcher.poll()

        self.assertEqual(item.events.count("wall"), 1)
        self.assertEqual(item.rotated, ["a607", "a607n", "a607nn"])
        self.assertEqual(item.watcher.lane, "a607nnn")

    def test_one_offer_per_session(self):
        """A further wall in the same root does not offer again."""
        item = self.walled_root()
        first = item.offer()
        item.limit_now("big-429-late", "s-big")
        item.watcher.poll()

        self.assertEqual(item.offer()["messageID"], first["messageID"])
        self.assertEqual(item.events.count("wall"), 1)
        self.stopped(item, "a600")

    def test_walled_session_stops_rotating(self):
        """A walled chat stays put; a later refusal burns no lane."""
        item = self.walled_root()

        self.walled(item, "s-big", "big-429-3")
        self.stopped(item, "a600")

        # The dialog is still open; a later limit must not burn another lane.
        item.limit_now("big-429-4", "s-big")
        item.watcher.poll()

        self.assertEqual(item.events.count("wall"), 1)
        self.stopped(item, "a600")
        self.assertEqual(item.watcher.lane, "a600nn")

    def test_same_lane_refusals_never_wall(self):
        """Two refusals on one lane prove nothing about rotating."""
        item = self.limited("a600")
        now = now_ms()
        early = now - settings.SECONDS_MINUTE * settings.MS_SECOND

        item.row("one-429-b", "s-one", item.limited(early))
        item.row("one-429-c", "s-one", item.limited(early))
        item.watcher.poll()

        self.no_wall(item)
        self.assertEqual(item.rotated, ["a600"])
        self.assertEqual(item.watcher.lane, "a600n")

    def test_success_on_a_new_lane_clears_the_strikes(self):
        """A completion after the refusal proves the session can work again."""
        item = self.big()
        now = now_ms()

        made = item.success(now + 5000, {"input": 1000})
        self.serve(item, _Sent("ok-2", "s-big", made))
        item.limit_now("big-429-2", "s-big")
        item.watcher.poll()

        self.no_wall(item)
        self.assertEqual(item.rotated, ["a600", "a600n"])
        self.assertEqual(item.watcher.lane, "a600nn")

    def test_a_success_on_a_left_lane_keeps_the_proof(self):
        """A completion routed on the lane we left cannot erase the wall.

        The chat under test spawns children that keep working on the old lane
        while the live one is being refused.
        """
        item = self.walled_root()
        now = now_ms()

        # Routed on a600 before the switch, landing after it.
        item.watcher.lanes["kid-ok"] = "a600"
        item.row("kid-ok", "s-kid", item.success(now + 5000, {}))
        item.watcher.poll()

        self.assertEqual(item.events.count("wall"), 1)
        self.stopped(item, "a600")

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

    def test_a_fresh_refusal_retires_the_lane(self):
        """A lane refused while carrying nothing is never handed out again.

        The next launch picked the same address, so its first request was
        refused and the chat looked dead before it began.
        """
        item = self.harness("a600")
        now = now_ms()
        self.signal(item, "s-one", _Tell("m1", at=now))
        item.watcher.poll()

        self.no_wall(item)
        self.assertEqual(item.spent, ["a600"])

    def test_two_fresh_refusals_wall_the_session(self):
        """Two lanes that carried nothing refusing is the wall."""
        # The first lane already served this chat, so it only retires.
        item, now = self.start_signal()
        self.no_wall(item)

        # The retries run after the configured delay, so their refusals are
        # the ones that can come from the fresh lanes.
        self.two_refusals(item, now)

        self.retired_two(item)
        self.recovered(item)

    def test_a_row_after_the_signal_keeps_the_wall(self):
        """A row read after the signal moved the lane keeps the wall."""
        item = self.signal_harness()
        now = now_ms()

        # poll() reads the signal before the rows, so the refusal row for a
        # signalled limit always arrives on a lane the watcher already left.
        self.refusal_row(item, now, 1)
        self.refusal_row(item, now, 2)
        self.no_wall(item)
        self.refusal_row(item, now, 3)

        self.retired_two(item)

    def test_late_signal_stays_on_the_old_lane(self):
        """A retry that failed before the switch must not wall the new lane."""
        item, now = self.moved_lane()

        self.signal(item, "s-sig", _Tell("m2", at=now - settings.MS_SECOND))
        item.watcher.poll()

        self.stayed(item)

    def test_a_row_finished_after_the_first_read_counts_once(self):
        """A row changes when it finishes, so it is read again and booked once.

        A request is written before the provider answers, so the first read
        finds it unfinished. Counting that first look froze every slow reply
        as unfinished: no done, no served count, no credit for the lane.
        """
        item = self.harness("a600")
        now = now_ms()
        item.row("m1", "s-1", self.pending(now))
        item.watcher.poll()
        self.assertEqual(item.events.count("done"), 0)

        item.settle("m1", item.success(now, {}), now + 500)
        item.watcher.poll()
        item.watcher.poll()

        self.assertEqual(item.events.count("request"), 1)
        self.assertEqual(item.events.count("done"), 1)
        self.assertEqual(item.watcher.served.get("a600"), 1)

    def test_a_straggler_from_the_old_lane_never_walls(self):
        """A refusal of a request sent before the switch is not a wall.

        Thirty agents share one lane: the first refusal moves it, and every
        request already in flight comes back refused afterwards. Those
        answers describe the lane we left, not the one we moved to.
        """
        item = self.signal_harness()
        now = now_ms()
        old = now - 30000
        item.row("old-step", "s-sig", item.success(old, {}))
        item.watcher.poll()

        self.refuse(item, _Beat(now, 1))
        self.moved(item, "a605")

        self.signal(item, "s-sig", _Tell("m2", at=now + 10000))
        item.watcher.poll()

        self.stayed(item)

    def test_a_request_sent_on_the_fresh_lane_walls(self):
        """A step dispatched after the switch and refused proves the wall."""
        item, now = self.moved_lane()

        item.row("new-step", "s-sig", self.pending(now + 2000))
        item.watcher.poll()

        self.two_refusals(item, now)

        self.wall_raised(item)
        self.recovered(item)

    def test_a_retry_that_comes_back_refused_walls(self):
        """The retry leaves on the fresh lane; refused there is a wall."""
        item, now = self.moved_lane()

        self.two_refusals(item, now, retry=True)

        self.wall_raised(item)
        self.recovered(item)

    def test_a_failed_reload_is_not_a_wall(self):
        """A reload that dies is not proof the account is out.

        Rotating is a tunnel operation, and it times out: the live run hit
        that three times. Treating the failure as a wall stopped a prefix
        that was serving, so the lane is retired and the next refusal retries
        the move instead.
        """
        item = self.harness("a600")
        self.failed_rotate(item, now_ms(), OSError("netsh timed out"))

        self.no_wall(item)
        self.assertEqual(item.watcher.lane, "a600")
        self.assertEqual(item.spent, ["a600"])

    def test_a_dry_pool_walls_the_session(self):
        """Every lane spent is the account being out: one refusal ends it."""
        item = self.harness("a600", served={"a600": 100})
        self.failed_rotate(
            item,
            now_ms(),
            RuntimeError("every /64 is spent -- wait for tomorrow"),
        )

        self.assertEqual(item.events.count("wall"), 1)
        self.recovered(item)

    def test_a_wall_holds_every_chat(self):
        """The hold covers the account, so a brand new chat is stopped too."""
        item = self.walled_root()

        self.assertTrue(item.watcher._walled())
        self.assertEqual(
            json.loads(Path(item.signals.halt).read_text(encoding="utf-8"))[
                "all"
            ],
            True,
        )

    def test_a_signal_after_a_lift_rotates_again(self):
        """Continue hands the chat a new lane; its refusal is not a wall.

        The wall proves two lanes are dead. After the user accepts the rescue
        the count starts over, so the lane the chat holds gets the same chance
        instead of being written off by the proof that stopped the old one.
        """
        item, now = self.retried_wall()

        self.send(item, "lift")
        self.signal(item, "s-sig", _Tell("m4", at=now + 20000))
        item.watcher.poll()

        self.assertEqual(item.events.count("wall"), 1)
        self.assertEqual(item.rotated, ["a605", "a605n", "a605nn"])

    def test_a_refusal_from_before_the_lift_never_walls(self):
        """A request that left before Continue belongs to the walled wave.

        The plugin signal moves the lane, then the row for the same refusal is
        read a poll later, and the lift has already wiped the count. Without
        the dispatch guard that straggler re-enters the count and the first
        retry after Continue walls a lane that is serving fine.
        """
        item, now = self.retried_wall()

        self.send(item, "lift")
        stale = now - 5000
        item.row("m3", "s-sig", item.limited(stale))
        item.watcher.poll()

        self.assertEqual(item.rotated, ["a605", "a605n"])

        self.signal(item, "s-sig", _Tell("m4", at=now + 20000, retry=True))
        item.watcher.poll()

        self.assertEqual(item.events.count("wall"), 1)
        self.assertEqual(item.rotated, ["a605", "a605n", "a605nn"])

    def test_every_refusal_in_one_file_is_read(self):
        """Three records in one file are all read, not only the first."""
        item = self.signal_harness()
        now = now_ms()
        lines = [
            json.dumps(
                {
                    "at": now,
                    "retry": False,
                    "sessionID": "s-sig",
                    "messageID": "m" + str(index),
                    "message": "Free usage limit reached.",
                }
            )
            for index in range(3)
        ]
        Path(item.signals.switch).write_text(
            "\n".join(lines) + "\n", encoding="ascii"
        )
        item.watcher.poll()

        self.assertEqual(item.events.count("limit"), 1)
        self.assertEqual(item.rotated, ["a605"])

    def test_a_refusal_right_after_the_switch_stays_on_the_old_lane(self):
        """A report that lands inside the settle window is the same refusal.

        The live log showed one refusal on a658, a switch, then a wall on
        a659 half a second later - and a659 went on to serve twelve replies.
        """
        item, now = self.moved_lane()

        self.signal(item, "s-sig", _Tell("m2", at=now + 600))
        item.watcher.poll()

        self.stayed(item)
        self.assertEqual(item.watcher.lane, "a605n")

    def test_free_signal_does_not_wait(self):
        """A signal from a session with no history moves immediately."""
        item = self.harness("a606")
        self.signal(item, "s-q2")
        item.watcher.poll()

        self.moved(item, "a606")

    def test_reset_clears_counters(self):
        """A reset request clears counters, windows, and the signal file."""
        item = self.harness("a608", served={"a608": 50})
        item.watcher.moved.add("old-429")
        item.watcher.struck = 1
        item.watcher.hits.add("old-429")
        self.send(item, "reset")

        self.assertEqual(item.resets, [True])
        self.assertEqual(item.watcher.served, {})
        self.assertEqual(item.watcher.walls, {})
        self.assertFalse(item.watcher.hits)
        self.assertFalse(item.watcher.moved)
        self.assertFalse(item.watcher.struck)
        self.assertIsNone(item.watcher.soft)
        self.assertFalse(Path(item.signals.reset).exists())
