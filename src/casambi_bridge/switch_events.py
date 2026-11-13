"""Casambi switches and inputs, as events: what a person did, from the invocation frames the mesh
carries (invocation.py). A wall switch or remote sends a button event to its own unit, byte 0 bit 7
set while the button is down; a unit with a wired input sends an input event. Home Assistant gets
each as an event entity (ha_mqtt.py), and /api/status lists the last ones.

Only the radio thread feeds the tracker: the main session's and the standby's frames pass the same
copy filter first, so a press the mesh floods, or both sessions hear, is one press here.
"""

from __future__ import annotations

from dataclasses import dataclass

from .invocation import BUTTON_EVENT_OP, BUTTON_TARGET, INPUT_TARGET, NOTIFY_INPUT_OP, Frame

# Held this long or more, a release is a long one.
LONG_PRESS_MS = 500
# A press not released within this is forgotten: its release was lost (a drop, a missed frame).
PRESS_MAX_MS = 60000
# release: one whose press was not heard, so its length is unknown.
BUTTON_EVENTS = ("press", "short_release", "long_release", "release")
INPUT_EVENTS = ("input",)
_U32 = 0xFFFFFFFF


@dataclass
class Event:
    unit: int  # the switch's or the input's own unit
    kind: str  # "button" or "input"
    index: int  # 0..7: which button, which input
    type: str  # one of BUTTON_EVENTS or INPUT_EVENTS
    at: int  # millis
    held_ms: int = -1  # a release: since the press; -1 otherwise
    payload: str = ""  # an input's bytes, hex: their meaning is not public


def decode(f: Frame) -> tuple[str, int, int, bytes] | None:
    """(kind, unit, index, payload) for a button or input event; None for any other frame."""
    target_type, unit = f.target & 0xFF, f.target >> 8
    payload = bytes(f.payload[: f.len])
    if target_type == BUTTON_TARGET and BUTTON_EVENT_OP <= f.opcode < BUTTON_EVENT_OP + 8 and payload:
        return "button", unit, f.opcode - BUTTON_EVENT_OP, payload
    if target_type == INPUT_TARGET and NOTIFY_INPUT_OP <= f.opcode < NOTIFY_INPUT_OP + 8:
        return "input", unit, f.opcode - NOTIFY_INPUT_OP, payload
    return None


class Tracker:
    """Presses and releases into press, short_release and long_release; the radio thread's alone."""

    def __init__(self) -> None:
        # (unit, button): (when it was pressed, the frame's origin: the switch's own counter in it)
        self._down: dict[tuple[int, int], tuple[int, int]] = {}

    def feed(self, f: Frame, at: int) -> Event | None:
        got = decode(f)
        if got is None:
            return None
        kind, unit, index, payload = got
        if kind == "input":
            return Event(unit, kind, index, "input", at, payload=payload.hex())
        key = (unit, index)
        for k in [k for k, (t, _o) in self._down.items() if (at - t) & _U32 > PRESS_MAX_MS]:
            del self._down[k]
        down = self._down.get(key)
        if payload[0] & 0x80:
            if down is not None and down[1] == f.origin:
                return None  # the same press again (a copy outside the filter's window)
            # A new press: the switch counted it anew, and the last one's release was lost.
            self._down[key] = (at, f.origin)
            return Event(unit, kind, index, "press", at)
        self._down.pop(key, None)
        if down is None:
            return Event(unit, kind, index, "release", at)
        held = (at - down[0]) & _U32
        return Event(
            unit, kind, index, "long_release" if held >= LONG_PRESS_MS else "short_release", at, held
        )
