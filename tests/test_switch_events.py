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


def test_decode_buttons_and_inputs() -> None:
    assert decode(button(33, 2, True)) == ("button", 33, 2, b"\x80\x00")
    f = Frame(0, NOTIFY_INPUT_OP + 1, 0x0C01, 12 << 8 | INPUT_TARGET, 0, -1, b"\x01", 1, 5)
    assert decode(f) == ("input", 12, 1, b"\x01")
    other = Frame(0, 7, 0x0C01, 12 << 8 | 0x01, 0, -1, b"\x01", 1, 5)
    assert decode(other) is None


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
    doc = json.loads(ha.event_config(u, None, "button", 0, ha.Bridge("b1", "host")))
    assert doc["name"] == "Button 1" and doc["device_class"] == "button"
    assert doc["state_topic"] == "casambi/unit/33/button/1"
    assert doc["event_types"] == ["press", "short_release", "long_release", "release"]
    assert doc["availability"] == [{"topic": topics.AVAILABILITY}]
    assert doc["device"]["identifiers"] == ["casambi_0a1b2c"]
    payload = json.loads(ha.event_payload(Event(33, "button", 0, "long_release", 0, held_ms=812)))
    assert payload == {"event_type": "long_release", "held_ms": 812}
