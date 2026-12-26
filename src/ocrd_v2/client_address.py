"""The network a client address belongs to, for limits that apply per client."""

from __future__ import annotations

import ipaddress


def client_network(address: str) -> str:
    """``address``, or its /64 network for IPv6, where one client usually has all of it."""
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return address
    if isinstance(ip, ipaddress.IPv4Address):
        return str(ip)
    if ip.ipv4_mapped is not None:
        return str(ip.ipv4_mapped)
    return str(ipaddress.IPv6Network((int(ip), 64), strict=False))
