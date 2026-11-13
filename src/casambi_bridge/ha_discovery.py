"""Home Assistant's side of the wire: which entities a network has, their discovery documents and states,
what their availability says, and the light commands it sends. Documents are dicts serialised by
json.dumps, so unit and scene names, which come from the Casambi app and can hold anything, are always
escaped."""

from __future__ import annotations

import json
import time
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from enum import IntEnum
from typing import Any

from . import topics
from .casambi_model import (
    ControlType,
    FixtureType,
    LightCommand,
    LightKind,
    Network,
    Scene,
    Unit,
    battery_percent,
    battery_raw,
    count_controls,
    get_bits,
    group_light,
    light_kind,
    nth_control,
    overheat_raw,
    to_brightness,
    unit_is_on,
)
from .command_queue import PENDING_MAX_AGE_MS
from .switch_events import BUTTON_EVENTS
from .switch_events import Event as SwitchEvent
from .timing import elapsed


@dataclass(frozen=True, slots=True)
class Bridge:
    """What every discovery document says about the bridge: the build, and where its web page is served."""

    build: str
    host: str
    port: int = 80


def origin() -> dict[str, Any]:
    """Named in Home Assistant's discovery log, so a config can be traced to the bridge that sent it."""
    return {"name": "casambi-bridge"}


def bridge_device(b: Bridge) -> dict[str, Any]:
    return {
        "identifiers": [topics.BRIDGE_ID],
        "name": "Casambi Bridge",
        "manufacturer": "casambi-bridge",
        "model": "casambi-bridge",
        "sw_version": b.build,
        "configuration_url": f"http://{b.host}{'' if b.port == 80 else f':{b.port}'}/",  # the "Visit" link
    }


def finish(doc: dict[str, Any]) -> str:
    """Compact, with UTF-8 left as is: the bytes ArduinoJson wrote on the firmware."""
    return json.dumps(doc, separators=(",", ":"), ensure_ascii=False)


def network_device(n: Network) -> dict[str, Any]:
    """The Casambi network, named as in the app: its scenes and All lights. Home Assistant names an
    entity after its device, so a scene reads "<network> <scene>", as casambi_bt's did."""
    return {
        "identifiers": [topics.NETWORK_ID],
        "name": n.name or "Casambi network",
        "manufacturer": "Casambi",
        "model": "Evolution network",
        "via_device": topics.BRIDGE_ID,
    }


def group_device(n: Network, group: int) -> dict[str, Any]:
    """A Casambi group as its own device, its light the main entity: renamed in Home Assistant, the
    light takes the name, as a unit's light takes its unit's."""
    g = n.groups[group]
    return {
        "identifiers": [topics.group_uid(g.id)],
        "name": g.name,
        "manufacturer": "Casambi",
        "model": "Group",
        "via_device": topics.NETWORK_ID,
    }


def group_object_id(n: Network, group: int) -> str:
    return topics.group_uid(n.groups[group].id)


def unit_device(u: Unit, t: FixtureType | None) -> dict[str, Any]:
    """A unit's own device, named as in the Casambi app: its lights, readings and buttons sit on it."""
    dev: dict[str, Any] = {
        "identifiers": [topics.unit_uid(u.uuid, -1)],
        "name": u.name,
        "manufacturer": "Casambi",
    }
    if t is not None:
        dev["model"] = t.model
    if u.firmware:
        dev["sw_version"] = u.firmware
    dev["via_device"] = topics.BRIDGE_ID
    return dev


def json_light(doc: dict[str, Any], set_topic: str, state: str, dims: bool) -> None:
    doc["schema"] = "json"
    doc["command_topic"] = set_topic
    doc["state_topic"] = state
    doc["supported_color_modes"] = ["brightness" if dims else "onoff"]
    # Home Assistant assumes both unless told otherwise. Units fade by the network's own fade settings,
    # and no public source gives the Bluetooth encoding of a per-command fade, so Home Assistant is told
    # neither: declared off, they are neither offered nor sent.
    doc["flash"] = False
    doc["transition"] = False


