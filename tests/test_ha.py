"""Discovery documents, light states and light commands as Home Assistant reads and sends them."""

from __future__ import annotations

import json
from typing import Any

from casambi_bridge import ha_discovery as ha
from casambi_bridge import topics
from casambi_bridge.casambi_model import (
    MAX_STATE,
    NAME_LEN,
    Control,
    ControlType,
    FixtureType,
    Group,
    Network,
    Scene,
    Unit,
)
from casambi_bridge.command_queue import PENDING_MAX_AGE_MS


def ted() -> FixtureType:
    return FixtureType(
        id=526,
        model="CBU-TED",
        state_len=2,
        control=[Control(ControlType.Overheat, 0, 2, 0, True), Control(ControlType.Dimmer, 2, 8, 255, False)],
    )


def xpress() -> FixtureType:  # fixture 239: a battery byte and a revision
    return FixtureType(
        id=239,
        model="Xpress",
        state_len=3,
        control=[Control(ControlType.Battery, 0, 8, 0, True), Control(ControlType.Other, 8, 16, 0, True)],
    )


def two_channel() -> FixtureType:
    return FixtureType(
        id=4031,
        model="CBU-PWM4 2xDIM",
        state_len=2,
        control=[
            Control(ControlType.Dimmer, 0, 8, 255, False),
            Control(ControlType.Dimmer, 8, 8, 255, False),
        ],
    )


def relay() -> FixtureType:
    return FixtureType(
        id=5678, model="CBU-ASD RELAY", state_len=1, control=[Control(ControlType.OnOff, 0, 1, 1, False)]
    )


def unit(id: int, name: str, b0: int, b1: int, on: bool = True) -> Unit:
    return Unit(
        device_id=id,
        uuid="01234567-89ab-cdef-0123-456789abcdef",
        name=name,
        firmware="12800",
        raw=bytearray(bytes([b0, b1]).ljust(MAX_STATE, b"\0")),
        reported=True,
        heard=True,
        online=True,
        on=on,
    )


BRIDGE = ha.Bridge("build", "bridge-test", 8080)


def parsed(text: str | None) -> Any:
    assert text is not None
    return json.loads(text)


def test_dimmer_light_component() -> None:
    d = ha.light_cmp(unit(12, 'Ceiling "1"', 0, 0), ted(), -1, {})
    assert d["p"] == "light"
    assert d["name"] is None  # the device's main entity: it takes the device's name
    assert d["unique_id"] == "casambi_0123456789abcdef0123456789abcdef"
    assert d["schema"] == "json"
    assert d["command_topic"] == "casambi/light/12/set"
    assert d["state_topic"] == "casambi/light/12/state"
    assert d["supported_color_modes"] == ["brightness"]
    assert d["flash"] is False and d["transition"] is False
    assert d["availability_mode"] == "all"
    assert [a["topic"] for a in d["availability"]] == [
        "casambi/bridge/availability",
        "casambi/bridge/mesh",
        "casambi/light/12/state",
    ]
    assert "default_entity_id" not in d and "device" not in d and "origin" not in d


def test_a_replaced_integration_s_entity_ids() -> None:
    ids = {"casambi_0123456789abcdef0123456789abcdef": "light.kitchen_island"}
    d = ha.light_cmp(unit(12, "Isla", 0, 0), ted(), -1, ids)
    assert d["default_entity_id"] == "light.kitchen_island"


def test_channel_and_switch_components() -> None:
    d = ha.light_cmp(unit(3, "Strip", 0, 0), two_channel(), 1, {})
    assert d["name"] == "Channel 2"
    assert d["unique_id"] == "casambi_0123456789abcdef0123456789abcdef_ch1"
    assert d["command_topic"] == "casambi/light/3c1/set"
    assert ha.light_cmp(unit(4, "Pump", 0, 0), relay(), -1, {})["supported_color_modes"] == ["onoff"]


