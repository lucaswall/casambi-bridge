"""Casambi Evolution framing over the one GATT characteristic: a port of casambi-bt's Evolution client
(github.com/lkempf/casambi-bt), pinned byte for byte by tests/test_protocol.py. Classic networks
(protocol < 10) are not supported."""

from __future__ import annotations

import enum
import struct
from collections.abc import Callable
from dataclasses import dataclass

# Units declare the service in its 16-bit form; a 128-bit search costs a round trip first.
SERVICE_UUID = 0xFE4D
AUTH_CHAR_UUID = "c9ffde48-ca5a-0001-ab83-8f519b482f77"
MANUFACTURER_ID = 963

MIN_PROTOCOL = 10
MAX_TESTED_PROTOCOL = 11


class Packet(enum.IntEnum):
    """10, 12 and 255 as the official app 3.21.1 reads them: the node says it was unpaired, a
    signature-auth answer (one byte, the access role), and the node's own debug log as UTF-8 text."""

    UnitState = 6
    SwitchEvent = 7
    NetworkConfig = 9
    Unpaired = 10
    SignatureRole = 12
    NodeLog = 255


class OpCode(enum.IntEnum):
    SetLevel = 1
    SetState = 48


class TargetKind(enum.IntEnum):
    All = 0
    Unit = 1
    Group = 2
    Scene = 4


@dataclass
class Target:
    kind: TargetKind
    id: int

    def code(self) -> int:
        return 0 if self.kind == TargetKind.All else (self.id << 8 | self.kind) & 0xFFFF


def be16(p: bytes) -> int:
    return p[0] << 8 | p[1]


def le32(p: bytes) -> int:
    return p[0] | p[1] << 8 | p[2] << 16 | p[3] << 24


def reverse32(data: bytes) -> bytes:
    return bytes(data[31::-1])


@dataclass
class DeviceInfo:
    """The first read of the auth characteristic: 01, version, MTU, unit, flags, the session nonce,
    sometimes two more bytes. The version reads as flags:3 | protocol:5 (0x2B = 0x20 | 11); casambi-bt
    matches it exactly and broke when a firmware update changed it (lkempf/casambi-bt#28, #71), so
    any Evolution value passes, 13 and above too, which the official app 3.21.1 refuses."""

    mtu: int
    unit: int
    flags: int
    nonce: bytes


def parse_first_response(data: bytes, protocol: int) -> DeviceInfo | None:
    if len(data) < 23 or data[0] != 0x01:
        return None
    if not (data[1] == protocol or (data[1] & 0x1F) >= MIN_PROTOCOL):
        return None
    return DeviceInfo(data[2], be16(data[3:5]), be16(data[5:7]), bytes(data[7:23]))


def parse_device_pubkey(data: bytes) -> tuple[bytes, bytes] | None:
    """The device's P-256 key, coordinates little-endian on the wire; (x, y) big-endian out."""
    if len(data) < 65 or data[0] != 0x02:
        return None
    return reverse32(data[1:33]), reverse32(data[33:65])


class KexForm(enum.IntEnum):
    """App: what the official Android app 3.21.0 sends a network (rankjie fork's decompilation),
    accepted by a real network; what 0D means is unknown. Library: casambi-bt's. Which one a
    connection sends is connect_policy's choice."""

    App = 0
    Library = 1


KEY_EXCHANGE_MAX = 67


def key_exchange_response(x_be: bytes, y_be: bytes, form: KexForm) -> bytes:
    """02, our key with its coordinates little-endian, [0D,] 01."""
    tail = b"\x0d\x01" if form == KexForm.App else b"\x01"
    return b"\x02" + reverse32(x_be) + reverse32(y_be) + tail


def is_key_exchange_ack(data: bytes) -> bool:
    """Any type-3 notification, whatever its length, as the official app 3.21.1 takes it."""
    return len(data) >= 1 and data[0] == 0x03


AUTH_PACKET_LEN = 38


def auth_packet(key_id: int, digest: bytes) -> bytes:
    """Sent as packet 1, before any operation: counter, type 4, key id, SHA-256 digest."""
    return bytes((1, 0, 0, 0, 0x04, key_id & 0xFF)) + bytes(digest[:32])