def availability(doc: dict[str, Any], state: str | None) -> None:
    """The bridge and the mesh (topics.MESH), and with `state` the entity's own online flag in it."""
    avail: list[dict[str, str]] = [{"topic": topics.AVAILABILITY}, {"topic": topics.MESH}]
    if state is not None:
        avail.append({"topic": state, "value_template": "{{ 'online' if value_json.online else 'offline' }}"})
    doc["availability"] = avail
    doc["availability_mode"] = "all"


def reading_uid(uuid: str, which: ControlType) -> str:
    return topics.unit_sensor_uid(uuid, "battery" if which == ControlType.Battery else "overheat")


# --- components: one entity each, inside a device's discovery payload ---------------------------------
#
# Home Assistant's device discovery (2024.11): one retained message per device under
# homeassistant/device/<id>/config, {"dev", "o", "cmps": {key: component}}, each component carrying its
# platform as "p". `ids` maps a unique_id to the entity_id it should get when Home Assistant first
# creates it ("default_entity_id", 2025.10): how the entities of an integration this bridge replaced
# keep their entity_ids (docs/home-assistant.md). Only read at creation; renames made in Home Assistant
# stand.

EntityIds = Mapping[str, str]


def _cmp(platform: str, doc: dict[str, Any], ids: EntityIds) -> dict[str, Any]:
    doc = {"p": platform, **doc}
    wanted = ids.get(doc.get("unique_id", ""))
    if wanted:
        doc["default_entity_id"] = wanted
    return doc


def light_uids(n: Network, members: int) -> list[str]:
    """The unique_ids of the lights among a member mask's units, for a group light's `group`."""
    out = []
    for i, ch in each_light(n):
        if members >> i & 1:
            out.append(topics.unit_uid(n.units[i].uuid, ch))
    return out


def light_cmp(u: Unit, t: FixtureType, channel: int, ids: EntityIds) -> dict[str, Any]:
    """One light: a whole unit (channel < 0), the device's main entity, or one channel of it."""
    state = topics.light_topic(u.device_id, channel, "state")
    doc: dict[str, Any] = {
        "name": None if channel < 0 else f"Channel {channel + 1}",  # None: the entity takes the device's
        "unique_id": topics.unit_uid(u.uuid, channel),
    }
    json_light(
        doc,
        topics.light_topic(u.device_id, channel, "set"),
        state,
        channel >= 0 or light_kind(t) == LightKind.Dimmer,
    )
    availability(doc, state)
    return _cmp("light", doc, ids)


def scene_cmp(s: Scene, ids: EntityIds) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "name": s.name,
        "unique_id": topics.scene_uid(s.id),
        "command_topic": topics.scene_topic(s.id),
        "payload_on": "ON",
    }
    availability(doc, None)
    return _cmp("scene", doc, ids)


def group_cmp(n: Network, group: int, ids: EntityIds) -> dict[str, Any]:
    """A Casambi group (an index into n.groups) or, with -1, every unit: "All lights". One operation each
    on the mesh; `group` names its members, so Home Assistant shows them as a group light's."""
    group_id = n.groups[group].id if group >= 0 else -1
    state = topics.group_topic(group_id, "state")
    members = n.members(group)
    doc: dict[str, Any] = {
        "name": None if group >= 0 else "All lights",  # a group's light is its device's main entity
        "unique_id": topics.group_uid(group_id),
    }
    json_light(doc, topics.group_topic(group_id, "set"), state, group_light(n, members).dims)
    doc["group"] = light_uids(n, members)
    availability(doc, state)
    return _cmp("light", doc, ids)


def reading_platform(which: ControlType) -> str:
    return "sensor" if which == ControlType.Battery else "binary_sensor"


