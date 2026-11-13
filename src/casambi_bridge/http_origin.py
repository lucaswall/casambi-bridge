"""The cross-origin guard's string half.

**Origin alone proves nothing.** Both Origin and Host come from the browser, so comparing them to
each other compares two values an attacker controls. A page on the public internet whose DNS answer
is re-pointed at this host (DNS rebinding) sends a matching pair for its own name, and the
unauthenticated light controls are behind that guard. What has to be checked first is that the
*target* is a name this host answers to.
"""

from __future__ import annotations

import ipaddress
from collections.abc import Collection

# Zones no one can register in public DNS, so no rebinding page owns <hostname>.<zone>; routers put
# their DHCP names in them. fritz.box is not here: .box is a public TLD.
LOCAL_ZONES = ("local", "lan", "home", "home.arpa", "internal", "localdomain")
LOOPBACK = ("localhost", "127.0.0.1", "::1")

# Hostnames are case-insensitive in ASCII only: str.lower() would also fold the Kelvin sign into k.
_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


def _lower(s: str) -> str:
    return s.translate(_ASCII_LOWER)


def _address(text: str) -> str:
    """An IP address in one spelling, so ::1 and 0:0:0:0:0:0:0:1 compare equal; anything else as is."""
    try:
        return ipaddress.ip_address(text).compressed
    except ValueError:
        return _lower(text)


def _is_address(text: str, addresses: Collection[str]) -> bool:
    want = _address(text)
    return any(want == _address(a) for a in addresses)


def host_is_ours(
    host: str | None, hostname: str | None, addresses: Collection[str], extra: Collection[str] = ()
) -> bool:
    """The Host names this machine: its hostname bare or in a local zone, one of its addresses,
    loopback, or a configured extra name. A port is not part of the name."""
    if host is None or hostname is None:
        return False
    if host.startswith("["):
        end = host.find("]")
        tail = host[end + 1 :] if end > 0 else "x"
        return (tail == "" or tail[0] in ":/") and _is_address(host[1:end], [*addresses, *LOOPBACK, *extra])
    n = len(host)
    for i, c in enumerate(host):
        if c in ":/":
            n = i
            break
    if n > 0 and host[n - 1] == ".":
        n -= 1  # a fully qualified name may end in the root's dot
    if n == 0:
        return False
    name = _lower(host[:n])
    own = _lower(hostname)
    if name == own or name in LOOPBACK or name in (_lower(e) for e in extra):
        return True
    if _is_address(name, addresses):
        return True
    hn = len(own)
    if hn == 0 or n <= hn + 1 or name[hn] != "." or name[:hn] != own:
        return False
    return name[hn + 1 :] in LOCAL_ZONES


def origin_matches_host(origin: str | None, host: str | None) -> bool:
    """The Origin's authority must be the Host. The second check, never the only one."""
    if origin is None or host is None:
        return False
    slashes = origin.find("//")
    authority = origin[slashes + 2 :] if slashes >= 0 else origin
    return authority == host


def fib_trie_locals(text: str) -> set[str]:
    """IPv4 addresses the kernel delivers locally, from /proc/net/fib_trie: an address line followed
    by '/32 host LOCAL'."""
    found: set[str] = set()
    lines = text.splitlines()
    for i in range(len(lines) - 1):
        if "/32 host LOCAL" in lines[i + 1] and "--" in lines[i]:
            found.add(lines[i].split("--", 1)[1].strip())
    return found


def inet6_locals(text: str) -> set[str]:
    """IPv6 addresses from /proc/net/if_inet6."""
    found: set[str] = set()
    for line in text.splitlines():
        fields = line.split()
        if fields and len(fields[0]) == 32:
            found.add(ipaddress.IPv6Address(int(fields[0], 16)).compressed)
    return found
