"""State bits and light commands. The CBU-TED expectations come from casambi-bt 0.4.0b5's
setStateFromBytes/getStateAsBytes on the same fixture definition; the fixture layouts are the published
Casambi ones for each model."""

from __future__ import annotations

import math

from casambi_bridge.casambi_model import (
    MAX_STATE,
    Control,
    ControlType,
    Expect,
    FixtureType,
    LightCommand,
    LightKind,
    Network,
    Unit,
    apply_sent_state,
    battery_percent,
    battery_raw,
    default_state,
    expect_of,
    from_brightness,
    get_bits,
    is_light,
    light_kind,
    overheat_raw,
    plan_group,
    plan_light,
    plan_scene,
    reached,
    read_only_prefix,
    set_bits,
    to_brightness,
    unit_is_on,
)
from casambi_bridge.casambi_protocol import OpCode, TargetKind


def ted() -> FixtureType:  # CBU-TED: a 2-bit read-only overheat flag, then an 8-bit dimmer
    return FixtureType(
        id=526,
        state_len=2,
        control=[Control(ControlType.Overheat, 0, 2, 0, True), Control(ControlType.Dimmer, 2, 8, 255, False)],
    )


def two_channel() -> FixtureType:  # CBU-PWM4 2xDIM
    return FixtureType(
        id=4031,
        state_len=2,
        control=[
            Control(ControlType.Dimmer, 0, 8, 255, False),
            Control(ControlType.Dimmer, 8, 8, 255, False),
        ],
    )


def relay() -> FixtureType:  # CBU-ASD RELAY
    return FixtureType(id=5678, state_len=1, control=[Control(ControlType.OnOff, 0, 1, 1, False)])


def battery_switch() -> FixtureType:  # Xpress: battery and revision, nothing to light
    return FixtureType(
        id=239,
        state_len=3,
        control=[Control(ControlType.Battery, 0, 8, 0, True), Control(ControlType.Other, 8, 16, 0, True)],
    )


def unit(id: int, raw: list[int], on: bool = True) -> Unit:
    return Unit(
        device_id=id,
        type=0,
        reported=True,
        heard=True,
        online=True,
        on=on,
        raw=bytearray(bytes(raw).ljust(MAX_STATE, b"\0")),
    )


def test_bits_read_and_write_across_a_byte_boundary() -> None:
    raw = bytes([0x02, 0x01])
    assert get_bits(raw, 2, 2, 8) == 64  # the library's ted_parsed_dimmer
    assert get_bits(raw, 2, 0, 2) == 2
    out = bytearray([0x02, 0x01])
    set_bits(out, 2, 2, 8, 200)
    assert out[0] == 0x22  # the library's ted_state_dimmer200: 2203
    assert out[1] == 0x03


def test_bits_never_write_past_the_state() -> None:
    raw = bytearray([0, 0, 0xAA])
    set_bits(raw, 2, 12, 8, 0xFF)
    assert raw[1] == 0xF0
    assert raw[2] == 0xAA
    assert get_bits(raw, 2, 12, 8) == 0x0F


def test_light_kinds() -> None:
    assert light_kind(ted()) == LightKind.Dimmer
    assert light_kind(two_channel()) == LightKind.Channels
    assert light_kind(relay()) == LightKind.OnOff
    assert light_kind(battery_switch()) == LightKind.None_


def test_default_state_from_the_fixture() -> None:
    out = default_state(two_channel())
    assert out[0] == 0xFF  # the library's defaults_2xdim: ffff
    assert out[1] == 0xFF
    out = default_state(ted())
    assert get_bits(out, 2, 2, 8) == 255
    assert get_bits(out, 2, 0, 2) == 0