def reading_cmp(u: Unit, t: FixtureType, which: ControlType, ids: EntityIds) -> dict[str, Any]:
    """A unit's battery or overheat control as a diagnostic on its own device, read from
    casambi/unit/<id>/state. The official app 3.21.1 reads overheat 1 as "was overheated" and 2 as "is
    overheated" and shows both as overheating, so the problem is any non-zero value, and the raw value is
    an attribute beside it. A battery unit reports itself offline (the Xpress does, casambi-bt-hass#33 and
    #94), so its battery leaves that flag out."""
    battery = which == ControlType.Battery
    state = topics.unit_topic(u.device_id, "state")
    doc: dict[str, Any] = {
        "name": "Battery" if battery else "Overheat",
        "unique_id": reading_uid(u.uuid, which),
        "state_topic": state,
    }
    if battery:
        doc["value_template"] = "{{ value_json.battery }}"
        doc["device_class"] = "battery"
        doc["unit_of_measurement"] = "%"
        doc["state_class"] = "measurement"
    else:
        doc["value_template"] = "{{ 'ON' if value_json.overheat else 'OFF' }}"
        doc["device_class"] = "problem"
        doc["json_attributes_topic"] = state
    doc["entity_category"] = "diagnostic"
    availability(doc, None if battery else state)
    return _cmp(reading_platform(which), doc, ids)


# Home Assistant's standard button event types (2026.8): what a press of a Casambi switch fires.
HA_BUTTON_EVENTS = ("press_start", "press_end", "long_press_end")
_HA_EVENT = {
    "press": "press_start",
    "short_release": "press_end",
    "release": "press_end",  # its press was not heard: its length is unknown
    "long_release": "long_press_end",
}
assert set(_HA_EVENT) == set(BUTTON_EVENTS)


def event_cmp(u: Unit, kind: str, index: int, ids: EntityIds) -> dict[str, Any]:
    """A switch's button as an event entity on the unit's own device. Only the bridge's availability: a
    battery switch reads offline between presses."""
    doc: dict[str, Any] = {
        "name": f"Button {index + 1}",
        "unique_id": topics.unit_event_uid(u.uuid, kind, index),
        "state_topic": topics.unit_event_topic(u.device_id, kind, index),
        "event_types": list(HA_BUTTON_EVENTS),
        "device_class": "button",
        "availability_topic": topics.AVAILABILITY,
    }
    return _cmp("event", doc, ids)


def event_payload(ev: SwitchEvent) -> str:
    doc: dict[str, Any] = {"event_type": _HA_EVENT[ev.type]}
    if ev.held_ms >= 0:
        doc["held_ms"] = ev.held_ms
    return finish(doc)


def link_cmp(ids: EntityIds) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "name": "Mesh link",
        "unique_id": topics.bridge_uid("link"),
        "state_topic": topics.LINK,
        "payload_on": "online",
        "payload_off": "offline",
        "device_class": "connectivity",
        "availability_topic": topics.AVAILABILITY,
    }
    return _cmp("binary_sensor", doc, ids)


@dataclass(frozen=True, slots=True)
class BridgeSensor:
    """One of the bridge's diagnostics, all read out of the one state document on topics.BRIDGE_STATE."""

    key: str
    name: str
    unit: str | None
    device_class: str | None
    state_class: str | None
    diagnostic: bool


BRIDGE_SENSORS = (
    BridgeSensor("gateway_rssi", "Gateway signal", "dBm", "signal_strength", "measurement", False),
    BridgeSensor("drops", "Link drops", None, None, "total_increasing", False),
    BridgeSensor("last_reconnect", "Last reconnect", "s", "duration", "measurement", False),
    BridgeSensor("link_since", "Link up since", None, "timestamp", None, True),
    BridgeSensor("uptime", "Last boot", None, "uptime", None, True),
    BridgeSensor("revision", "Network revision", None, None, None, True),
    BridgeSensor("gateway_unit", "Serving unit", None, None, None, True),
)