# The answer, decrypted, as the official app 3.21.1 reads it: 05, the access role (0 denied, 1 user,
# 2 manager, 3 admin), then unless denied the gateway's proof (casambi_crypto.gateway_proof). 06 is a
# unit-state packet there, never a refusal. casambi-bt reads none of it.
AUTH_ANSWER_LEN = 34
GATEWAY_PROOF_AT = 2


class AuthAnswer(enum.IntEnum):
    Accepted = 0
    Refused = 1
    Unexpected = 2


def auth_answer(body: bytes) -> tuple[AuthAnswer, int]:
    """(verdict, role); role is -1 when the answer carries none."""
    if len(body) < 1 or body[0] != 0x05:
        return AuthAnswer.Unexpected, -1
    if len(body) < 2:
        return AuthAnswer.Accepted, -1
    role = body[1]
    return (AuthAnswer.Refused if role == 0 else AuthAnswer.Accepted), role


_ACCESS_NAMES = ("denied", "user", "manager", "admin")


def access_name(role: int) -> str | None:
    return _ACCESS_NAMES[role] if 0 <= role < len(_ACCESS_NAMES) else None


OP_HEADER_LEN = 9
MAX_PAYLOAD = 63
# casambi-bt sends 5. The Android app reads the field as seconds the mesh keeps re-flooding the op.
LIFETIME = 5


def next_origin(origin: int) -> int:
    """1..255, so the high byte stays 0, as casambi-bt's Classic context counts."""
    return 1 if origin >= 255 else origin + 1


def operation(origin: int, op: OpCode, target: Target, payload: bytes) -> bytes | None:
    """flags (lifetime << 11 | payload length), op, origin, target, age (10 ms ticks, 0 when sent),
    payload; big-endian. None when the payload is longer than MAX_PAYLOAD."""
    if len(payload) > MAX_PAYLOAD:
        return None
    flags = (LIFETIME & 15) << 11 | len(payload)
    return struct.pack(">HBHHH", flags, op, origin & 0xFFFF, target.code(), 0) + bytes(payload)


def data_packet(counter: int, op: bytes) -> bytes:
    """An operation as sent: the counter (little-endian, also the nonce's counter), type 7, the op."""
    return struct.pack("<IB", counter & 0xFFFFFFFF, 0x07) + bytes(op)


