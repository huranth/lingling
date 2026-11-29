"""Split a routed prefix into one address per lane."""

import ipaddress

from . import settings


def lane_count(net) -> int:
    """How many /64 lanes fit in a network; callers check the prefix."""
    return 1 << (settings.LANE_BITS - net.prefixlen)


class Pool:
    """Every /64 lane inside one routed prefix, in order."""

    def __init__(self, prefix: str) -> None:
        """Validate the prefix and precompute its lane addresses."""
        net = ipaddress.ip_network(prefix, strict=False)

        if net.version != 6:
            raise ValueError("prefix must be IPv6")
        if net.prefixlen > settings.LANE_BITS:
            raise ValueError(f"prefix must be /{settings.LANE_BITS} or larger")
        if lane_count(net) > settings.MAX_LANES:
            raise ValueError("prefix is too large")

        self.lanes = [
            str(subnet.network_address + settings.HOST_OFFSET)
            for subnet in net.subnets(new_prefix=settings.LANE_BITS)
        ]
