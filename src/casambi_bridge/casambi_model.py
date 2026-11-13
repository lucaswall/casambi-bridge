"""The network as the bridge holds it: fixture types and their controls, units with their last reported
state, scenes, groups, and the one key the session authenticates with."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import IntEnum

from .casambi_protocol import OpCode, Target, TargetKind

MAX_UNITS = 64  # Group.members is a 64-bit mask over units
MAX_TYPES = 16
MAX_SCENES = 32
MAX_GROUPS = 32
MAX_CONTROLS = 8
MAX_STATE = 8
# Text sizes as the firmware's C strings: a stored text holds at most LEN - 1 UTF-8 bytes.
NAME_LEN = 49
UUID_LEN = 37
MODEL_LEN = 33
FIRMWARE_LEN = 12
NETWORK_ID_LEN = 33
MAX_KEY = 32


class ControlType(IntEnum):
    Dimmer = 0
    OnOff = 1
    Battery = 2
    Overheat = 3
    Other = 4


@dataclass(slots=True)
class Control:
    type: ControlType = ControlType.Dimmer
    offset: int = 0  # bits, little-endian across the state bytes
    length: int = 0
    def_: int = 0  # the C++ `def`, a Python keyword
    readonly: bool = False


@dataclass(slots=True)
class FixtureType:
    id: int = 0
    model: str = ""
    state_len: int = 0
    read_only_len: int = -1  # the cloud's readOnlyLength in bits; -1 when the fixture has none
    control: list[Control] = field(default_factory=list)

    @property
    def controls(self) -> int:
        return len(self.control)


@dataclass(slots=True)
class Unit:
    device_id: int = 0
    uuid: str = ""
    name: str = ""
    firmware: str = ""
    type_id: int = 0  # past 16 bits: an EnOcean switch is 200005
    type: int = 0  # index into Network.types, -1 when the cloud had no definition for it
    raw: bytearray = field(default_factory=lambda: bytearray(MAX_STATE))
    reported: bool = False  # a state has arrived from the mesh, or been sent to it, since boot
    heard: bool = False  # a report has arrived from the mesh since boot
    online: bool = False
    on: bool = False
    # The last report's own bytes (UnitReport), and when it arrived.
    flags: int = 0
    priority: int = 0
    con: int = 0
    sid: int = 0
    extra: int = 0
    reported_at: int = 0  # ms clock
    # No report showed the last light command's state in time; the next report clears it.
    unconfirmed: bool = False


@dataclass(slots=True)
class Scene:
    id: int = 0
    name: str = ""


@dataclass(slots=True)
class Group:
    id: int = 0
    name: str = ""
    members: int = 0  # bit i: units[i]


@dataclass(slots=True)
class Network:
    id: str = ""
    name: str = ""
    revision: int = 0
    protocol: int = 0
    key_id: int = 0
    key: bytes = b""
    types: list[FixtureType] = field(default_factory=list)
    units: list[Unit] = field(default_factory=list)
    scenes: list[Scene] = field(default_factory=list)
    groups: list[Group] = field(default_factory=list)
    groups_skipped: int = 0  # past MAX_GROUPS, or with an id outside 1..255 or taken

    @property
    def key_len(self) -> int:
        return len(self.key)

    @property
    def ntypes(self) -> int:
        return len(self.types)

    @property
    def nunits(self) -> int:
        return len(self.units)

    @property
    def nscenes(self) -> int:
        return len(self.scenes)

    @property
    def ngroups(self) -> int:
        return len(self.groups)

    def type_of(self, u: Unit) -> FixtureType | None:
        return self.types[u.type] if u.type >= 0 else None

    def members(self, group: int) -> int:
        """Bit i: units[i]. A group's index, or -1 for every unit."""
        if group >= 0:
            return self.groups[group].members
        return (1 << min(self.nunits, 64)) - 1

    def unit_index(self, device_id: int) -> int:
        for i, u in enumerate(self.units):
            if u.device_id == device_id:
                return i
        return -1

    def scene_index(self, id: int) -> int:
        for i, s in enumerate(self.scenes):
            if s.id == id:
                return i
        return -1

    def group_index(self, id: int) -> int:
        for i, g in enumerate(self.groups):
            if g.id == id:
                return i
        return -1


# --- bit fields ------------------------------------------------------------------------------


