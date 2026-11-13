"""What the scans heard, one slot per advertiser address: the page's list and what to dial."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

_U32 = 0xFFFFFFFF

# A row heard this recently is current; older, its signal starts over.
FRESH_MS = 30000


@dataclass
class AdvSlot:
    text: str = ""
    addr: bytes = bytes(6)  # least significant byte first
    addr_type: int = 0
    rssi: int = 0  # smoothed
    samples: int = 0
    unit: int = 0
    len: int = 0  # manufacturer data after the company id
    protocol: int = 0
    network: bool = False  # at the network's own address
    connectable: bool = False
    used: bool = False
    seen: int = 0
    scan_responses: int = 0  # answers to this bridge's scan requests in the last active survey


def slot_for(table: Sequence[AdvSlot], text: str, now: int) -> AdvSlot | None:
    """Its own slot, else a free one, else the unit heard longest ago (never the network's), cleared."""
    now &= _U32
    for s in table:
        if s.used and s.text == text:
            return s
    pick: AdvSlot | None = None
    for s in table:
        if not s.used:
            pick = s
            break
        if not s.network and (pick is None or (now - s.seen) & _U32 > (now - pick.seen) & _U32):
            pick = s
    if pick is not None:
        vars(pick).update(vars(AdvSlot(text=text, used=True)))
    return pick


def note_rssi(s: AdvSlot, sample: int, now: int) -> None:
    """A quarter of each new report, rounded: one fade does not reorder the units."""
    now &= _U32
    if s.samples == 0 or (now - s.seen) & _U32 > FRESH_MS:
        s.rssi = sample
        s.samples = 1
    else:
        s.rssi = int((3 * s.rssi + sample - 2) / 4)  # C division: toward zero, where // floors
        if s.samples < 255:
            s.samples += 1
    s.seen = now