def test_a_unit_s_device_payload() -> None:
    """Home Assistant's device discovery: one message, the device and every entity on it."""
    n = Network(units=[unit(3, 'Strip "A"', 0, 0)], types=[two_channel()])
    n.units[0].type = 0
    d = json.loads(
        ha.device_payload(ha.unit_device(n.units[0], two_channel()), ha.unit_cmps(n, 0, {}, [1]), BRIDGE)
    )
    assert d["dev"] == {
        "identifiers": ["casambi_0123456789abcdef0123456789abcdef"],
        "name": 'Strip "A"',
        "manufacturer": "Casambi",
        "model": "CBU-PWM4 2xDIM",
        "sw_version": "12800",
        "via_device": "casambi_bridge",
    }
    assert d["o"] == {"name": "casambi-bridge", "sw": "build"}
    assert list(d["cmps"]) == ["light_ch0", "light_ch1", "button2"]
    assert d["cmps"]["button2"]["p"] == "event"
    assert d["cmps"]["button2"]["event_types"] == ["press_start", "press_end", "long_press_end"]
    assert topics.device_topic("casambi_x") == "homeassistant/device/casambi_x/config"


def test_battery_sensor_component() -> None:
    """The Xpress reports itself offline in every public record (casambi-bt-hass#33, #94): its battery
    must stay available regardless."""
    d = ha.reading_cmp(unit(33, "Switch", 0, 0), xpress(), ControlType.Battery, {})
    assert d["p"] == "sensor"
    assert d["name"] == "Battery"
    assert d["unique_id"] == "casambi_0123456789abcdef0123456789abcdef_battery"
    assert d["state_topic"] == "casambi/unit/33/state"
    assert d["value_template"] == "{{ value_json.battery }}"
    assert (d["device_class"], d["unit_of_measurement"], d["state_class"]) == ("battery", "%", "measurement")
    assert d["entity_category"] == "diagnostic"
    assert [a["topic"] for a in d["availability"]] == ["casambi/bridge/availability", "casambi/bridge/mesh"]


def test_overheat_sensor_component() -> None:
    d = ha.reading_cmp(unit(12, "Ceiling", 0, 0), ted(), ControlType.Overheat, {})
    assert d["p"] == "binary_sensor"
    assert d["name"] == "Overheat"
    assert d["unique_id"] == "casambi_0123456789abcdef0123456789abcdef_overheat"
    assert d["json_attributes_topic"] == "casambi/unit/12/state"
    assert d["device_class"] == "problem" and d["entity_category"] == "diagnostic"
    assert "value_json.online" in d["availability"][2]["value_template"]


def test_unit_states_carry_the_readings_the_fixture_has() -> None:
    sw = unit(33, "Switch", 0x63, 0x00)
    sw.raw[2] = 0x09
    sw.online = False
    assert ha.unit_state(sw, xpress()) == '{"battery":99,"battery_raw":99,"online":false}'
    sw.raw[0] = 0  # no reading
    assert ha.unit_state(sw, xpress()) == '{"battery":null,"battery_raw":0,"online":false}'
    assert ha.unit_state(unit(12, "Ceiling", 0x22, 0x03), ted()) == '{"overheat":2,"online":true}'
    assert ha.unit_state(unit(3, "Strip", 0x10, 0x20), two_channel()) is None
    echoed = unit(12, "Ceiling", 0x22, 0x03)
    echoed.heard = False  # a sent state's echo, or nothing since boot: the retained value stands
    assert ha.unit_state(echoed, ted()) is None


def test_scene_link_and_sensor_components() -> None:
    d = ha.scene_cmp(Scene(11, "Evening"), {})
    assert d["p"] == "scene"
    assert d["unique_id"] == "casambi_scene_11"
    assert d["command_topic"] == "casambi/scene/11/set"
    assert d["payload_on"] == "ON"
    assert d["availability"][1]["topic"] == "casambi/bridge/mesh"
    assert ha.bridge_device(BRIDGE)["configuration_url"] == "http://bridge-test:8080/"
    assert (
        ha.bridge_device(ha.Bridge("build", "bridge-test", 80))["configuration_url"] == "http://bridge-test/"
    )
    d = ha.link_cmp({})
    assert (d["p"], d["device_class"], d["state_topic"]) == (
        "binary_sensor",
        "connectivity",
        "casambi/bridge/link",
    )
    for b in ha.BRIDGE_SENSORS:
        d = ha.bridge_sensor_cmp(b, {})
        assert d["p"] == "sensor" and d["state_topic"] == "casambi/bridge/state"
        # A point in time: a unit or a state class would make Home Assistant expect a number.
        if b.key in ("uptime", "link_since"):
            assert d["device_class"] == ("uptime" if b.key == "uptime" else "timestamp")
            assert d.get("unit_of_measurement") is None and d.get("state_class") is None