def get_bits(raw: bytes | bytearray, state_len: int, offset: int, length: int) -> int:
    """`state_len` bounds the read: the buffer is MAX_STATE bytes, the unit's state may be fewer."""
    if length == 0 or length > 32:
        return 0
    first = offset // 8
    v = 0
    for i in range((length + offset % 8 + 7) // 8):
        if first + i >= state_len:
            break
        v |= raw[first + i] << (8 * i)
    return (v >> (offset % 8)) & ((1 << length) - 1)


def set_bits(raw: bytearray, state_len: int, offset: int, length: int, value: int) -> None:
    """In place, never past `state_len`."""
    if length == 0 or length > 32:
        return
    first = offset // 8
    n = (length + offset % 8 + 7) // 8
    v = 0
    for i in range(n):
        if first + i >= state_len:
            break
        v |= raw[first + i] << (8 * i)
    mask = ((1 << length) - 1) << (offset % 8)
    v = (v & ~mask) | (((value & 0xFFFFFFFF) << (offset % 8)) & mask)
    for i in range(n):
        if first + i >= state_len:
            break
        raw[first + i] = (v >> (8 * i)) & 0xFF


# --- what kind of light a fixture is ---------------------------------------------------------


class LightKind(IntEnum):
    None_ = 0  # the C++ `None`, a Python keyword
    OnOff = 1
    Dimmer = 2
    Channels = 3


def nth_control(t: FixtureType, type: ControlType, n: int) -> Control | None:
    for c in t.control:
        if c.type == type:
            if n == 0:
                return c
            n -= 1
    return None


def count_controls(t: FixtureType, type: ControlType) -> int:
    return sum(1 for c in t.control if c.type == type)


def light_kind(t: FixtureType) -> LightKind:
    """A unit with several dimmers is exposed one light per channel: a single brightness cannot stand
    for two independent outputs. Colour controls are not modelled; such a unit still gets its dimmer."""
    dimmers = count_controls(t, ControlType.Dimmer)
    if dimmers > 1:
        return LightKind.Channels
    if dimmers == 1:
        return LightKind.Dimmer
    if count_controls(t, ControlType.OnOff) > 0:
        return LightKind.OnOff
    return LightKind.None_


def is_light(n: Network, id: int, channel: int) -> bool:
    """Whether a light command for this unit and channel (-1: the whole unit) can be sent: exactly the
    ones plan_light makes an action of."""
    i = n.unit_index(id)
    t = n.type_of(n.units[i]) if i >= 0 else None
    return (
        t is not None and light_kind(t) != LightKind.None_ and channel < count_controls(t, ControlType.Dimmer)
    )


def to_brightness(value: int, length: int) -> int:
    """Home Assistant's 0..255 from a control of any width, to the nearest step: the rankjie fork's
    rounding. casambi-bt shifts, which only 8 bits get right."""
    if length == 0 or length > 32:
        return 0
    top = (1 << length) - 1
    return ((value & top) * 255 + top // 2) // top


def from_brightness(brightness: int, length: int) -> int:
    if length == 0 or length > 32:
        return 0
    top = (1 << length) - 1
    return ((brightness & 0xFF) * top + 127) // 255


def default_state(t: FixtureType) -> bytearray:
    out = bytearray(MAX_STATE)
    for c in t.control:
        set_bits(out, t.state_len, c.offset, c.length, c.def_)
    return out


def unit_is_on(u: Unit, t: FixtureType) -> bool:
    """What the mesh means by "on", per casambi-bt: the unit's on flag, and for a dimmer a non-zero level,
    for a switch its on/off control. With several dimmers casambi-bt reads its last one; here any lit one
    counts, as each channel's light reads it."""
    c = nth_control(t, ControlType.OnOff, 0)
    if c is not None:
        return u.on and get_bits(u.raw, t.state_len, c.offset, c.length) != 0
    dimmers = [c for c in t.control if c.type == ControlType.Dimmer]
    lit = not dimmers or any(get_bits(u.raw, t.state_len, c.offset, c.length) != 0 for c in dimmers)
    return u.on and lit


# --- groups as lights ------------------------------------------------------------------------


@dataclass(slots=True)
class GroupLight:
    """Units as one light, by Home Assistant's own group-light rules: on when any member is, at the mean
    level of those that are, available when any member is. A member's level is its dimmer's, a
    multi-channel unit's highest channel's (on, as each channel's light is, at any non-zero level), and
    255 for an on/off light. Members without a light are left out."""

    lights: int = 0
    on: int = 0
    brightness: int = 0  # 0 while none is on
    online: bool = False
    reported: bool = False  # a member has a state since boot
    dims: bool = False


def group_light(n: Network, members: int) -> GroupLight:
    g = GroupLight()
    total = 0
    for i, u in enumerate(n.units):
        t = n.type_of(u)
        if t is None or not (members >> i & 1):
            continue
        kind = light_kind(t)
        if kind == LightKind.None_:
            continue
        g.lights += 1
        g.online |= u.online
        g.reported |= u.reported
        g.dims |= kind != LightKind.OnOff
        on = unit_is_on(u, t)
        level = 255
        if kind != LightKind.OnOff:
            for ch, c in enumerate(c for c in t.control if c.type == ControlType.Dimmer):
                b = to_brightness(get_bits(u.raw, t.state_len, c.offset, c.length), c.length)
                level = b if ch == 0 or b > level else level
        if kind == LightKind.Channels:
            on = level > 0
        if on:
            g.on += 1
            total += level
    if g.on:
        g.brightness = (total + g.on // 2) // g.on
    return g


# --- read-only controls ----------------------------------------------------------------------

# The official Android app 3.21's battery conversion (mf3.C2), restated from the rankjie fork's
# casambi-bt-hass diagnostic_sensor.py: 0 is no reading, 1..100 a percentage, above that a curve
# over 169..203.
BATTERY_CURVE = (100, 96, 88, 79, 68, 57, 46, 35, 24, 12, 1)


def battery_percent(raw: int) -> int:
    if raw == 0:
        return -1
    if raw <= 100:
        return raw
    v = min(max(raw, 169), 203)
    return BATTERY_CURVE[(10 * (203 - v) + 17) // 34]


def control_raw(u: Unit, t: FixtureType, type: ControlType) -> int:
    """-1: the fixture has no such control, or the unit has not reported."""
    c = nth_control(t, type, 0)
    return get_bits(u.raw, t.state_len, c.offset, c.length) if c is not None and u.heard else -1


def battery_raw(u: Unit, t: FixtureType) -> int:
    return control_raw(u, t, ControlType.Battery)


def overheat_raw(u: Unit, t: FixtureType) -> int:
    return control_raw(u, t, ControlType.Overheat)


# --- commands --------------------------------------------------------------------------------


@dataclass(slots=True)
class LightCommand:
    on: bool = False
    brightness: int = -1  # 0..255, or -1 when the command carries none


def _all() -> Target:
    return Target(TargetKind.All, 0)


@dataclass(slots=True)
class Action:
    """One operation to send. When `state` is set, the payload is the unit's complete new state and is
    applied locally as soon as it is sent: a second channel command right behind the first must build on
    it, not on the report the mesh has not sent yet. `payload` is always MAX_STATE bytes; the first `len`
    go out. The default (invalid) action carries SetLevel: OpCode has no 0."""

    op: OpCode = OpCode.SetLevel
    target: Target = field(default_factory=_all)
    payload: bytes = bytes(MAX_STATE)
    len: int = 0
    state: bool = False
    valid: bool = False


def _payload(*b: int) -> bytes:
    return bytes(b).ljust(MAX_STATE, b"\0")


def set_level(target: Target, level: int) -> Action:
    return Action(OpCode.SetLevel, target, _payload(level & 0xFF), 1, False, True)


def turn_on(target: Target) -> Action:
    """Restore the last level, as the official app does: 0xFF with RestoreLastLevel (1) and
    UseFullTime (4)."""
    return Action(OpCode.SetLevel, target, _payload(0xFF, 0x05), 2, False, True)


def read_only_prefix(t: FixtureType) -> int:
    """The bits below the first writable control (in list order) belong to the unit: an overheat flag and
    the like. The official app 3.21.1 sends them as 0 in every SetState, and takes their length from the
    fixture's readOnlyLength when it has one."""
    if t.read_only_len >= 0:
        return min(t.read_only_len, t.state_len * 8)
    for c in t.control:
        if not c.readonly:
            return c.offset
    return t.state_len * 8


def set_state(u: Unit, t: FixtureType, base: bytes | bytearray) -> Action:
    payload = bytearray(base)
    prefix = read_only_prefix(t)
    for at in range(0, prefix, 32):
        set_bits(payload, t.state_len, at, min(prefix - at, 32), 0)
    return Action(
        OpCode.SetState, Target(TargetKind.Unit, u.device_id), bytes(payload), t.state_len, True, True
    )


def plan_light(u: Unit, t: FixtureType, channel: int, cmd: LightCommand) -> Action:
    """channel < 0 is the whole unit. Mirrors the Home Assistant integration's choices, so a light behaves
    the same whichever controller drives it."""
    if light_kind(t) == LightKind.None_:
        return Action()  # the integration makes no light of it
    target = Target(TargetKind.Unit, u.device_id)
    if u.reported:
        base = bytearray(u.raw)
    elif channel >= 0:
        # As casambi-bt's setControlValue: the other channel stays off rather than jumping to its
        # fixture default (full brightness on a 2xDIM).
        base = bytearray(MAX_STATE)
    else:
        base = default_state(t)

    if channel >= 0:
        c = nth_control(t, ControlType.Dimmer, channel)
        if c is None:
            return Action()
        top = (1 << c.length) - 1
        value = 0
        if cmd.on:
            if cmd.brightness >= 0:
                value = from_brightness(cmd.brightness, c.length)
            else:
                now = get_bits(u.raw, t.state_len, c.offset, c.length) if u.reported else 0
                value = now if now else top
        set_bits(base, t.state_len, c.offset, c.length, min(value, top))
        return set_state(u, t, base)

    if not cmd.on or cmd.brightness == 0:
        c = nth_control(t, ControlType.OnOff, 0)
        if c is not None:
            set_bits(base, t.state_len, c.offset, c.length, 0)
            return set_state(u, t, base)
        return set_level(target, 0)
    dim = nth_control(t, ControlType.Dimmer, 0)
    if cmd.brightness < 0 or dim is None:
        return turn_on(target)
    set_bits(base, t.state_len, dim.offset, dim.length, from_brightness(cmd.brightness, dim.length))
    return set_state(u, t, base)


def plan_scene(scene_id: int) -> Action:
    return set_level(Target(TargetKind.Scene, scene_id), 0xFF)


def plan_group(kind: TargetKind, group_id: int, cmd: LightCommand) -> Action:
    """A group, or every unit (TargetKind.All), in one operation: casambi-bt's setLevel and turnOn, as
    casambi-bt-hass's group lights call them."""
    target = Target(kind, 0 if kind == TargetKind.All else group_id)
    if not cmd.on or cmd.brightness == 0:
        return set_level(target, 0)
    return turn_on(target) if cmd.brightness < 0 else set_level(target, cmd.brightness)


def apply_sent_state(u: Unit, t: FixtureType, a: Action) -> None:
    """The local echo of a sent state, in place. The on flag follows what was asked: the mesh will say so
    in its own report a moment later, and until then the light should not read as off."""
    if not a.state:
        return
    # The read-only bits went out as 0; the unit's own values stay until it reports.
    before = bytes(u.raw)
    u.raw[:] = a.payload
    prefix = read_only_prefix(t)
    for at in range(0, prefix, 32):
        n = min(prefix - at, 32)
        set_bits(u.raw, t.state_len, at, n, get_bits(before, t.state_len, at, n))
    u.reported = True
    u.on = any(
        c.type in (ControlType.Dimmer, ControlType.OnOff)
        and get_bits(u.raw, t.state_len, c.offset, c.length) != 0
        for c in t.control
    )


# --- confirmation ----------------------------------------------------------------------------


@dataclass(slots=True)
class Expect:
    """What a sent light command should make the unit report."""

    class Kind(IntEnum):
        Off = 0
        On = 1
        State = 2
        Level = 3

    kind: Kind = Kind.Off
    state: bytes = bytes(MAX_STATE)
    level: int = 0


def expect_of(a: Action) -> Expect:
    if a.op == OpCode.SetState:
        return Expect(Expect.Kind.State, bytes(a.payload), 0)
    if a.payload[0] == 0:
        return Expect(Expect.Kind.Off)
    if a.len == 1:
        return Expect(Expect.Kind.Level, level=a.payload[0])
    return Expect(Expect.Kind.On)


# A level reaches a unit through its own scaling onto its dimmer's width: a step or two either way is
# the level asked for.
LEVEL_SLACK = 2


def reached(u: Unit, t: FixtureType, e: Expect) -> bool:
    """Read-only controls are left out: an overheat flag can change under any command."""
    if e.kind == Expect.Kind.Off:
        return not unit_is_on(u, t)
    if e.kind == Expect.Kind.On:
        return unit_is_on(u, t)
    if e.kind == Expect.Kind.Level:
        c = nth_control(t, ControlType.Dimmer, 0) if count_controls(t, ControlType.Dimmer) == 1 else None
        if c is None:
            return unit_is_on(u, t)  # no one level to compare
        level = to_brightness(get_bits(u.raw, t.state_len, c.offset, c.length), c.length)
        return unit_is_on(u, t) and abs(level - e.level) <= LEVEL_SLACK
    for c in t.control:
        if c.type in (ControlType.Dimmer, ControlType.OnOff) and get_bits(
            u.raw, t.state_len, c.offset, c.length
        ) != get_bits(e.state, t.state_len, c.offset, c.length):
            return False
    return True
