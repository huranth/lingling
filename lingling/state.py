"""Per-day lane bookkeeping: spent lanes, request counts, last lane."""

import threading
from datetime import UTC, datetime
from pathlib import Path

from . import settings, store

NAME = settings.STATE_NAME
LOCK = threading.RLock()


def path(folder: str | Path) -> Path:
    """Where the state file lives for this data folder."""
    return Path(folder) / NAME


def today() -> str:
    """Return the current UTC date, the reset boundary for quotas."""
    return datetime.now(UTC).date().isoformat()


def blank() -> dict:
    """Return a fresh day: nothing spent, counted, or remembered."""
    return {"reset": today(), "spent": [], "served": {}, "last": None}


def load(folder: str | Path) -> dict:
    """Read state, rolling over when the stored day is not today."""
    with LOCK:
        data = store.read_json(path(folder), {})

        if data.get("reset") != today():
            data = blank()

        if not isinstance(data.get("spent"), list):
            data["spent"] = []
        if not isinstance(data.get("served"), dict):
            data["served"] = {}

        return data


def save(folder: str | Path, data: dict) -> None:
    """Write state atomically; callers hold LOCK."""
    with LOCK:
        store.write_json(path(folder), data)


def spend(folder: str | Path, lane: str) -> None:
    """Mark a lane spent for the rest of the UTC day."""
    with LOCK:
        data = load(folder)
        spent = data["spent"]

        if lane not in spent:
            spent.append(lane)

        save(folder, data)


def count(folder: str | Path, lane: str) -> int:
    """Add one served request to a lane and return its new count."""
    with LOCK:
        data = load(folder)
        served = data["served"]
        served[lane] = int(served.get(lane, 0)) + 1
        save(folder, data)
        return served[lane]


def remember(folder: str | Path, lane: str) -> None:
    """Remember the lane in use, so the next launch starts after it."""
    with LOCK:
        data = load(folder)
        data["last"] = lane
        save(folder, data)


def clear(folder: str | Path) -> None:
    """Forget every spent lane and count for today."""
    with LOCK:
        save(folder, blank())
