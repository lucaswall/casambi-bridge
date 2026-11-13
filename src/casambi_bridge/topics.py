"""MQTT topics and Home Assistant unique ids: Home Assistant keys entities, automations and dashboards on
these strings, so new ones may be added and existing ones never change. tests/test_topics.py pins them."""

from __future__ import annotations

AVAILABILITY = "casambi/bridge/availability"  # the bridge, by last will
LINK = "casambi/bridge/link"  # the mesh session
MESH = "casambi/bridge/mesh"  # availability: the session, held 15 s
BRIDGE_STATE = "casambi/bridge/state"
LIGHT_SET_FILTER = "casambi/light/+/set"
SCENE_SET_FILTER = "casambi/scene/+/set"
GROUP_SET_FILTER = "casambi/group/+/set"
ALL_SET = "casambi/all/set"
HA_STATUS = "homeassistant/status"
DISCOVERY_PREFIX = "homeassistant"
BRIDGE_ID = "casambi_bridge"
# The Casambi network itself, as a device: its scenes and All lights sit on it.
NETWORK_ID = "casambi_network"


def light_key(device_id: int, channel: int) -> str:
    """A light's key is its unit id, plus "c<n>" for one channel of a multi-channel unit: "12", "3c1"."""
    return f"{device_id}" if channel < 0 else f"{device_id}c{channel}"


def light_topic(device_id: int, channel: int, leaf: str) -> str:
    return f"casambi/light/{light_key(device_id, channel)}/{leaf}"


def scene_topic(scene_id: int) -> str:
    return f"casambi/scene/{scene_id}/set"


def unit_topic(device_id: int, leaf: str) -> str:
    """A unit's own readings, the battery and overheat controls: "casambi/unit/33/state"."""
    return f"casambi/unit/{device_id}/{leaf}"


def group_topic(group_id: int, leaf: str) -> str:
    """A Casambi group by its id, or every unit (-1): "casambi/group/3/set", "casambi/all/set"."""
    return f"casambi/all/{leaf}" if group_id < 0 else f"casambi/group/{group_id}/{leaf}"


def parse_id(s: str) -> int | None:
    """A decimal 0..255 with nothing else: no sign, no leading zero, no overflow."""
    if not s or len(s) > 3 or (len(s) > 1 and s[0] == "0"):
        return None
    if any(not "0" <= ch <= "9" for ch in s):
        return None
    v = int(s)
    return v if v <= 255 else None


def middle(topic: str, prefix: str, suffix: str) -> str | None:
    if len(topic) <= len(prefix) + len(suffix) or not topic.startswith(prefix) or not topic.endswith(suffix):
        return None
    return topic[len(prefix) : len(topic) - len(suffix)]


def parse_light_set(topic: str) -> tuple[int, int] | None:
    """(device id, channel), channel -1 for the whole unit; None when the topic is not a light's."""
    key = middle(topic, "casambi/light/", "/set")
    if key is None:
        return None
    c = key.find("c")
    if c < 0:
        device_id = parse_id(key)
        return None if device_id is None else (device_id, -1)
    device_id = parse_id(key[:c])
    ch = parse_id(key[c + 1 :])
    if device_id is None or ch is None or ch > 7:
        return None
    return device_id, ch


def parse_scene_set(topic: str) -> int | None:
    key = middle(topic, "casambi/scene/", "/set")
    return None if key is None else parse_id(key)


def parse_group_set(topic: str) -> int | None:
    """The group id, -1 for every unit; None when the topic is not a group's."""
    if topic == ALL_SET:
        return -1
    key = middle(topic, "casambi/group/", "/set")
    return None if key is None else parse_id(key)


def unit_uid(uuid: str, channel: int) -> str:
    """ "casambi_" and the unit's uuid without its dashes, so it is stable across renames, moves and
    re-pairing of the bridge; "_ch<n>" for a channel. Only ASCII letters are lowered."""
    uid = "casambi_" + "".join(ch.lower() if "A" <= ch <= "Z" else ch for ch in uuid if ch != "-")
    return uid if channel < 0 else f"{uid}_ch{channel}"


def unit_sensor_uid(uuid: str, key: str) -> str:
    """ "casambi_<uuid>_battery", "casambi_<uuid>_overheat": a reading on the unit's own device."""
    return f"{unit_uid(uuid, -1)}_{key}"


def unit_event_topic(device_id: int, kind: str, index: int) -> str:
    """A switch's button or a unit's input, numbered from 1: "casambi/unit/33/button/1"."""
    return f"casambi/unit/{device_id}/{kind}/{index + 1}"


def unit_event_uid(uuid: str, kind: str, index: int) -> str:
    """An event entity on the unit's own device: "casambi_<uuid>_button1"."""
    return unit_sensor_uid(uuid, f"{kind}{index + 1}")


def scene_uid(scene_id: int) -> str:
    return f"casambi_scene_{scene_id}"


def bridge_uid(key: str) -> str:
    return f"{BRIDGE_ID}_{key}"


def group_uid(group_id: int) -> str:
    """ "casambi_group_3"; every unit (-1) is the bridge's "All lights"."""
    return bridge_uid("all") if group_id < 0 else f"casambi_group_{group_id}"


def discovery_topic(component: str, uid: str) -> str:
    return f"{DISCOVERY_PREFIX}/{component}/{uid}/config"


def device_topic(object_id: str) -> str:
    """A device's discovery, all its entities in one message: "homeassistant/device/casambi_bridge/config"."""
    return f"{DISCOVERY_PREFIX}/device/{object_id}/config"