def test_serving_unit_sensor_component() -> None:
    serving = next(b for b in ha.BRIDGE_SENSORS if b.key == "gateway_unit")
    d = ha.bridge_sensor_cmp(serving, {})
    assert d["name"] == "Serving unit"
    assert d["unique_id"] == "casambi_bridge_gateway_unit"
    assert d["value_template"] == "{{ value_json.gateway_unit }}"
    assert d["entity_category"] == "diagnostic"


def test_bridge_state_says_null_for_what_is_unknown() -> None:
    out = ha.bridge_state(ha.BridgeState(drops=3, revision=160))
    assert out
    d = parsed(out)
    assert '"gateway_unit":null' in out
    assert '"gateway_rssi":null' in out
    assert '"link_since":null' in out
    assert '"uptime":null' in out
    assert d["drops"] == 3
    assert d["revision"] == 160


def test_the_largest_bridge_state_fits() -> None:
    """A truncated document would make every bridge sensor unknown. The C++ test's buffer bounds
    (kBridgeStateBytes, and a 64-byte buffer refused) have no counterpart: there are no buffers."""
    name = '"' * (NAME_LEN - 1)  # every byte escaped
    s = ha.BridgeState(-128, 0xFFFFFFFF, 0xFFFFFFFF, 4102444800, 4102444800, 0xFFFFFFFF, name)
    out = ha.bridge_state(s)
    assert out
    d = parsed(out)
    assert d["gateway_unit"] == name
    assert d["revision"] == 0xFFFFFFFF
    assert d["uptime"] == "2100-01-01T00:00:00Z"


def test_times_for_timestamp_sensors() -> None:
    d: dict[str, Any] = {}
    ha.set_time(d, "boot", True, 1700000000)
    ha.set_time(d, "since", False, 1700000000)
    assert json.dumps(d, separators=(",", ":")) == '{"boot":"2023-11-14T22:13:20Z","since":null}'


def test_light_states() -> None:
    d = parsed(ha.light_state(unit(12, "Ceiling", 0x22, 0x03), ted(), -1))
    assert d["state"] == "ON"
    assert d["brightness"] == 200
    assert d["color_mode"] == "brightness"
    assert d["online"] is True
    assert parsed(ha.light_state(unit(12, "Ceiling", 0x22, 0x03, False), ted(), -1))["state"] == "OFF"
    d = parsed(ha.light_state(unit(3, "Strip", 0x00, 0x80, False), two_channel(), 1))
    assert d["state"] == "ON"
    assert d["brightness"] == 128
    d = parsed(ha.light_state(unit(3, "Strip", 0x80, 0x00), two_channel(), 1))
    assert d["state"] == "OFF"
    assert d["brightness"] == 0
    d = parsed(ha.light_state(unit(4, "Pump", 0x01, 0), relay(), -1))
    assert d["state"] == "ON"
    assert d["color_mode"] == "onoff"
    assert type(d.get("brightness")) is not int
    assert parsed(ha.light_state(unit(4, "Pump", 0x00, 0), relay(), -1))["state"] == "OFF"
    gone = unit(12, "Ceiling", 0x22, 0x03)
    gone.online = False
    assert parsed(ha.light_state(gone, ted(), -1))["online"] is False


def test_light_commands() -> None:
    c = ha.parse_light_command(b'{"state":"ON","brightness":120,"transition":2}')
    assert c is not None
    assert c.on
    assert c.brightness == 120
    c = ha.parse_light_command(b'{"state":"OFF"}')
    assert c is not None
    assert not c.on
    assert c.brightness == -1
    for bad in (b'{"brightness":10}', b'{"state":"on"}', b'{"state":"ON","brightness":300}', b"ON", b""):
        assert ha.parse_light_command(bad) is None, bad


