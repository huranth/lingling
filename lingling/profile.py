"""Read, validate, and store one WireGuard tunnel profile."""

import ipaddress
import os
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path

from . import settings, store
from .pool import lane_count

SERVICE = settings.SERVICE
CONFIG = settings.CONFIG_NAME
PROFILE = settings.PROFILE_NAME

# WireGuard keys Lingling keeps; every other uploaded setting is dropped.
KEYS = {
    ("interface", "privatekey"): "PrivateKey",
    ("interface", "address"): "Address",
    ("interface", "dns"): "DNS",
    ("interface", "mtu"): "MTU",
    ("interface", "listenport"): "ListenPort",
    ("interface", "table"): "Table",
    ("interface", "preup"): "PreUp",
    ("interface", "postup"): "PostUp",
    ("interface", "predown"): "PreDown",
    ("interface", "postdown"): "PostDown",
    ("peer", "publickey"): "PublicKey",
    ("peer", "presharedkey"): "PresharedKey",
    ("peer", "allowedips"): "AllowedIPs",
    ("peer", "endpoint"): "Endpoint",
    ("peer", "persistentkeepalive"): "PersistentKeepalive",
}

REQUIRED = (
    ("PrivateKey", "interface", "privatekey"),
    ("Address", "interface", "address"),
    ("PublicKey", "peer", "publickey"),
    ("Endpoint", "peer", "endpoint"),
    ("AllowedIPs", "peer", "allowedips"),
)


def config_path(folder: str | Path) -> Path:
    """Path of the WireGuard config kept inside the data folder."""
    return Path(folder) / CONFIG


def profile_path(folder: str | Path) -> Path:
    """Path of the JSON profile describing the saved tunnel."""
    return Path(folder) / PROFILE


def _pairs(text: str):
    """Yield (section, lowercase key, value) from a WireGuard config."""
    section = ""

    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()

        if not line:
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip().lower()
            continue
        if "=" not in line:
            continue

        key, value = line.split("=", 1)
        yield section, key.strip().lower(), value.strip().strip('"')


def _lines(text: str) -> dict[tuple[str, str], str]:
    """Collapse a config into a lookup; the last value wins."""
    return {(section, key): value for section, key, value in _pairs(text)}


def clean(text: str) -> str:
    """Keep only known WireGuard keys, Interface first then Peer."""
    buckets: dict[str, list[tuple[str, str]]] = {}

    for section, key, value in _pairs(text):
        name = KEYS.get((section, key))

        if name and value:
            buckets.setdefault(section, []).append((name, value))

    if not buckets:
        raise ValueError("no WireGuard settings found")

    out = []

    for section, title in (("interface", "Interface"), ("peer", "Peer")):
        rows = buckets.get(section, [])

        if not rows:
            continue

        out.append("[" + title + "]")
        out.extend(name + " = " + value for name, value in rows)

    return "\n".join(out) + "\n"


def _check_bounds(version: int, prefixlen: int, label: str) -> None:
    """Reject anything that is not an IPv6 address within a lane."""
    if version != 6:
        raise ValueError(f"{label} must be IPv6")
    if prefixlen > settings.LANE_BITS:
        raise ValueError(f"{label} must be /{settings.LANE_BITS} or larger")


def _port(text: str) -> int:
    """Parse an endpoint port and reject values outside 1-65535."""
    if not text.isdigit():
        raise ValueError("Endpoint must be host:port")

    port = int(text)

    if not 1 <= port <= 65535:
        raise ValueError("Endpoint port must be 1-65535")

    return port


def parse(text: str) -> dict[str, str]:
    """Validate a pasted config and return the address and endpoint."""
    values = _lines(text)
    found = {
        name: values.get((section, key), "") for name, section, key in REQUIRED
    }
    missing = [name for name, value in found.items() if not value]

    if missing:
        raise ValueError("missing " + ", ".join(missing))

    address = found["Address"].split(",", 1)[0].strip()
    iface = ipaddress.ip_interface(address)
    _check_bounds(iface.version, iface.network.prefixlen, "Address")

    endpoint = found["Endpoint"]
    host, _, port = endpoint.rpartition(":")

    if not host:
        raise ValueError("Endpoint must be host:port")

    _port(port)

    return {"address": address, "endpoint": endpoint}


def prefix_network(prefix: object) -> str:
    """Normalize a routed prefix and enforce the lane and count limits."""
    net = ipaddress.ip_network(str(prefix).strip(), strict=False)
    _check_bounds(net.version, net.prefixlen, "prefix")

    if lane_count(net) > settings.MAX_LANES:
        raise ValueError("prefix is too large")

    return str(net)


def save(folder: str | Path, text: str, prefix: str) -> None:
    """Write the cleaned config and profile, leaving neither on failure."""
    prefix = prefix_network(prefix)
    values = _lines(text)
    address = values.get(("interface", "address"), "").split(",", 1)[0].strip()

    if not address:
        raise ValueError("missing Address")

    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    conf = config_path(folder)
    store.write_text(conf, clean(text))

    with suppress(OSError):
        os.chmod(conf, settings.PRIVATE_MODE)

    data = {
        "prefix": prefix,
        "service": SERVICE,
        "address": address,
        "endpoint": values.get(("peer", "endpoint"), ""),
        "created": datetime.now(UTC).isoformat(timespec="seconds"),
    }

    try:
        store.write_json(profile_path(folder), data)
    except OSError:
        with suppress(OSError):
            conf.unlink()
        raise


def load(folder: str | Path) -> dict | None:
    """Return the saved profile, or None when it is missing or invalid."""
    data = store.read_json(profile_path(folder), None)

    if not isinstance(data, dict):
        return None
    if not config_path(folder).is_file():
        return None

    try:
        data["prefix"] = prefix_network(str(data.get("prefix") or ""))
    except ValueError:
        return None

    if not data.get("service"):
        return None

    return data


def complete(folder: str | Path) -> bool:
    """Check whether a usable profile is on disk."""
    return load(folder) is not None


def remove(folder: str | Path, config: bool = True) -> None:
    """Delete the profile and, unless told otherwise, its config."""
    paths = [profile_path(folder)]

    if config:
        paths.append(config_path(folder))

    for path in paths:
        with suppress(OSError):
            Path(path).unlink()