def bridge_sensor_cmp(s: BridgeSensor, ids: EntityIds) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "name": s.name,
        "unique_id": topics.bridge_uid(s.key),
        "state_topic": topics.BRIDGE_STATE,
        "value_template": f"{{{{ value_json.{s.key} }}}}",
    }
    if s.unit:
        doc["unit_of_measurement"] = s.unit
    if s.device_class:
        doc["device_class"] = s.device_class
    if s.state_class:
        doc["state_class"] = s.state_class
    if s.diagnostic:
        doc["entity_category"] = "diagnostic"
    doc["availability_topic"] = topics.AVAILABILITY
    return _cmp("sensor", doc, ids)


# --- devices ------------------------------------------------------------------------------------------


def unit_cmps(n: Network, i: int, ids: EntityIds, buttons: Iterable[int] = ()) -> dict[str, dict[str, Any]]:
    """Everything on units[i]'s device, by component key: its light or its channels, its readings, the
    buttons heard. Empty for a unit with none of them."""
    u = n.units[i]
    t = n.type_of(u)
    out: dict[str, dict[str, Any]] = {}
    if t is not None:
        kind = light_kind(t)
        if kind == LightKind.Channels:
            for ch in range(count_controls(t, ControlType.Dimmer)):
                out[f"light_ch{ch}"] = light_cmp(u, t, ch, ids)
        elif kind != LightKind.None_:
            out["light"] = light_cmp(u, t, -1, ids)
        for which in (ControlType.Battery, ControlType.Overheat):
            if nth_control(t, which, 0) is not None:
                out["battery" if which == ControlType.Battery else "overheat"] = reading_cmp(u, t, which, ids)
    for index in sorted(set(buttons)):
        out[f"button{index + 1}"] = event_cmp(u, "button", index, ids)
    return out


def bridge_cmps(n: Network, ids: EntityIds) -> dict[str, dict[str, Any]]:
    """The Casambi Bridge device: its link and diagnostics."""
    out: dict[str, dict[str, Any]] = {"link": link_cmp(ids)}
    for s in BRIDGE_SENSORS:
        out[s.key] = bridge_sensor_cmp(s, ids)
    return out


def network_cmps(n: Network, ids: EntityIds) -> dict[str, dict[str, Any]]:
    """The network's device: All lights and the scenes."""
    out: dict[str, dict[str, Any]] = {"all": group_cmp(n, -1, ids)}
    for sc in n.scenes:
        out[f"scene_{sc.id}"] = scene_cmp(sc, ids)
    return out


def group_cmps(n: Network, group: int, ids: EntityIds) -> dict[str, dict[str, Any]]:
    return {"light": group_cmp(n, group, ids)}


def device_payload(dev: dict[str, Any], cmps: dict[str, dict[str, Any]], b: Bridge) -> str:
    return finish({"dev": dev, "o": {**origin(), "sw": b.build}, "cmps": cmps})


def unit_object_id(u: Unit) -> str:
    return topics.unit_uid(u.uuid, -1)


def removal(cmps: dict[str, dict[str, Any]], gone: Iterable[str]) -> dict[str, dict[str, Any]]:
    """The device's components with those that left marked for removal, as device discovery asks:
    {"p": platform} alone."""
    out = dict(cmps)
    for key, platform in gone_platforms(gone):
        out[key] = {"p": platform}
    return out


def gone_platforms(gone: Iterable[str]) -> Iterator[tuple[str, str]]:
    """(key, platform) from "key:platform" strings."""
    for g in gone:
        key, _, platform = g.partition(":")
        yield key, platform