def test_mesh_hold() -> None:
    h = ha.MeshHold()
    assert not h.online(False, 0)  # no session yet: nothing would be sent soon
    assert h.online(True, 1000)
    assert h.online(False, 2000)
    assert h.online(False, 2000 + PENDING_MAX_AGE_MS - 1)
    assert not h.online(False, 2000 + PENDING_MAX_AGE_MS)
    assert not h.online(False, 2000 + 0xFFFFF000)  # stays down when the clock comes round
    assert h.online(True, 5000)
    assert h.online(False, 0xFFFFFF00)  # a drop across the 32-bit ms rollover
    assert h.online(False, 0x00001000)
    assert not h.online(False, (0xFFFFFF00 + PENDING_MAX_AGE_MS) & 0xFFFFFFFF)


def test_link_since() -> None:
    link = ha.LinkSince()
    assert link.update(False, True, 0, 0, 1000) == 0
    assert link.update(True, False, 1, 5000, 1000) == 0  # the clock is not set yet
    assert link.update(True, True, 1, 5000, 1000) == 995
    assert link.update(True, True, 1, 65999, 1061) == 995  # not 996: the clocks' rounding
    assert link.update(True, True, 2, 2000, 2000) == 1998  # a new session
    assert link.update(False, True, 2, 0, 2010) == 0
    assert link.update(True, True, 2, 3000, 2020) == 2017


def add_unit(n: Network, uuid: str, t: FixtureType) -> None:
    u = unit(n.nunits + 1, "Unit", 0, 0)
    u.uuid = uuid
    u.type = n.ntypes
    n.types.append(t)
    n.units.append(u)


def bit(i: int) -> int:
    return 1 << i


def house() -> Network:
    """Units 1-5: a TED on at 200, a TED off, a 2xDIM at 16 and 128, a relay on, an Xpress."""
    n = Network()
    add_unit(n, "00000000-0000-4000-8000-000000000001", ted())
    add_unit(n, "00000000-0000-4000-8000-000000000002", ted())
    add_unit(n, "00000000-0000-4000-8000-000000000003", two_channel())
    add_unit(n, "00000000-0000-4000-8000-000000000004", relay())
    add_unit(n, "00000000-0000-4000-8000-000000000005", xpress())
    raw = ((0x22, 0x03), (0x22, 0x03), (0x10, 0x80), (0x01, 0), (0x63, 0))
    for i in range(5):
        n.units[i].raw[0:2] = bytes(raw[i])
    n.units[1].on = False
    n.units[4].online = False
    n.groups = [Group(3, "Hall", bit(0) | bit(1)), Group(7, "Pumps", bit(3) | bit(4))]
    return n


def test_group_and_all_components() -> None:
    g_house = house()
    d = ha.group_cmp(g_house, 0, {})
    assert d["p"] == "light"
    assert d["name"] is None  # the main entity of the group's own device, named after it
    assert d["unique_id"] == "casambi_group_3"
    assert d["command_topic"] == "casambi/group/3/set"
    assert d["state_topic"] == "casambi/group/3/state"
    assert d["supported_color_modes"] == ["brightness"]
    assert d["availability"][2]["topic"] == "casambi/group/3/state"
    # Its members, as Home Assistant shows a group light's: the two TEDs' lights.
    assert d["group"] == [
        "casambi_00000000000040008000000000000001",
        "casambi_00000000000040008000000000000002",
    ]
    assert ha.group_cmp(g_house, 1, {})["supported_color_modes"] == ["onoff"]  # a relay and a switch
    d = ha.group_cmp(g_house, -1, {})
    assert d["name"] == "All lights"
    assert d["unique_id"] == "casambi_bridge_all"
    assert d["command_topic"] == "casambi/all/set"
    assert len(d["group"]) == 5  # two TEDs, both channels of the 2xDIM, the relay; not the Xpress


