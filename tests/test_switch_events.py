"""Switch and input events: decoding the frames, presses into releases, one event per press."""

from __future__ import annotations

import json

import pytest

from casambi_bridge import ha_discovery as ha
from casambi_bridge import mesh, topics
from casambi_bridge.casambi_model import Network, Unit
from casambi_bridge.invocation import BUTTON_EVENT_OP, BUTTON_TARGET, INPUT_TARGET, NOTIFY_INPUT_OP, Frame
from casambi_bridge.switch_events import LONG_PRESS_MS, Event, Tracker, decode


def button(unit: int, n: int, down: bool, origin: int = 0x2101) -> Frame:
    payload = bytes([0x80 if down else 0x00, 0x00])
    return Frame(0, BUTTON_EVENT_OP + n, origin, unit << 8 | BUTTON_TARGET, 0, -1, payload, len(payload), 5)


def test_decode_buttons_a_switch_sends_itself() -> None:
    assert decode(button(33, 2, True)) == ("button", 33, 2, b"\x80\x00")
    # A notify-input frame is not a person's: the light the button controls answering the switch.
    f = Frame(0, NOTIFY_INPUT_OP + 2, 0x0221, 33 << 8 | INPUT_TARGET, 4, -1, b"\x02\x0a", 2, 2)
    assert decode(f) is None
    # A button event naming a unit that did not send it is no press of that unit.
    assert decode(button(33, 2, True, origin=0x0221)) is None
    other = Frame(0, 7, 0x0C01, 12 << 8 | 0x01, 0, -1, b"\x01", 1, 5)
    assert decode(other) is None


def test_the_house_s_xpress_press_as_it_came() -> None:
    """Two frames from the switch to itself, then the light's notify-input (2026-11-13)."""
    t = Tracker()
    frames = [
        (Frame(0, 31, 0x217C, 33 << 8 | BUTTON_TARGET, 6, -1, bytes.fromhex("90000200"), 4, 1), 268489),
        (Frame(0, 31, 0x2180, 33 << 8 | BUTTON_TARGET, 10, -1, bytes.fromhex("10000b00"), 4, 1), 268680),
        (Frame(0, 66, 0x0221, 33 << 8 | INPUT_TARGET, 4, -1, bytes.fromhex("020a"), 2, 2), 268788),
    ]
    events = [e for f, at in frames if (e := t.feed(f, at)) is not None]
    assert [(e.unit, e.index + 1, e.type, e.held_ms) for e in events] == [
        (33, 3, "press", -1),
        (33, 3, "short_release", 191),
    ]


def test_presses_become_short_and_long_releases() -> None:
    t = Tracker()
    e = t.feed(button(33, 0, True), 1000)
    assert e is not None and (e.unit, e.kind, e.index, e.type) == (33, "button", 0, "press")
    e = t.feed(button(33, 0, False), 1000 + LONG_PRESS_MS - 1)
    assert e is not None and e.type == "short_release" and e.held_ms == LONG_PRESS_MS - 1
    t.feed(button(33, 0, True), 5000)
    e = t.feed(button(33, 0, False), 5000 + LONG_PRESS_MS)
    assert e is not None and e.type == "long_release"


def test_a_release_without_its_press_is_just_a_release() -> None:
    e = Tracker().feed(button(33, 1, False), 1000)
    assert e is not None and e.type == "release" and e.held_ms == -1


def test_a_lost_release_does_not_swallow_the_next_press() -> None:
    t = Tracker()
    t.feed(button(33, 0, True, origin=0x2101), 1000)  # its release never arrives
    e = t.feed(button(33, 0, True, origin=0x2102), 9000)  # the switch counted a new press
    assert e is not None and e.type == "press"
    e = t.feed(button(33, 0, False, origin=0x2103), 9200)
    assert e is not None and e.type == "short_release" and e.held_ms == 200


def test_a_press_never_released_is_forgotten() -> None:
    from casambi_bridge.switch_events import PRESS_MAX_MS

    t = Tracker()
    t.feed(button(33, 0, True), 1000)
    e = t.feed(button(33, 0, False), 1000 + PRESS_MAX_MS + 1)
    assert e is not None and e.type == "release" and e.held_ms == -1


def test_a_repeated_press_is_one_press() -> None:
    t = Tracker()
    assert t.feed(button(33, 0, True), 1000) is not None
    assert t.feed(button(33, 0, True), 1300) is None


def test_both_sessions_hearing_a_press_make_one_event(monkeypatch: pytest.MonkeyPatch) -> None:
    """The main session and the standby share the copy filter: the second hearing is a copy."""
    from casambi_bridge.invocation import CopyFilter

    monkeypatch.setattr(mesh, "_switch_tracker", Tracker())
    seen: list[Event] = []
    monkeypatch.setattr(mesh, "_switch_listener", seen.append)
    net = Network(
        id="n", name="t", revision=1, protocol=10, key=b"\x01" * 16, units=[Unit(device_id=33, type=-1)]
    )
    main = mesh._Engine(net, "00:00:5e:00:53:01")
    standby = mesh._Engine(net, "00:00:5e:00:53:01", role="standby ")
    standby.copies = main.copies = CopyFilter()
    f = button(33, 0, True)
    for e in (main, standby):
        e.log_frames(_stream(f), mesh.millis())
    assert [(v.unit, v.type) for v in seen] == [(33, "press")]
    assert [v.type for v in mesh.switch_events()][-1:] == ["press"]


def _stream(f: Frame) -> bytes:
    """One invocation frame as the type-7 packet carries it (invocation.parse_invocations)."""
    flags = f.len & 0x3F
    return (
        flags.to_bytes(2, "big")
        + bytes([f.opcode])
        + f.origin.to_bytes(2, "big")
        + f.target.to_bytes(2, "big")
        + f.age.to_bytes(2, "big")
        + f.payload[: f.len]
    )


def test_event_topics_and_ids_are_pinned() -> None:
    assert topics.unit_event_topic(33, "button", 0) == "casambi/unit/33/button/1"
    assert topics.unit_event_uid("0a1b-2c", "input", 1) == "casambi_0a1b2c_input2"


def test_an_event_entity_s_discovery() -> None:
    u = Unit(device_id=33, uuid="0a1b-2c", name="Switch")
    d = ha.event_cmp(u, "button", 0, {})
    assert d["p"] == "event" and d["name"] == "Button 1" and d["device_class"] == "button"
    assert d["state_topic"] == "casambi/unit/33/button/1"
    # Home Assistant's standard button event types (2026.8).
    assert d["event_types"] == ["press_start", "press_end", "long_press_end"]
    assert d["availability_topic"] == topics.AVAILABILITY
    for ours, theirs in (
        ("press", "press_start"),
        ("short_release", "press_end"),
        ("release", "press_end"),
        ("long_release", "long_press_end"),
    ):
        payload = json.loads(ha.event_payload(Event(33, "button", 0, ours, 0, held_ms=812)))
        assert payload == {"event_type": theirs, "held_ms": 812}
