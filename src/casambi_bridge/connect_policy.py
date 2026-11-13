"""Which address each connection attempt dials, and what its ending leads to. These rules interact, and a
mistake between them could keep the service off the network for good, so they live here, tested."""

from __future__ import annotations

import enum
from collections.abc import Sequence
from dataclasses import dataclass, field

from .advert_table import FRESH_MS, AdvSlot
from .casambi_protocol import MIN_PROTOCOL, AuthAnswer, KexForm

_U32 = 0xFFFFFFFF

# Ready this long, a session is lasting: its key-exchange form locks and the failure count clears.
# Shorter, it is a failed attempt, or a gateway that ends every session would be redialled forever.
STABLE_MS = 30000


class End(enum.IntEnum):
    """Asked: Reconnect, Connect via, or a pause; not a failure, backs off or says anything about
    the key-exchange form. WriteFailed is not a drop."""

    Failed = 0
    Refused = 1
    Asked = 3
    Dropped = 4
    Desynchronised = 5
    WriteFailed = 6


@dataclass
class Attempt:
    reply_written: bool = False  # our key-exchange reply went out: what followed may be its form's doing
    end: End = End.Failed
    lasting: bool = False
    link_lost: bool = False  # the radio dropped the link under it
    form_locked: bool = False


def backs_off(end: End, lasting: bool) -> bool:
    return end != End.Asked and not lasting


# After authentication the units report: first within 0.8 s (2.1 s once), in bursts with 375 ms gaps,
# not always every unit (casambi-bt-hass#33, #35, #41, #94).
SETTLE_MAX_MS = 4000
SETTLE_QUIET_MS = 600


def settle_done(since_auth_ms: int, all_reported: bool, any_report: bool, quiet_ms: int) -> bool:
    """quiet_ms: since the last unit-state packet."""
    if since_auth_ms >= SETTLE_MAX_MS:
        return True
    return all_reported or (any_report and quiet_ms >= SETTLE_QUIET_MS)


class LinkPolicy:
    """The mesh thread's alone: no lock."""

    def __init__(self) -> None:
        self._form = KexForm.App
        self._locked = False
        self._refusals = 0

    def after_attempt(self, a: Attempt) -> bool:
        """True when the next attempt sends the other form. Both work on real networks, so a needless
        flip costs one attempt, where keeping a form a unit refuses would cost the whole boot."""
        if self._locked or not a.reply_written or a.end == End.Asked:
            return False
        self._form = KexForm.Library if self._form == KexForm.App else KexForm.App
        return True

    def on_lasting(self) -> None:
        self._locked = True

    def on_auth(self, a: AuthAnswer) -> bool:
        """True from the second refusal in a row: one the form caused has flipped it before the
        second."""
        if a == AuthAnswer.Accepted:
            self._refusals = 0
        if a == AuthAnswer.Refused and self._refusals < 255:
            self._refusals += 1
        return a == AuthAnswer.Refused and self._refusals >= 2

    def form(self) -> KexForm:
        return self._form

    def locked(self) -> bool:
        return self._locked


# --- which address to dial ------------------------------------------------------------------------
# The official Android app 3.21.1 dials the network address (whichever device sent the network's
# short advertisement) with no signal comparison and redials it about 1 s after any failure; a unit's
# own address only when no short advertisement came (docs/protocol.md, "The network"). This service's
# radio links the network address reliably (5 of 5 sessions in a test), so it does the same, and
# turns to a unit's own address only while the network address keeps failing or goes unheard.

NODE_ADVERT_LEN = 23  # the official app's node branch reads 23 bytes (rankjie fork)
COOL_MS = 300000
NETWORK_FAILURES_BEFORE_UNITS = 3
NO_UNIT = -2


@dataclass
class UnitSet:
    bits: int = 0  # bit u: unit u, 0..255

    def add(self, u: int) -> None:
        self.bits |= 1 << (u & 0xFF)

    def has(self, u: int) -> bool:
        return 0 <= u < 256 and bool((self.bits >> u) & 1)


@dataclass
class Via:
    addr: bytes = bytes(6)  # least significant byte first
    type: int = 0
    unit: int = 0  # -1: the network address


class Why(enum.IntEnum):
    Nothing = 0
    Asked = 1
    Network = 2
    NetworkFailing = 3  # the strongest unit: the network address's last attempts failed
    NetworkUnheard = 4  # the strongest unit: the network address not heard connectable lately
    NoNode = 5  # the failing network address again: no unit is usable


@dataclass
class Choice:
    any: bool = False
    why: Why = Why.Nothing
    via: Via = field(default_factory=Via)
    rssi: int = 0  # its advertisement's, 0 with no row
    network_rssi: int = 0  # the network address's, 0 unless a candidate
    nodes: int = 0  # node candidates


def node_advert(s: AdvSlot) -> bool:
    return (
        s.used and not s.network and s.unit >= 0 and s.len >= NODE_ADVERT_LEN and s.protocol >= MIN_PROTOCOL
    )


def current(s: AdvSlot, now: int) -> bool:
    return s.used and (now - s.seen) & _U32 <= FRESH_MS


def cools(a: Attempt) -> bool:
    """A node is cooled for what it did, never for a refused key (the network's) or a key exchange
    that the form, still unlocked, may have caused."""
    if a.end == End.Failed:
        return not a.reply_written or a.link_lost or a.form_locked
    if a.end in (End.Dropped, End.Desynchronised, End.WriteFailed):
        return not a.lasting
    return False