def nearest(v: int, from_max: int, to_max: int) -> int:
    """The rankjie fork's rule: round to the nearest step of the other scale."""
    return (v * to_max + from_max // 2) // from_max


def test_brightness_scales_to_the_nearest_step() -> None:
    for length in range(1, 17):
        top = (1 << length) - 1
        for v in range(top + 1):
            assert to_brightness(v, length) == nearest(v, top, 255) & 0xFF
        for b in range(256):
            assert from_brightness(b, length) == nearest(b, 255, top) & 0xFFFFFFFF
    for v in range(256):
        assert to_brightness(v, 8) == v
        assert from_brightness(v, 8) == v
    assert to_brightness(65535, 16) == 255
    assert to_brightness(0, 16) == 0
    assert from_brightness(255, 16) == 65535
    assert to_brightness(15, 4) == 255
    assert to_brightness(8, 4) == 136
    assert from_brightness(255, 4) == 15
    assert to_brightness(1, 1) == 255
    assert from_brightness(128, 1) == 1
    assert from_brightness(127, 1) == 0
    assert to_brightness(0xFFFFFFFF, 32) == 255
    assert from_brightness(255, 32) == 0xFFFFFFFF


def test_is_on_needs_the_flag_and_a_level() -> None:
    t = ted()
    assert unit_is_on(unit(1, [0x22, 0x03]), t)
    assert not unit_is_on(unit(1, [0x22, 0x03], False), t)
    assert not unit_is_on(unit(1, [0x02, 0x00]), t)
    assert unit_is_on(unit(1, [0x01]), relay())
    assert not unit_is_on(unit(1, [0x00]), relay())
    # Several dimmers: any one lit, as each channel's light reads, not one chosen channel.
    assert unit_is_on(unit(3, [0x00, 0x20]), two_channel())
    assert unit_is_on(unit(3, [0x20, 0x00]), two_channel())
    assert not unit_is_on(unit(3, [0x00, 0x00]), two_channel())
    assert not unit_is_on(unit(3, [0x00, 0x20], False), two_channel())
    assert unit_is_on(unit(9, [0x63, 0, 0]), battery_switch())  # nothing to light: the flag


def test_brightness_zeroes_read_only_bits() -> None:
    """The official app 3.21.1 zeroes the bits below the first writable control in every SetState; the
    tracked state keeps the unit's own overheat value until it reports again."""
    t = ted()
    u = unit(12, [0x02, 0x01])
    a = plan_light(u, t, -1, LightCommand(True, 200))
    assert a.valid and a.state
    assert a.op == OpCode.SetState
    assert a.target.id == 12
    assert a.len == 2
    assert a.payload[0] == 0x20
    assert a.payload[1] == 0x03
    apply_sent_state(u, t, a)
    assert overheat_raw(u, t) == 2
    assert to_brightness(get_bits(u.raw, t.state_len, 2, 8), 8) == 200
    assert read_only_prefix(t) == 2
    assert read_only_prefix(two_channel()) == 0


def test_on_without_brightness_restores_the_last_level() -> None:
    a = plan_light(unit(12, [0x02, 0x00], False), ted(), -1, LightCommand(True, -1))
    assert a.op == OpCode.SetLevel
    assert a.len == 2
    assert a.payload[0] == 0xFF
    assert a.payload[1] == 0x05
    assert not a.state


def test_off_is_level_zero_for_a_dimmer_and_state_for_a_switch() -> None:
    a = plan_light(unit(12, [0x22, 0x03]), ted(), -1, LightCommand(False, -1))
    assert a.op == OpCode.SetLevel
    assert a.len == 1
    assert a.payload[0] == 0x00
    a = plan_light(unit(12, [0x22, 0x03]), ted(), -1, LightCommand(True, 0))
    assert a.op == OpCode.SetLevel
    assert a.payload[0] == 0x00
    a = plan_light(unit(4, [0x01]), relay(), -1, LightCommand(False, -1))
    assert a.op == OpCode.SetState
    assert a.payload[0] == 0x00
    a = plan_light(unit(4, [0x00], False), relay(), -1, LightCommand(True, 128))
    assert a.op == OpCode.SetLevel  # a switch has no level to set: plain turn-on


def test_a_channel_changes_only_its_own_bits() -> None:
    t = two_channel()
    a = plan_light(unit(3, [0x10, 0x20]), t, 1, LightCommand(True, 0x80))
    assert a.op == OpCode.SetState
    assert a.payload[0] == 0x10
    assert a.payload[1] == 0x80
    a = plan_light(unit(3, [0x10, 0x20]), t, 0, LightCommand(False, -1))
    assert a.payload[0] == 0x00
    assert a.payload[1] == 0x20


def test_a_channel_turned_on_keeps_its_level_or_goes_full() -> None:
    t = two_channel()
    a = plan_light(unit(3, [0x40, 0x00]), t, 0, LightCommand(True, -1))
    assert a.payload[0] == 0x40
    a = plan_light(unit(3, [0x40, 0x00]), t, 1, LightCommand(True, -1))
    assert a.payload[1] == 0xFF
    assert not plan_light(unit(3, [0, 0]), t, 2, LightCommand(True, -1)).valid


def test_a_channel_never_reported_starts_from_zeros() -> None:
    """casambi-bt's setControlValue starts from zeros; getStateAsBytes fills unset controls with defaults."""
    u = unit(3, [0, 0])
    u.reported = False
    a = plan_light(u, two_channel(), 0, LightCommand(True, 0x10))
    assert a.payload[0] == 0x10
    assert a.payload[1] == 0x00


def test_a_whole_unit_never_reported_starts_from_its_defaults() -> None:
    t = ted()
    t.control[0].def_ = 1
    u = unit(12, [0, 0])
    u.reported = False
    a = plan_light(u, t, -1, LightCommand(True, 200))
    assert a.payload[0] == 0x20  # the read-only default is not sent: zeroed, as the app does
    assert a.payload[1] == 0x03


def test_consecutive_channel_commands_build_on_each_other() -> None:
    t = two_channel()
    u = unit(3, [0x00, 0x00], False)
    apply_sent_state(u, t, plan_light(u, t, 0, LightCommand(True, 0x30)))
    assert u.on
    apply_sent_state(u, t, plan_light(u, t, 1, LightCommand(True, 0x60)))
    assert u.raw[0] == 0x30
    assert u.raw[1] == 0x60
    apply_sent_state(u, t, plan_light(u, t, 0, LightCommand(False, -1)))
    apply_sent_state(u, t, plan_light(u, t, 1, LightCommand(False, -1)))
    assert not u.on


def test_level_commands_leave_the_local_state_alone() -> None:
    t = ted()
    u = unit(12, [0x22, 0x03])
    apply_sent_state(u, t, plan_light(u, t, -1, LightCommand(False, -1)))
    assert u.on
    assert u.raw[0] == 0x22


def test_a_unit_with_nothing_to_light_gets_no_command() -> None:
    """The integration makes no light of it, so neither a level nor a state goes to it."""
    u = unit(9, [0x50, 0x01, 0x00])
    assert not plan_light(u, battery_switch(), -1, LightCommand(True, -1)).valid
    assert not plan_light(u, battery_switch(), -1, LightCommand(True, 128)).valid
    assert not plan_light(u, battery_switch(), -1, LightCommand(False, -1)).valid


def test_is_light_names_what_a_command_can_reach() -> None:
    """Checked before the page says sent: exactly what plan_light will make a command of."""
    n = Network(types=[ted(), two_channel(), relay(), battery_switch()])
    for i in range(5):
        u = unit(i + 1, [])
        u.type = i if i < 4 else -1  # unit 5: a type the cloud did not have
        n.units.append(u)
    assert not is_light(n, 9, -1)
    assert not is_light(n, 5, -1)
    assert not is_light(n, 4, -1)
    assert is_light(n, 1, -1)
    assert is_light(n, 1, 0)
    assert not is_light(n, 1, 1)
    assert is_light(n, 2, -1)
    assert is_light(n, 2, 1)
    assert not is_light(n, 2, 2)
    assert is_light(n, 3, -1)
    assert not is_light(n, 3, 0)
    for i in range(4):
        for ch in range(-1, 3):
            u = n.units[i]
            t = n.type_of(u)
            assert t is not None
            assert plan_light(u, t, ch, LightCommand(True, -1)).valid == is_light(n, u.device_id, ch)


def app_battery(raw: int) -> int:
    """The rankjie fork's battery_percentage (Android 3.21 mf3.C2): floor((203 - v) / 34 * 10 + 0.5) into
    the app's curve, v clamped to 169..203."""
    curve = (100, 96, 88, 79, 68, 57, 46, 35, 24, 12, 1)
    v = float(169 if raw < 169 else 203 if raw > 203 else raw)
    return curve[int(math.floor((203 - v) / 34 * 10 + 0.5))]


def test_battery_percent_follows_the_app() -> None:
    assert battery_percent(0) == -1
    for raw in (1, 57, 99, 100):
        assert battery_percent(raw) == raw
    for raw in range(101, 256):
        assert battery_percent(raw) == app_battery(raw)
    assert battery_percent(101) == 1
    assert battery_percent(169) == 1
    assert battery_percent(186) == 57
    assert battery_percent(203) == 100
    assert battery_percent(250) == 100


def test_read_only_controls_read_back() -> None:
    assert overheat_raw(unit(12, [0x22, 0x03]), ted()) == 2
    assert overheat_raw(unit(12, [0x21, 0x03]), ted()) == 1
    assert battery_raw(unit(12, [0x22, 0x03]), ted()) == -1
    assert battery_raw(unit(9, [0xBA, 0x01, 0x00]), battery_switch()) == 0xBA
    assert overheat_raw(unit(9, [0xBA, 0x01, 0x00]), battery_switch()) == -1
    u = unit(12, [0x22, 0x03])
    u.heard = False  # an echo of a sent state is not a reading
    assert overheat_raw(u, ted()) == -1


def test_what_a_command_should_leave_reported() -> None:
    t = ted()
    e = expect_of(plan_light(unit(12, [0x22, 0x03]), t, -1, LightCommand(False, -1)))
    assert e.kind == Expect.Kind.Off
    e = expect_of(plan_light(unit(12, [0x02, 0x00], False), t, -1, LightCommand(True, -1)))
    assert e.kind == Expect.Kind.On
    e = expect_of(plan_light(unit(12, [0x02, 0x00]), t, -1, LightCommand(True, 200)))
    assert e.kind == Expect.Kind.State
    assert e.state[0] == 0x20  # read-only bits are not compared (reached())
    assert e.state[1] == 0x03


def test_reached_off_and_on() -> None:
    off, on = Expect(Expect.Kind.Off), Expect(Expect.Kind.On)
    assert reached(unit(12, [0x02, 0x00], False), ted(), off)
    assert not reached(unit(12, [0x02, 0x00], False), ted(), on)
    assert reached(unit(12, [0x22, 0x03]), ted(), on)
    assert not reached(unit(12, [0x22, 0x03]), ted(), off)
    assert reached(unit(4, [0x01]), relay(), on)
    assert reached(unit(4, [0x00]), relay(), off)
    assert not reached(unit(4, [0x00]), relay(), on)


def test_reached_a_state_compares_every_light_control() -> None:
    two = two_channel()
    e = expect_of(plan_light(unit(3, [0x10, 0x20]), two, 1, LightCommand(True, 0x80)))
    assert not reached(unit(3, [0x10, 0x20]), two, e)
    assert reached(unit(3, [0x10, 0x80]), two, e)
    assert not reached(unit(3, [0x11, 0x80]), two, e)
    dim = expect_of(plan_light(unit(12, [0x02, 0x01]), ted(), -1, LightCommand(True, 200)))
    assert reached(unit(12, [0x21, 0x03]), ted(), dim)  # the overheat bits moved
    assert not reached(unit(12, [0x22, 0x02]), ted(), dim)


def test_a_group_or_every_unit_is_one_level_operation() -> None:
    """casambi-bt's setLevel and turnOn on a Group, or on None (every unit), as casambi-bt-hass's group
    lights call them."""
    a = plan_group(TargetKind.Group, 3, LightCommand(True, -1))
    assert a.valid
    assert not a.state
    assert a.op == OpCode.SetLevel
    assert a.target.code() == 0x0302
    assert a.len == 2
    assert a.payload[0] == 0xFF
    assert a.payload[1] == 0x05
    assert expect_of(a).kind == Expect.Kind.On
    a = plan_group(TargetKind.Group, 3, LightCommand(True, 128))
    assert a.len == 1
    assert a.payload[0] == 0x80
    level = expect_of(a)
    assert level.kind == Expect.Kind.Level
    assert level.level == 128
    a = plan_group(TargetKind.All, 0, LightCommand(False, -1))
    assert a.target.code() == 0
    assert a.len == 1
    assert a.payload[0] == 0x00
    assert expect_of(a).kind == Expect.Kind.Off
    a = plan_group(TargetKind.All, 0, LightCommand(True, 0))
    assert a.payload[0] == 0x00
    assert expect_of(a).kind == Expect.Kind.Off


def ted_at(level: int, on: bool = True) -> Unit:
    u = unit(12, [0x02, 0x00], on)  # overheat 2
    set_bits(u.raw, 2, 2, 8, level)
    return u


def test_reached_a_level_within_two_steps() -> None:
    e = expect_of(plan_group(TargetKind.Group, 3, LightCommand(True, 200)))
    for level in (198, 199, 200, 201, 202):
        assert reached(ted_at(level), ted(), e)
    assert not reached(ted_at(197), ted(), e)
    assert not reached(ted_at(203), ted(), e)
    assert not reached(ted_at(200, False), ted(), e)
    # Without exactly one dimmer there is no single level to compare: on is enough.
    assert reached(unit(3, [0x10, 0x20]), two_channel(), e)
    assert not reached(unit(3, [0x10, 0x20], False), two_channel(), e)
    assert reached(unit(4, [0x01]), relay(), e)


def test_scene_recall() -> None:
    a = plan_scene(11)
    assert a.op == OpCode.SetLevel
    assert a.target.kind == TargetKind.Scene
    assert a.target.code() == 0x0B04
    assert a.payload[0] == 0xFF
