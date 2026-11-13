"""Whether the mesh carried out a light command, measured, and acted on only for a group command, whose
members that miss it get their own: each one is checked against the target's next report of the
commanded state. Any report would prove nothing, since idle state reports exist
(akumap/esp32-casambi); the Homey implementation, on hardware, resolves a command only on a
notification whose state equals the one asked for."""

from __future__ import annotations

import copy
import enum
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from .casambi_model import MAX_UNITS, Expect, FixtureType, Unit, reached
from .command_queue import Command
from .timing import elapsed

_U32 = 0xFFFFFFFF

# A SetState echo arrived 54 ms after its write (casambi-bt-hass#41): units report the target at
# once, not after the fade.
CONFIRM_MS = 2000
CONFIRM_SLOTS = 8


class Track(enum.IntEnum):
    None_ = 0  # C++ Track::None; None is a Python keyword
    Expect = 1
    Noop = 2


def track(u: Unit, t: FixtureType, e: Expect, awaited: bool) -> Track:
    """Offline by its last report: not tracked. Already in the commanded state: a no-op, unless that
    state may be the local echo of a command no report has confirmed (awaited, or unconfirmed)."""
    if u.heard and not u.online:
        return Track.None_
    if u.heard and not awaited and not u.unconfirmed and reached(u, t, e):
        return Track.Noop
    return Track.Expect


@dataclass
class Sent:
    """Bit i of expect, noop and replaced: units[i]."""

    expect: int
    noop: int
    sent_at: int
    what: Expect
    cmd: Command
    tracked: int  # units expected or found already there when it was sent
    replaced: int  # expected units a newer command took over before they reported


def is_group(c: Command) -> bool:
    return c.kind in (Command.Kind.Group, Command.Kind.All)


def fallback_members(left: int, entry_seq: int, touch: Sequence[int], scene_seq: int) -> int:
    """Of a group command's members that never showed the state (left), the ones to send their own
    command: not one a newer command has named since (touch[i]: the seq of the last command taken
    naming units[i], alone or in a group), and none once a newer scene was taken."""
    if scene_seq > entry_seq:
        return 0
    out = 0
    for i in range(MAX_UNITS):
        if (left >> i) & 1 and touch[i] <= entry_seq:
            out |= 1 << i
    return out


@dataclass
class ConfirmCounts:
    confirmed: int = 0  # commands whose units all reported the commanded state in time
    unconfirmed: int = 0  # units that did not
    noop_reported: int = 0  # units already in the commanded state that reported anyway
    noop_silent: int = 0  # and that did not
    dropped: int = 0  # pushed out of a full table
    last_latency_ms: int = 0
    max_latency_ms: int = 0


class Settled(enum.IntEnum):
    """What became of an entry, beyond what the callbacks are handed: every unit it awaited showed the
    state (with the latency of the last), or the last of the units it awaited went to a newer
    command (Sent.replaced says which), the rest having shown it or been there already."""

    Confirmed = 0
    Replaced = 1


SettledFn = Callable[[Sent, Settled, int], None]
SentFn = Callable[[Sent], None]


def _signed32(v: int) -> int:
    v &= _U32
    return v - (1 << 32) if v & 0x80000000 else v


class Confirmations:
    def __init__(self) -> None:
        self._slots: list[Sent] = []
        self._counts = ConfirmCounts()
        self._settled: SettledFn | None = None

    def on_sent(self, expect: int, noop: int, now: int, what: Expect, cmd: Command, gone: SentFn) -> None:
        """A newer command for a unit replaces what an older one awaited from it: the unit can go
        straight to the newer state, so the older one is neither confirmed nor missed. A full table
        hands gone() its oldest single-unit entry, or, when all are group entries, its oldest one,
        which carries its members' fallback."""
        units = expect | noop
        if not units:
            return
        i = 0
        while i < len(self._slots):
            s = self._slots[i]
            taken = s.expect & units
            s.replaced |= taken
            s.expect &= ~units
            s.noop &= ~units
            # Its last awaited units went to the newer command: whatever already-there members it
            # still watches, nothing left can confirm it.
            if taken and not s.expect:
                self._tell(s, Settled.Replaced, 0)
            if s.expect | s.noop:
                i += 1
            else:
                del self._slots[i]
        if len(self._slots) == CONFIRM_SLOTS:
            i = 0
            while i < len(self._slots) and is_group(self._slots[i].cmd):
                i += 1
            if i == len(self._slots):
                self._retire(0, gone)
            else:
                self._counts.dropped += 1
                gone(self._slots.pop(i))
        self._slots.append(Sent(expect, noop, now, what, copy.copy(cmd), units.bit_count(), 0))

    def awaited(self, index: int) -> bool:
        return any((s.expect >> index) & 1 for s in self._slots)

    def on_report(self, index: int, at: int, matches: Callable[[Expect], bool]) -> int:
        """units[index] has just been updated from a report received at `at`; matches(what) says
        whether it now shows that. Returns how long the cleared expectation waited, -1 when none
        cleared."""
        bit = 1 << index
        latency = -1
        i = 0
        while i < len(self._slots):
            s = self._slots[i]
            # Strictly after the stamp, which is taken before the write: one received in the same
            # millisecond can only predate it.
            if _signed32(at - s.sent_at) > 0:
                if s.noop & bit:
                    s.noop &= ~bit
                    self._counts.noop_reported += 1
                if s.expect & bit and matches(s.what):
                    s.expect &= ~bit
                    latency = _signed32(at - s.sent_at)
                    if not s.expect:
                        # Some of its units went to a newer command first: not every one showed it.
                        if not s.replaced:
                            self._confirmed(latency)
                        self._tell(s, Settled.Replaced if s.replaced else Settled.Confirmed, latency)
            if s.expect | s.noop:
                i += 1
            else:
                del self._slots[i]
        return latency

    def expire(self, now: int, fn: SentFn) -> None:
        """fn sees each entry CONFIRM_MS old with what it still awaits, once it is gone."""
        i = 0
        while i < len(self._slots):
            if elapsed(now, self._slots[i].sent_at, CONFIRM_MS):
                self._retire(i, fn)
            else:
                i += 1

    def end_session(self, fn: SentFn) -> None:
        """The session ended: every entry goes to fn, a group entry so its members can be sent in the
        next one."""
        while self._slots:
            if is_group(self._slots[0].cmd):
                self._retire(0, fn)
            else:
                fn(self._slots.pop(0))

    def count(self) -> int:
        return len(self._slots)

    def counts(self) -> ConfirmCounts:
        return self._counts

    def observe(self, fn: SettledFn | None) -> None:
        self._settled = fn

    def _tell(self, s: Sent, how: Settled, latency: int) -> None:
        if self._settled is not None:
            self._settled(s, how, latency)

    def _retire(self, i: int, fn: SentFn) -> None:
        self._counts.unconfirmed += self._slots[i].expect.bit_count()
        self._counts.noop_silent += self._slots[i].noop.bit_count()
        fn(self._slots.pop(i))

    def _confirmed(self, latency: int) -> None:
        self._counts.confirmed += 1
        self._counts.last_latency_ms = latency
        self._counts.max_latency_ms = max(self._counts.max_latency_ms, latency)