def each_gone(old: Network, fresh: Network) -> Iterator[tuple[str, list[str], list[str]]]:
    """What `old` announced that `fresh` does not have, device by device: (device object id, components
    gone as "key:platform", state topics to clear). A device with nothing left goes whole, its list of
    components then empty and meaning "all". Their retained discovery would otherwise keep entities
    that look available and still take commands. Buttons are not compared: they are announced as heard."""
    fresh_units = {unit_object_id(u): j for j, u in enumerate(fresh.units)}  # uuids in any case
    for i, u in enumerate(old.units):
        before = unit_cmps(old, i, {})
        if not before:
            continue
        j = fresh_units.get(unit_object_id(u))
        after = unit_cmps(fresh, j, {}) if j is not None else {}
        gone = [f"{k}:{c['p']}" for k, c in before.items() if k not in after]
        if not gone:
            continue
        states = [
            topics.light_topic(u.device_id, -1 if k == "light" else int(k[len("light_ch") :]), "state")
            for k in before
            if k not in after and k.startswith("light")
        ]
        readings = ("battery", "overheat")
        if any(k in readings for k in before) and not any(k in readings for k in after):
            states.append(topics.unit_topic(u.device_id, "state"))
        yield unit_object_id(u), ([] if not after else gone), states
    before, after = network_cmps(old, {}), network_cmps(fresh, {})
    gone = [f"{k}:{c['p']}" for k, c in before.items() if k not in after]
    if gone:
        yield topics.NETWORK_ID, gone, []
    kept = {g.id for g in fresh.groups}
    for g in old.groups:
        if g.id not in kept:
            yield topics.group_uid(g.id), [], [topics.group_topic(g.id, "state")]


def set_time(doc: dict[str, Any], key: str, known: bool, unix_s: int) -> None:
    """A moment as the timestamp and uptime sensors read it; null, not absent, when it is not known: the
    template then renders None, which Home Assistant takes as unknown rather than malformed."""
    doc[key] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(unix_s)) if known else None


@dataclass(slots=True)
class BridgeState:
    gateway_rssi: int = 0  # the live link's, 0 while it is down: an advertisement's can be hours old
    drops: int = 0
    last_reconnect_ms: int = 0
    link_since: int = 0  # unix seconds, 0 unknown
    boot: int = 0  # unix seconds, 0 unknown
    revision: int = 0
    gateway_unit: str | None = None  # the serving unit's name, None while the link is down


def bridge_state(s: BridgeState) -> str:
    ms = s.last_reconnect_ms
    doc: dict[str, Any] = {
        "gateway_rssi": s.gateway_rssi if s.gateway_rssi else None,
        "drops": s.drops,
        "last_reconnect": ms // 1000 if ms % 1000 == 0 else ms / 1000,  # 3, not 3.0, as the firmware wrote
    }
    set_time(doc, "link_since", s.link_since != 0, s.link_since)
    set_time(doc, "uptime", s.boot != 0, s.boot)
    doc["revision"] = s.revision
    doc["gateway_unit"] = s.gateway_unit
    return finish(doc)


class LinkSince:
    """When the mesh session came up, in unix seconds; 0 while it is down or the clock is not set.
    Stamped once per session: recomputed from two clocks every minute it would wander by a second, and
    Home Assistant records every change of a timestamp."""

    def __init__(self) -> None:
        self._at = 0
        self._session = 0

    def update(self, ready: bool, clock: bool, session: int, session_ms: int, now: int) -> int:
        if not ready or not clock:
            self._at = 0
            return 0
        if not self._at or session != self._session:
            self._at = now - session_ms // 1000
            self._session = session
        return self._at


class MeshHold:
    """What topics.MESH says. Home Assistant drops a call to an unavailable light or scene before it
    reaches MQTT, so they stay available while a command would still be held for the session's return,
    and a short drop costs neither a call nor an unavailable/available pair on every entity."""

    class State(IntEnum):
        Down = 0
        Up = 1
        Holding = 2

    def __init__(self) -> None:
        self._state = MeshHold.State.Down
        self._down_at = 0

    def online(self, ready: bool, now: int) -> bool:
        if ready:
            self._state = MeshHold.State.Up
        elif self._state == MeshHold.State.Up:
            self._state = MeshHold.State.Holding
            self._down_at = now
        elif self._state == MeshHold.State.Holding and elapsed(now, self._down_at, PENDING_MAX_AGE_MS):
            self._state = MeshHold.State.Down
        return self._state != MeshHold.State.Down


