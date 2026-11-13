"""Faults the units report about themselves, held long enough for an hourly monitor to see them: an
overheat flag, a low battery, a problem in the unit's own condition byte (docs/api.md, "Fixture
faults").

Units report their state when it changes, and the radio thread writes it into the model. The
service's main loop calls observe() twice a second, so a flag raised for a second is caught even
when it is gone before anyone asks; report() then gives what is active now and what was active
within the caller's window. Only this run is remembered: a unit that is still at fault reports it
again in the state burst of the next session.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field

from .casambi_model import (
    ControlType,
    FixtureType,
    Network,
    Unit,
    battery_percent,
    battery_raw,
    nth_control,
    overheat_raw,
)
from .casambi_protocol import condition_name, condition_problem

OVERHEAT = "overheat"
BATTERY_LOW = "battery_low"
CONDITION = "condition"
KINDS = (OVERHEAT, BATTERY_LOW, CONDITION)

# At or below this a battery is reported low. The official app shows the percentage and leaves the
# judgement to the user; a coin cell in a wall switch has weeks left at 20 %.
BATTERY_LOW_PERCENT = 20
# A condition byte of 40 alone is a power failure: what a light cut at the wall says, which is not a
# fault of the fixture.
_POWER_FAILURE = 0x40
# An episode that ended this long ago is forgotten.
KEEP_MS = 24 * 60 * 60 * 1000


@dataclass
class Fault:
    kind: str
    unit: int
    name: str
    detail: str  # what the unit reported, in words: "battery 12 %", "overheat flag set"
    active: bool  # still reported now
    first_ms: int  # uptime when this episode began
    last_ms: int  # uptime when it was last seen


@dataclass
class Check:
    kind: str
    watched: int = 0  # units that carry what this check reads
    reported: int = 0  # of those, units with a reading this run
    faults: list[Fault] = field(default_factory=list)

    @property
    def determined(self) -> bool:
        """Nothing to watch, or something was read: otherwise silence would say nothing."""
        return self.watched == 0 or self.reported > 0

    @property
    def ok(self) -> bool:
        return self.determined and not self.faults


@dataclass
class Reading:
    kind: str
    unit: int
    name: str
    read: bool  # the unit gave a reading this check can judge
    faulty: bool
    detail: str


def _has(t: FixtureType, kind: ControlType) -> bool:
    return nth_control(t, kind, 0) is not None


def readings(net: Network) -> list[Reading]:
    """Every unit's reading for each check that applies to it. The caller holds mesh.model_lock."""
    out: list[Reading] = []
    for u in net.units:
        t = net.type_of(u)
        if t is not None and _has(t, ControlType.Overheat):
            out.append(_overheat(u, t))
        if t is not None and _has(t, ControlType.Battery):
            out.append(_battery(u, t))
        out.append(_condition(u))
    return out


def _overheat(u: Unit, t: FixtureType) -> Reading:
    raw = overheat_raw(u, t)
    # An offline unit is unpowered: its last flag is stale, and it cannot be overheating.
    read = raw >= 0 and u.online
    return Reading(OVERHEAT, u.device_id, u.name, read, read and raw > 0, "overheat flag set")


def _battery(u: Unit, t: FixtureType) -> Reading:
    # Battery devices sleep and read offline between presses: the last reading stands.
    raw = battery_raw(u, t)
    pct = battery_percent(raw) if raw >= 0 else -1
    read = pct >= 0
    return Reading(
        BATTERY_LOW, u.device_id, u.name, read, read and pct <= BATTERY_LOW_PERCENT, f"battery {pct} %"
    )


def _condition(u: Unit) -> Reading:
    read = u.heard and u.online
    faulty = read and u.con != _POWER_FAILURE and condition_problem(u.con)
    return Reading(CONDITION, u.device_id, u.name, read, faulty, f"condition: {condition_name(u.con)}")


class Watch:
    """Safe from any thread: the main loop observes, web threads report."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._episodes: dict[tuple[str, int], Fault] = {}
        self._counts: dict[str, tuple[int, int]] = {}  # kind: (watched, reported)
        self._observed = False

    def observe(self, rs: list[Reading], now_ms: int) -> None:
        counts: dict[str, list[int]] = {k: [0, 0] for k in KINDS}
        with self._lock:
            for r in rs:
                c = counts[r.kind]
                c[0] += 1
                c[1] += 1 if r.read else 0
                key = (r.kind, r.unit)
                e = self._episodes.get(key)
                if r.faulty:
                    if e is None or not e.active:
                        e = Fault(r.kind, r.unit, r.name, r.detail, True, now_ms, now_ms)
                        self._episodes[key] = e
                    e.active, e.last_ms, e.detail = True, now_ms, r.detail
                elif e is not None and e.active:
                    # Cleared, or no longer readable (an overheated light switched off at the wall):
                    # either way not seen now; it still counts until it is older than the window.
                    e.active = False
            for key in [
                k for k, e in self._episodes.items() if not e.active and now_ms - e.last_ms > KEEP_MS
            ]:
                del self._episodes[key]
            self._counts = {k: (v[0], v[1]) for k, v in counts.items()}
            self._observed = True

    def report(self, now_ms: int, within_ms: int, kinds: tuple[str, ...] = KINDS) -> list[Check] | None:
        """None before the first observation. A fault counts while active, or when it was last seen
        within within_ms."""
        with self._lock:
            if not self._observed:
                return None
            out = []
            for k in kinds:
                watched, reported = self._counts.get(k, (0, 0))
                faults = sorted(
                    (
                        Fault(**vars(e))
                        for (kind, _), e in self._episodes.items()
                        if kind == k and (e.active or now_ms - e.last_ms <= within_ms)
                    ),
                    key=lambda f: (not f.active, f.unit),
                )
                out.append(Check(k, watched, reported, faults))
            return out