def test_the_bridge_network_and_group_devices() -> None:
    g_house = house()
    g_house.name = "Home"
    g_house.scenes.append(Scene(5, "Bar"))
    d = json.loads(ha.device_payload(ha.bridge_device(BRIDGE), ha.bridge_cmps(g_house, {}), BRIDGE))
    assert d["dev"]["identifiers"] == ["casambi_bridge"]
    keys = list(d["cmps"])
    assert keys[:1] == ["link"] and not [k for k in keys if k == "all" or k.startswith(("group_", "scene_"))]
    assert all("p" in c for c in d["cmps"].values())
    # The network: All lights and the scenes, named after it as Home Assistant does ("Home Bar").
    d = json.loads(ha.device_payload(ha.network_device(g_house), ha.network_cmps(g_house, {}), BRIDGE))
    assert d["dev"]["identifiers"] == ["casambi_network"] and d["dev"]["name"] == "Home"
    assert d["dev"]["via_device"] == "casambi_bridge"
    assert list(d["cmps"]) == ["all", "scene_5"]
    # A group: its own device, the group light its main entity.
    d = json.loads(ha.device_payload(ha.group_device(g_house, 1), ha.group_cmps(g_house, 1, {}), BRIDGE))
    assert d["dev"]["identifiers"] == ["casambi_group_7"] and d["dev"]["name"] == "Pumps"
    assert d["dev"]["via_device"] == "casambi_network"
    assert list(d["cmps"]) == ["light"] and d["cmps"]["light"]["unique_id"] == "casambi_group_7"
    assert ha.group_object_id(g_house, 1) == "casambi_group_7"


def test_group_states_aggregate_their_members() -> None:
    """Home Assistant's own group light: on when any member is, at the mean level of those that are,
    available when any member is."""
    g_house = house()
    out = ha.group_state(g_house, 0)
    assert out == '{"state":"ON","brightness":200,"color_mode":"brightness","online":true}'
    # The TED at 200, the 2xDIM's higher channel (128), the relay as 255; not the switch.
    assert parsed(ha.group_state(g_house, -1))["brightness"] == 194
    assert ha.group_state(g_house, 1) == '{"state":"ON","color_mode":"onoff","online":true}'

    for i in range(5):
        g_house.units[i].on = False
    g_house.units[2].raw[0] = g_house.units[2].raw[1] = 0
    assert ha.group_state(g_house, -1) == '{"state":"OFF","color_mode":"brightness","online":true}'

    g_house.units[0].online = False
    assert parsed(ha.group_state(g_house, 0))["online"] is True
    g_house.units[1].online = False
    assert parsed(ha.group_state(g_house, 0))["online"] is False

    g_house.units[0].reported = g_house.units[1].reported = (
        False  # nothing since boot: the retained state stands
    )
    assert ha.group_state(g_house, 0) is None


def gone_from(old: Network, fresh: Network) -> str:
    return "".join(
        f"{oid} {','.join(gone) or 'ALL'} {' '.join(states) or '-'}\n"
        for oid, gone, states in ha.each_gone(old, fresh)
    )


def test_what_left_the_network() -> None:
    g_old, g_fresh = Network(), Network()
    add_unit(g_old, "00000000-0000-4000-8000-00000000000a", ted())
    add_unit(g_old, "00000000-0000-4000-8000-00000000000b", two_channel())
    add_unit(g_old, "00000000-0000-4000-8000-00000000000c", relay())
    add_unit(g_old, "00000000-0000-4000-8000-00000000000d", xpress())
    g_old.scenes += [Scene(1, "Kept"), Scene(2, "Gone")]
    g_old.groups += [Group(1, "Kept", 1), Group(2, "Gone", 1)]
    add_unit(g_fresh, "00000000-0000-4000-8000-00000000000A", ted())  # the same uuid, other case
    add_unit(g_fresh, "00000000-0000-4000-8000-00000000000b", ted())  # reprofiled to one dimmer
    g_fresh.scenes.append(Scene(1, "Kept"))
    g_fresh.groups.append(Group(1, "Kept", 1))
    assert gone_from(g_old, g_fresh) == (
        "casambi_0000000000004000800000000000000b light_ch0:light,light_ch1:light "
        "casambi/light/2c0/state casambi/light/2c1/state\n"
        "casambi_0000000000004000800000000000000c ALL casambi/light/3/state\n"
        "casambi_0000000000004000800000000000000d ALL casambi/unit/4/state\n"
        "casambi_network scene_2:scene -\n"
        "casambi_group_2 ALL casambi/group/2/state\n"
    )
    assert gone_from(g_old, g_old) == ""
    marked = ha.removal({"light": {"p": "light", "x": 1}}, ["light_ch0:light"])
    assert marked == {"light": {"p": "light", "x": 1}, "light_ch0": {"p": "light"}}