def parse_address(s: str) -> bytes | None:
    """ "00:00:5e:00:53:01" or "00005e005301", either case; the six bytes as written."""
    out = bytearray(6)
    n = 0
    for ch in s:
        if ch == ":":
            continue
        if "0" <= ch <= "9":
            v = ord(ch) - ord("0")
        elif "a" <= ch <= "f":
            v = ord(ch) - ord("a") + 10
        elif "A" <= ch <= "F":
            v = ord(ch) - ord("A") + 10
        else:
            return None
        if n >= 12:
            return None
        out[n // 2] = out[n // 2] | v if n % 2 else v << 4
        n += 1
    return bytes(out) if n == 12 else None


def is_network_address(radio: bytes, network: bytes) -> bool:
    """radio is held least significant byte first (as NimBLE did); network as written, first byte
    first. Six bytes only: the address type does not matter."""
    return all(radio[i] == network[5 - i] for i in range(6))


@dataclass
class AdvertInfo:
    """What a Casambi advertisement says, from its manufacturer data (company id 963 first, as the
    radio delivers it), as the official app reads it (rankjie fork's select_gateway): the short form
    starts with the network id; a unit's own carries it 12 bytes in, then its unit id and
    variant:3 | protocol:5. Other devices can repeat the short form (a TV did, casambi-bt-hass#53)."""

    unit: int  # -1: the short form
    len: int  # after the company id
    protocol: int  # 0 when absent


def is_casambi(md: bytes) -> bool:
    return len(md) >= 2 and md[0] == MANUFACTURER_ID & 0xFF and md[1] == MANUFACTURER_ID >> 8


def parse_advert(md: bytes, network_id: bytes) -> AdvertInfo | None:
    if not is_casambi(md):
        return None
    p = md[2:]
    n = len(p)
    length = min(n, 255)
    if n >= 19 and p[12:18] == network_id[:6]:
        return AdvertInfo(p[18], length, p[19] & 0x1F if n >= 20 else 0)
    if n >= 6 and p[:6] == network_id[:6]:
        return AdvertInfo(-1, length, 0)
    return None


def network_id_from(md: bytes) -> bytes | None:
    """The official app takes the network id from the network address's own short advert, 7..21
    bytes, not from the address (rankjie fork's select_gateway)."""
    if not is_casambi(md) or not 7 <= len(md) - 2 <= 21:
        return None
    return bytes(md[2:8])


@dataclass
class UnitReport:
    """The optional bytes as the official Android app reads them (rankjie fork's _parseUnitStates);
    casambi-bt steps over them."""

    id: int
    flags: int
    online: bool
    on: bool
    priority: int  # who set the state; priority_name()
    con: int  # -1: absent; the unit's condition, condition_name()
    sid: int  # -1: absent; the active scene, 0 for none
    extra: int  # 0xFF when absent, as the app takes it: the unit's last ON level
    state: bytes
    state_len: int


def parse_unit_states(data: bytes, emit: Callable[[UnitReport], None]) -> bool:
    """A UnitState body (after the type byte): entries of id, flags, length/priority, up to three
    optional bytes, the state, padding. casambi-bt's loop, stopping under four bytes, except that a
    state running past the end is refused (its slicing hands on a truncated one): False, the entries
    before it emitted."""
    n = len(data)
    pos = 0
    while n >= 4 and pos <= n - 4:
        rid, flags, lp = data[pos], data[pos + 1], data[pos + 2]
        state_len = ((lp >> 4) & 15) + 1
        pos += 3
        opt = pos
        pos += bool(flags & 4) + bool(flags & 8) + bool(flags & 16)
        if pos + state_len > n:
            return False
        con = sid = -1
        if flags & 4:
            con = data[opt]
            opt += 1
        if flags & 8:
            sid = data[opt]
            opt += 1
        extra = data[opt] if flags & 16 else 0xFF
        state = bytes(data[pos : pos + state_len])
        pos += state_len + ((flags >> 6) & 3)
        emit(
            UnitReport(
                rid, flags, bool(flags & 2), bool(flags & 1), lp & 15, con, sid, extra, state, state_len
            )
        )
    return True


_CONDITION_STATUS = {
    0: "ok",
    1: "overheated",
    2: "ballast failure",
    3: "driver failure",
    4: "configuration failure",
    5: "configuration failure",
    6: "configuration failure",
    7: "startup state",
    9: "current limit",
    10: "short circuit",
    11: "open circuit",
}


def condition_name(con: int) -> str | None:
    """The condition byte as the official app 3.21.1 reads it: bits 7-6 the mode (80 condition, 40
    condition-X, C0 test), bits 5-4 information it ignores, bits 3-0 the status. 40 alone is a power
    failure; A0 is a vendor's ok and A1-AF a vendor's own errors."""
    if con < 0:
        return None
    if con == 0x40:
        return "power failure"
    if con == 0xFE:
        return "offline"
    if con == 0xFF:
        return "undefined"
    if con == 0xA0:
        return "ok"
    if 0xA0 < con <= 0xAF:
        return "vendor error"
    if (con & 0xC0) != 0x80:
        return "unknown"
    return _CONDITION_STATUS.get(con & 0x0F, "unknown")


def condition_problem(con: int) -> bool:
    """What the app flags as a problem: a power failure, a vendor error, or a condition status 1-11
    other than the startup state (7) and the unnamed 8."""
    if con < 0:
        return False
    if con == 0x40 or 0xA0 < con <= 0xAF:
        return True
    masked = con & 0xCF
    return 0x81 <= masked <= 0x8B and masked not in (0x87, 0x88)


_PRIORITY_NAMES = {
    0: "undefined",
    1: "emergency",
    2: "control system high",
    3: "manual",
    4: "automation highest",
    5: "override date timer",
    6: "override timer",
    8: "presence",
    11: "date timer",
    12: "timer",
    14: "automation lowest",
    15: "startup",
}


def priority_name(priority: int) -> str | None:
    """The priority nibble of a unit-state record: who set the state, as the app names it. The app
    does not command a unit held at 1 or 2."""
    return _PRIORITY_NAMES.get(priority)