def each_light(n: Network) -> Iterator[tuple[int, int]]:
    """Every light of a network as (unit index, channel), channel -1 for a whole-unit light. A unit
    without a light control, or whose fixture type the cloud did not have, has none."""
    for i, u in enumerate(n.units):
        t = n.type_of(u)
        if t is None:
            continue
        kind = light_kind(t)
        if kind == LightKind.Channels:
            for ch in range(count_controls(t, ControlType.Dimmer)):
                yield i, ch
        elif kind != LightKind.None_:
            yield i, -1


def each_reading(n: Network) -> Iterator[tuple[int, ControlType]]:
    """Every battery and overheat control of a network as (unit index, ControlType)."""
    for i, u in enumerate(n.units):
        t = n.type_of(u)
        if t is None:
            continue
        if nth_control(t, ControlType.Battery, 0) is not None:
            yield i, ControlType.Battery
        if nth_control(t, ControlType.Overheat, 0) is not None:
            yield i, ControlType.Overheat


def light_state(u: Unit, t: FixtureType, channel: int) -> str | None:
    """{"state", "brightness" (dimming lights only), "color_mode", "online"}; None for a channel the
    fixture lacks. A channel reads as on whenever its own level is non-zero, as the integration it
    replaces had it."""
    doc: dict[str, Any] = {}
    if channel >= 0:
        c = nth_control(t, ControlType.Dimmer, channel)
        if c is None:
            return None
        v = get_bits(u.raw, t.state_len, c.offset, c.length)
        doc["state"] = "ON" if v else "OFF"
        doc["brightness"] = to_brightness(v, c.length)
        doc["color_mode"] = "brightness"
    else:
        doc["state"] = "ON" if unit_is_on(u, t) else "OFF"
        c = nth_control(t, ControlType.Dimmer, 0) if light_kind(t) == LightKind.Dimmer else None
        if c is not None:
            doc["brightness"] = to_brightness(get_bits(u.raw, t.state_len, c.offset, c.length), c.length)
            doc["color_mode"] = "brightness"
        else:
            doc["color_mode"] = "onoff"
    doc["online"] = u.online
    return finish(doc)


def unit_state(u: Unit, t: FixtureType) -> str | None:
    """{"battery": percent or null, "battery_raw", "overheat", "online"}, each reading only where the
    fixture has it. None until the unit has reported since boot: an Xpress can be missing from a state
    burst (casambi-bt-hass#94), and the retained value from before the boot then stands."""
    battery, overheat = battery_raw(u, t), overheat_raw(u, t)
    if battery < 0 and overheat < 0:
        return None
    doc: dict[str, Any] = {}
    if battery >= 0:
        percent = battery_percent(battery)
        doc["battery"] = percent if percent >= 0 else None
        doc["battery_raw"] = battery
    if overheat >= 0:
        doc["overheat"] = overheat
    doc["online"] = u.online
    return finish(doc)


def group_state(n: Network, group: int) -> str | None:
    """A group (an index into n.groups) or every unit (-1) as one light state; None until a member has a
    state since boot."""
    g = group_light(n, n.members(group))
    if not g.reported:
        return None
    doc: dict[str, Any] = {"state": "ON" if g.on else "OFF"}
    if g.dims and g.on:
        doc["brightness"] = g.brightness
    doc["color_mode"] = "brightness" if g.dims else "onoff"
    doc["online"] = g.online
    return finish(doc)


def parse_light_command(payload: bytes) -> LightCommand | None:
    """{"state": "ON"|"OFF", "brightness": 0..255}; anything else is ignored. None when it is no command."""
    try:
        doc = json.loads(payload.decode("utf-8", "replace"))
    except (ValueError, RecursionError):
        return None
    state = doc.get("state") if isinstance(doc, dict) else None
    if state not in ("ON", "OFF"):
        return None
    cmd = LightCommand(on=state == "ON", brightness=-1)
    b = doc.get("brightness")
    if type(b) is int and -(1 << 31) <= b < 1 << 31:  # is<int>(): an int32, never a bool or a float
        if b < 0 or b > 255:
            return None
        cmd.brightness = b
    return cmd
