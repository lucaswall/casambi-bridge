"""Fixture faults: overheat, low battery and a problem condition, held for a monitor's window."""

from __future__ import annotations

from casambi_bridge.casambi_model import Control, ControlType, FixtureType, Network, Unit, set_bits
from casambi_bridge.fixture_health import BATTERY_LOW, CONDITION, OVERHEAT, Watch, readings

HOUR = 3600 * 1000

# Synthetic fixtures, as the real ones lay their controls out: a dimmer with a 2-bit overheat flag,
# and a battery switch.
DIMMER = FixtureType(
    id=1,
    model="Dim",
    state_len=2,
    control=[Control(ControlType.Overheat, 0, 2, 0, True), Control(ControlType.Dimmer, 2, 8, 255, False)],
)
SWITCH = FixtureType(
    id=2,
    model="Switch",
    state_len=3,
    control=[Control(ControlType.Battery, 0, 8, 0, True), Control(ControlType.Other, 8, 16, 0, True)],
)


def network() -> Network:
    lamp = Unit(device_id=12, name="Ceiling", type=0, reported=True, heard=True, online=True, on=True)
    switch = Unit(device_id=33, name="Switch", type=1, reported=True, heard=True, online=False)
    set_bits(switch.raw, SWITCH.state_len, 0, 8, 99)
    return Network(
        id="n",
        name="t",
        revision=1,
        protocol=10,
        key=b"\x01" * 16,
        types=[DIMMER, SWITCH],
        units=[lamp, switch],
    )


def overheat(net: Network, v: int) -> None:
    set_bits(net.units[0].raw, DIMMER.state_len, 0, 2, v)


def battery(net: Network, percent: int) -> None:
    set_bits(net.units[1].raw, SWITCH.state_len, 0, 8, percent)


def check(w: Watch, now: int, kind: str, within: int = HOUR):  # type: ignore[no-untyped-def]
    got = w.report(now, within, (kind,))
    assert got is not None
    return got[0]


def test_nothing_wrong_is_ok_and_determined() -> None:
    net, w = network(), Watch()
    w.observe(readings(net), 1000)
    for kind in (OVERHEAT, BATTERY_LOW, CONDITION):
        c = check(w, 1000, kind)
        assert c.ok and c.determined, kind


def test_an_overheat_flag_is_a_fault_and_is_held_after_it_clears() -> None:
    net, w = network(), Watch()
    overheat(net, 1)
    w.observe(readings(net), 1000)
    c = check(w, 1000, OVERHEAT)
    assert not c.ok and [(f.unit, f.active) for f in c.faults] == [(12, True)]
    overheat(net, 0)
    w.observe(readings(net), 2000)
    # Cleared a second later, still reported to a monitor that asks within the hour...
    c = check(w, 2000 + HOUR - 1001, OVERHEAT)
    assert [(f.unit, f.active) for f in c.faults] == [(12, False)]
    # ...and gone after it.
    assert check(w, 2000 + HOUR, OVERHEAT).ok


def test_an_offline_light_is_never_overheating() -> None:
    net, w = network(), Watch()
    overheat(net, 1)
    net.units[0].online = False
    w.observe(readings(net), 1000)
    assert check(w, 1000, OVERHEAT).faults == []


def test_a_low_battery_is_read_from_a_sleeping_switch() -> None:
    net, w = network(), Watch()
    battery(net, 12)  # the switch reads offline between presses
    w.observe(readings(net), 1000)
    c = check(w, 1000, BATTERY_LOW)
    assert [(f.unit, f.detail, f.active) for f in c.faults] == [(33, "battery 12 %", True)]
    battery(net, 99)
    w.observe(readings(net), 2000)
    assert check(w, 2000, BATTERY_LOW, within=0).ok


def test_the_threshold_is_20_percent() -> None:
    net, w = network(), Watch()
    battery(net, 21)
    w.observe(readings(net), 1000)
    assert check(w, 1000, BATTERY_LOW).ok
    battery(net, 20)
    w.observe(readings(net), 2000)
    assert not check(w, 2000, BATTERY_LOW).ok


def test_a_problem_condition_but_not_a_power_failure() -> None:
    net, w = network(), Watch()
    net.units[0].con = 0x40  # what a light cut at the wall says
    w.observe(readings(net), 1000)
    assert check(w, 1000, CONDITION).ok
    net.units[0].con = 0x82  # a condition status the app flags
    w.observe(readings(net), 2000)
    assert [f.unit for f in check(w, 2000, CONDITION).faults] == [12]


def test_units_not_yet_read_leave_the_check_undetermined() -> None:
    net, w = network(), Watch()
    assert w.report(0, HOUR) is None  # nothing observed yet
    for u in net.units:
        u.heard = u.reported = False
    w.observe(readings(net), 1000)
    c = check(w, 1000, OVERHEAT)
    assert not c.determined and not c.ok and c.watched == 1 and c.reported == 0


def test_a_network_without_a_control_has_nothing_to_watch() -> None:
    net, w = network(), Watch()
    net.units.pop(1)  # no battery unit left
    w.observe(readings(net), 1000)
    c = check(w, 1000, BATTERY_LOW)
    assert c.ok and c.determined and c.watched == 0