def reason_text(c: Choice) -> str:
    failing = f"network address failed {NETWORK_FAILURES_BEFORE_UNITS} times in a row"
    strongest = "the only usable node" if c.nodes == 1 else f"strongest of {c.nodes} nodes"
    if c.why == Why.Asked:
        return "asked from the page"
    if c.why == Why.Network:
        return "network address heard"
    if c.why == Why.NetworkFailing:
        return f"{failing}; {strongest}"
    if c.why == Why.NetworkUnheard:
        return f"network address not heard; {strongest}"
    if c.why == Why.NoNode:
        return f"{failing}; no usable node advertisement heard"
    return "nothing usable heard"


@dataclass
class _Cool:
    unit: int = -1
    at: int = 0


class NodePolicy:
    """Shared by the mesh thread, the scan callback and the page: under the caller's lock."""

    @dataclass
    class Outcome:
        cooled: bool = False

    def __init__(self) -> None:
        self._lights = UnitSet()
        self._distrusted = UnitSet()
        self._cool = [_Cool() for _ in range(8)]
        self._target = Via()
        self._dialled = False
        self._forced = NO_UNIT
        self._failures = 0  # attempts in a row through the network address that failed

    def set_lights(self, lights: UnitSet) -> None:
        """Battery units do not repeat (Casambi's installer guide), and a unit without a light is not
        known to be on mains."""
        self._lights = UnitSet(lights.bits)

    def cool_left_ms(self, unit: int, now: int) -> int:
        for c in self._cool:
            if unit >= 0 and c.unit == unit and (now - c.at) & _U32 < COOL_MS:
                return COOL_MS - ((now - c.at) & _U32)
        return 0

    def distrusted(self, unit: int) -> bool:
        return self._distrusted.has(unit)

    def candidate(self, s: AdvSlot, now: int, min_samples: int = 2) -> bool:
        """min_samples: one for the standby, whose search hears a unit beside a session seldom, and
        an advertisement just heard is what the dial needs."""
        if not s.connectable or not current(s, now):
            return False
        if s.network:
            return True
        return (
            node_advert(s)
            and s.samples >= min_samples
            and self._lights.has(s.unit)
            and not self.cool_left_ms(s.unit, now)
            and not self.distrusted(s.unit)
        )

    def choose(self, t: Sequence[AdvSlot], now: int) -> Choice:
        """First that applies: the page's Connect via; the network address, heard connectable in the
        last FRESH_MS, unless its last NETWORK_FAILURES_BEFORE_UNITS attempts failed; the strongest
        usable unit; the failing network address; nothing (scan and choose again)."""
        c = Choice()
        net = best = forced = -1
        for i, s in enumerate(t):
            if s.used and s.network:
                net = i
            if self._forced != NO_UNIT and (
                (s.used and s.network) if self._forced < 0 else (node_advert(s) and s.unit == self._forced)
            ):
                forced = i
            if not s.network and self.candidate(s, now):
                c.nodes += 1
                if best < 0 or s.rssi > t[best].rssi:
                    best = i
        net_ok = net >= 0 and self.candidate(t[net], now)
        if net_ok:
            c.network_rssi = t[net].rssi
        if forced >= 0:
            return self._pick(c, t[forced], Why.Asked)
        if net_ok and self._failures < NETWORK_FAILURES_BEFORE_UNITS:
            return self._pick(c, t[net], Why.Network)
        if best >= 0:
            return self._pick(c, t[best], Why.NetworkFailing if net_ok else Why.NetworkUnheard)
        # Nothing would ever reset the failures with no unit usable: a network whose units never
        # advertise a usable address of their own would not be dialled again.
        return self._pick(c, t[net], Why.NoNode) if net_ok else c

    def ask(self, t: Sequence[AdvSlot], unit: int) -> bool:
        """ "Connect via" on the page: the next attempt, once, whatever the signal, the failures or a
        cool-down say."""
        for s in t:
            if (s.used and s.network) if unit < 0 else (node_advert(s) and s.unit == unit):
                self._forced = unit
                self._failures = 0
                return True
        return False

    def dial(self, c: Choice) -> None:
        """The attempt about to start, with what choose() just returned."""
        self._forced = NO_UNIT
        self._dialled = c.any
        self._target = Via(c.via.addr, c.via.type, c.via.unit)

    def after_attempt(self, a: Attempt, now: int) -> NodePolicy.Outcome:
        o = NodePolicy.Outcome()
        if not self._dialled:  # a scan that found nothing
            return o
        self._dialled = False
        if self._target.unit >= 0:
            self._failures = 0  # whatever came of it: the network address next
            if not a.lasting and cools(a):
                self._cool_unit(self._target.unit, now)
                o.cooled = True
            return o
        # A request or the network's refusal of the key says nothing of the address.
        if a.end not in (End.Asked, End.Refused) and not a.lasting and self._failures < 255:
            self._failures += 1
        return o

    def on_lasting(self) -> None:
        self._failures = 0

    def on_node_info(self, unit: int) -> bool:
        """True when the unit answering is not the one the advertisement named; keys are
        network-wide, so the session is kept, but that advertisement is not trusted again."""
        if not self._dialled or self._target.unit < 0 or self._target.unit == unit:
            return False
        self._distrusted.add(self._target.unit)
        return True

    def target(self) -> Via:
        return self._target

    def network_failures(self) -> int:
        return self._failures

    @staticmethod
    def _pick(c: Choice, s: AdvSlot, why: Why) -> Choice:
        c.any = True
        c.why = why
        c.via = Via(bytes(s.addr[:6]), s.addr_type, -1 if s.network else s.unit)
        c.rssi = s.rssi
        return c

    def _cool_unit(self, unit: int, now: int) -> None:
        """A full list gives up the cool-down ending first."""
        slot = self._cool[0]
        for c in self._cool:
            if c.unit == unit:
                slot = c
                break
            if slot.unit >= 0 and (c.unit < 0 or (now - c.at) & _U32 > (now - slot.at) & _U32):
                slot = c
        slot.unit = unit
        slot.at = now
