"""Type 7: a stream of invocation frames, operations as the mesh carries them. Laid out as casambi-bt
0.4.0b5's parse_invocation_stream reads it (the official app's C1775b.Q). Nothing is decoded into
events yet: the frames are logged, for a capture of what a Casambi switch sends."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from .casambi_protocol import be16
from .timing import elapsed

_U32 = 0xFFFFFFFF

FRAME_HEADER_LEN = 9
# The app's names for the opcodes inputs send, eight of each (rankjie fork's network-events.md).
BUTTON_EVENT_OP = 29
NOTIFY_INPUT_OP = 64
# Target types the official app 3.21.1 requires of them: a button event goes to the switch's unit
# (6), an input event to 18.
BUTTON_TARGET = 6
INPUT_TARGET = 18


@dataclass
class Frame:
    flags: int
    opcode: int
    origin: int  # the emitting unit in the high byte, its own counter in the low (rankjie fork)
    target: int  # unit << 8 | target type
    age: int
    handle: int  # -1: absent
    payload: bytes
    len: int
    lifetime: int


def parse_invocations(body: bytes, emit: Callable[[Frame], None]) -> bool:
    """Frames until fewer than nine bytes remain. False when a frame's handle or payload runs past
    the end; the frames before it were emitted."""
    n = len(body)
    pos = 0
    while n - pos >= FRAME_HEADER_LEN:
        p = body[pos : pos + FRAME_HEADER_LEN]
        flags = be16(p)
        pos += FRAME_HEADER_LEN
        handle = -1
        if flags & 0x0200:
            if pos >= n:
                return False
            handle = body[pos]
            pos += 1
        length = flags & 0x3F
        if pos + length > n:
            return False
        payload = bytes(body[pos : pos + length])
        pos += length
        origin, target, age = be16(p[3:5]), be16(p[5:7]), be16(p[7:9])
        emit(Frame(flags, p[2], origin, target, age, handle, payload, length, (flags >> 11) & 15))
    return True


def is_client_frame(f: Frame) -> bool:
    """Sent by a client (this bridge, the app, another controller): no unit id in the origin."""
    return f.origin >> 8 == 0


def fnv1a(p: bytes) -> int:
    h = 2166136261
    for b in p:
        h = ((h ^ b) * 16777619) & _U32
    return h


class CopyFilter:
    """The mesh floods a frame for its lifetime, and a release arrived twice 1.35 s apart, its age
    grown (fdebrus/casambi-ha PR #50): a copy matches on everything but the age."""

    @dataclass
    class Seen:
        used: bool = False
        origin: int = 0
        target: int = 0
        opcode: int = 0
        len: int = 0
        hash: int = 0
        at: int = 0
        window: int = 0

    def __init__(self) -> None:
        self._seen = [CopyFilter.Seen() for _ in range(16)]

    def copy(self, f: Frame, now: int) -> bool:
        """True when the frame was seen within max(5 s, twice its lifetime); remembered otherwise."""
        now &= _U32
        h = fnv1a(f.payload[: f.len])
        slot = 0  # a free one, else the oldest
        free = False
        for i, s in enumerate(self._seen):
            live = s.used and not elapsed(now, s.at, s.window)
            if (
                live
                and s.origin == f.origin
                and s.target == f.target
                and s.opcode == f.opcode
                and s.len == f.len
                and s.hash == h
            ):
                return True
            if free:
                continue
            if not live:
                slot = i
                free = True
            elif (now - s.at) & _U32 > (now - self._seen[slot].at) & _U32:
                slot = i
        window = max(2000 * f.lifetime, 5000)
        self._seen[slot] = CopyFilter.Seen(True, f.origin, f.target, f.opcode, f.len, h, now, window)
        return False
