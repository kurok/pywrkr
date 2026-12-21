"""Refuse target connections to addresses that are not public (#485).

The Jenkins pipeline checks once that ``TARGET_URL`` resolves to public
addresses, but the Fargate tasks resolve the name again later, and whoever
controls the DNS zone can change the answer in between. This module makes
pywrkr check the address of every target connection where it is opened, so it
holds whatever DNS says at run time, for IP literals and after redirects.

The guard is switched on by the environment variable ``PYWRKR_DENY_PRIVATE_TARGETS``
and is off by default. It is an environment variable, not a flag or a config
field, so that the person who sets up the host decides and a master cannot
turn it off for a worker.
"""

from __future__ import annotations

import errno
import ipaddress
import os
import socket
from collections.abc import Callable
from typing import Any

DENY_PRIVATE_ENV = "PYWRKR_DENY_PRIVATE_TARGETS"

# Same spellings as SSLConfig.from_env.
_TRUTHY = {"1", "true", "yes"}
_FALSY = {"0", "false", "no", ""}

_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_IPV4_COMPATIBLE = ipaddress.ip_network("::/96")
# Refused outright, with no unwrapping. Some Python versions (3.11.0-3.11.9,
# 3.12.0-3.12.3) report the first as global; the others are deprecated or
# translation ranges that no public target needs.
_ALWAYS_REFUSED = (
    ipaddress.ip_network("64:ff9b:1::/48"),  # local-use NAT64, RFC 8215
    ipaddress.ip_network("fec0::/10"),  # deprecated site-local
    ipaddress.ip_network("::ffff:0:0:0/96"),  # IPv4-translated, RFC 2765
)


def _is_public(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return _is_public(ip.ipv4_mapped)
        if ip in _IPV4_COMPATIBLE or any(ip in net for net in _ALWAYS_REFUSED):
            # Deprecated IPv4-compatible form (and ::, ::1): never a target.
            return False
        if ip in _NAT64:
            # The last 32 bits are the IPv4 destination the gateway connects to.
            return _is_public(ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF))
        # ipaddress treats all of 2002::/16 as non-global, so every 6to4 address
        # is refused by the final rule; this stays as defence in depth.
        if ip.sixtofour is not None and not _is_public(ip.sixtofour):
            return False
    return ip.is_global and not ip.is_multicast


def is_public_address(address: str) -> bool:
    """True for a globally routable unicast address.

    ``ipaddress`` calls multicast addresses global, and it does not look inside
    the IPv6 forms that wrap an IPv4 address; both are handled here. A zone id
    (``fe80::1%eth0``) is ignored. A string that is not an address is not public.
    """
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return False
    return _is_public(ip)


def deny_private_targets() -> bool:
    """Whether this process refuses connections to non-public addresses.

    Raises:
        ValueError: the variable holds something other than ``1``, ``true``,
            ``yes``, ``0``, ``false``, ``no`` or empty, so that a typo does not
            turn the guard off silently.
    """
    value = os.environ.get(DENY_PRIVATE_ENV, "").strip().lower()
    if value in _TRUTHY:
        return True
    if value in _FALSY:
        return False
    raise ValueError(
        f"{DENY_PRIVATE_ENV} has the unrecognised value {value!r}; "
        "use one of: 1, true, yes, 0, false, no."
    )


def public_only_socket(addr_info: Any) -> socket.socket:
    """``socket_factory`` for aiohttp: refuse a non-public address before connecting."""
    family, type_, proto, _, sockaddr = addr_info
    address = str(sockaddr[0])
    if not is_public_address(address):
        raise OSError(errno.EACCES, f"refused non-public address {address}")
    return socket.socket(family=family, type=type_, proto=proto)


def socket_factory_for_env() -> Callable[[Any], socket.socket] | None:
    """The ``socket_factory`` a connector should use, or None when the guard is off."""
    return public_only_socket if deny_private_targets() else None
