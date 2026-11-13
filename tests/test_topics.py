"""Not a description of the code: these strings are what Home Assistant keys its entities, automations
and dashboards on. A failure here means a change would orphan them."""

from __future__ import annotations

from casambi_bridge.topics import (
    ALL_SET,
    AVAILABILITY,
    BRIDGE_ID,
    BRIDGE_STATE,
    GROUP_SET_FILTER,
    HA_STATUS,
    LIGHT_SET_FILTER,
    LINK,
    MESH,
    SCENE_SET_FILTER,
    bridge_uid,
    discovery_topic,
    group_topic,
    group_uid,
    light_topic,
    parse_group_set,
    parse_light_set,
    parse_scene_set,
    scene_topic,
    scene_uid,
    unit_sensor_uid,
    unit_topic,
    unit_uid,
)


def test_fixed_topics() -> None:
    assert AVAILABILITY == "casambi/bridge/availability"
    assert LINK == "casambi/bridge/link"
    assert MESH == "casambi/bridge/mesh"
    assert BRIDGE_STATE == "casambi/bridge/state"
    assert LIGHT_SET_FILTER == "casambi/light/+/set"
    assert SCENE_SET_FILTER == "casambi/scene/+/set"
    assert HA_STATUS == "homeassistant/status"
    assert BRIDGE_ID == "casambi_bridge"
    assert GROUP_SET_FILTER == "casambi/group/+/set"
    assert ALL_SET == "casambi/all/set"


def test_unit_and_group_topics() -> None:
    assert unit_topic(33, "state") == "casambi/unit/33/state"
    assert group_topic(3, "set") == "casambi/group/3/set"
    assert group_topic(3, "state") == "casambi/group/3/state"
    assert group_topic(-1, "set") == "casambi/all/set"
    assert group_topic(-1, "state") == "casambi/all/state"


def test_unit_sensor_group_and_bridge_ids() -> None:
    assert (
        unit_sensor_uid("01234567-89AB-cdef-0123-456789abcdef", "battery")
        == "casambi_0123456789abcdef0123456789abcdef_battery"
    )
    assert (
        unit_sensor_uid("01234567-89ab-cdef-0123-456789abcdef", "overheat")
        == "casambi_0123456789abcdef0123456789abcdef_overheat"
    )
    assert group_uid(3) == "casambi_group_3"
    assert group_uid(-1) == "casambi_bridge_all"
    assert bridge_uid("gateway_unit") == "casambi_bridge_gateway_unit"


def test_parsing_group_command_topics() -> None:
    assert parse_group_set("casambi/group/3/set") == 3
    assert parse_group_set("casambi/all/set") == -1
    bad = [
        "casambi/group//set",
        "casambi/group/256/set",
        "casambi/group/03/set",
        "casambi/group/3/state",
        "casambi/all/state",
        "casambi/light/3/set",
        "casambi/all/set/x",
        "casambi/group/all/set",
    ]
    for t in bad:
        assert parse_group_set(t) is None, t


def test_light_topics() -> None:
    assert light_topic(12, -1, "state") == "casambi/light/12/state"
    assert light_topic(3, 1, "set") == "casambi/light/3c1/set"
    assert scene_topic(11) == "casambi/scene/11/set"


def test_unique_ids() -> None:
    assert unit_uid("01234567-89AB-cdef-0123-456789abcdef", -1) == "casambi_0123456789abcdef0123456789abcdef"
    assert (
        unit_uid("01234567-89ab-cdef-0123-456789abcdef", 1) == "casambi_0123456789abcdef0123456789abcdef_ch1"
    )
    assert scene_uid(11) == "casambi_scene_11"
    assert bridge_uid("link") == "casambi_bridge_link"
    assert discovery_topic("light", "casambi_x") == "homeassistant/light/casambi_x/config"


def test_parsing_command_topics() -> None:
    assert parse_light_set("casambi/light/12/set") == (12, -1)
    assert parse_light_set("casambi/light/3c1/set") == (3, 1)
    assert parse_scene_set("casambi/scene/11/set") == 11


def test_malformed_command_topics() -> None:
    bad = [
        "casambi/light//set",
        "casambi/light/256/set",
        "casambi/light/012/set",
        "casambi/light/1x/set",
        "casambi/light/12/state",
        "casambi/light/3c/set",
        "casambi/light/3c8/set",
        "casambi/light/c1/set",
        "other/light/1/set",
        "casambi/light/1/set/extra",
        "casambi/light/-1/set",
    ]
    for t in bad:
        assert parse_light_set(t) is None, t
    assert parse_scene_set("casambi/scene/x/set") is None
    assert parse_scene_set("casambi/light/1/set") is None
