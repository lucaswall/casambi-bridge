"""Discovery documents, light states and light commands as Home Assistant reads and sends them."""

from __future__ import annotations

import json
from typing import Any

from casambi_bridge import ha_discovery as ha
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


def test_dimmer_light_config() -> None:
    out = ha.light_config(unit(12, 'Ceiling "1"', 0, 0), ted(), -1, BRIDGE)
    assert out
    d = parsed(out)
    assert d["name"] is None
    assert '"name":null' in out
    assert d["unique_id"] == "casambi_0123456789abcdef0123456789abcdef"
    assert d["schema"] == "json"
    assert d["command_topic"] == "casambi/light/12/set"
    assert d["state_topic"] == "casambi/light/12/state"
    assert d["supported_color_modes"][0] == "brightness"
    assert d["flash"] is False
    assert d["transition"] is False
    assert d["availability_mode"] == "all"
    assert len(d["availability"]) == 3
    assert d["availability"][1]["topic"] == "casambi/bridge/mesh"
    assert d["availability"][2]["topic"] == "casambi/light/12/state"
    assert d["origin"]["name"] == "casambi-bridge"
    assert d["origin"]["sw_version"] == "build"
    assert d["device"]["name"] == 'Ceiling "1"'
    assert d["device"]["model"] == "CBU-TED"
    assert d["device"]["via_device"] == "casambi_bridge"


def test_channel_and_switch_configs() -> None:
    out = ha.light_config(unit(3, "Strip", 0, 0), two_channel(), 1, BRIDGE)
    assert out
    d = parsed(out)
    assert d["name"] == "Channel 2"
    assert d["unique_id"] == "casambi_0123456789abcdef0123456789abcdef_ch1"
    assert d["command_topic"] == "casambi/light/3c1/set"
    assert d["device"]["identifiers"][0] == "casambi_0123456789abcdef0123456789abcdef"
    out = ha.light_config(unit(4, "Pump", 0, 0), relay(), -1, BRIDGE)
    assert out
    assert parsed(out)["supported_color_modes"][0] == "onoff"


def test_existing_configs_are_byte_identical() -> None:
    """Home Assistant keys nothing on these bytes, but a change to them is a change to every light it has:
    the shared helpers must leave them as they were. The device and origin fields are this service's,
    not the firmware's; the topics and unique ids are the firmware's, unchanged."""
    assert ha.light_config(unit(12, 'Ceiling "1"', 0, 0), ted(), -1, BRIDGE) == (
        r"""{"name":null,"unique_id":"casambi_0123456789abcdef0123456789abcdef","schema":"json","command_topic":"casambi/light/12/set","state_topic":"casambi/light/12/state","supported_color_modes":["brightness"],"flash":false,"transition":false,"availability":[{"topic":"casambi/bridge/availability"},{"topic":"casambi/bridge/mesh"},{"topic":"casambi/light/12/state","value_template":"{{ 'online' if value_json.online else 'offline' }}"}],"availability_mode":"all","device":{"identifiers":["casambi_0123456789abcdef0123456789abcdef"],"name":"Ceiling \"1\"","manufacturer":"Casambi","model":"CBU-TED","sw_version":"12800","via_device":"casambi_bridge"},"origin":{"name":"casambi-bridge","sw_version":"build"}}"""  # noqa: E501
    )
    assert ha.light_config(unit(3, "Strip", 0, 0), two_channel(), 1, BRIDGE) == (
        r"""{"name":"Channel 2","unique_id":"casambi_0123456789abcdef0123456789abcdef_ch1","schema":"json","command_topic":"casambi/light/3c1/set","state_topic":"casambi/light/3c1/state","supported_color_modes":["brightness"],"flash":false,"transition":false,"availability":[{"topic":"casambi/bridge/availability"},{"topic":"casambi/bridge/mesh"},{"topic":"casambi/light/3c1/state","value_template":"{{ 'online' if value_json.online else 'offline' }}"}],"availability_mode":"all","device":{"identifiers":["casambi_0123456789abcdef0123456789abcdef"],"name":"Strip","manufacturer":"Casambi","model":"CBU-PWM4 2xDIM","sw_version":"12800","via_device":"casambi_bridge"},"origin":{"name":"casambi-bridge","sw_version":"build"}}"""  # noqa: E501
    )
    assert ha.light_config(unit(4, "Pump", 0, 0), relay(), -1, BRIDGE) == (
        r"""{"name":null,"unique_id":"casambi_0123456789abcdef0123456789abcdef","schema":"json","command_topic":"casambi/light/4/set","state_topic":"casambi/light/4/state","supported_color_modes":["onoff"],"flash":false,"transition":false,"availability":[{"topic":"casambi/bridge/availability"},{"topic":"casambi/bridge/mesh"},{"topic":"casambi/light/4/state","value_template":"{{ 'online' if value_json.online else 'offline' }}"}],"availability_mode":"all","device":{"identifiers":["casambi_0123456789abcdef0123456789abcdef"],"name":"Pump","manufacturer":"Casambi","model":"CBU-ASD RELAY","sw_version":"12800","via_device":"casambi_bridge"},"origin":{"name":"casambi-bridge","sw_version":"build"}}"""  # noqa: E501
    )
    assert ha.scene_config(Scene(11, "Evening"), BRIDGE) == (
        r"""{"name":"Evening","unique_id":"casambi_scene_11","command_topic":"casambi/scene/11/set","payload_on":"ON","availability":[{"topic":"casambi/bridge/availability"},{"topic":"casambi/bridge/mesh"}],"availability_mode":"all","device":{"identifiers":["casambi_bridge"],"name":"Casambi Bridge","manufacturer":"casambi-bridge","model":"casambi-bridge","sw_version":"build","configuration_url":"http://bridge-test:8080/"},"origin":{"name":"casambi-bridge","sw_version":"build"}}"""  # noqa: E501
    )


def test_battery_sensor_config() -> None:
    """The Xpress reports itself offline in every public record (casambi-bt-hass#33, #94): its battery
    must stay available regardless."""
    out = ha.reading_config(unit(33, "Switch", 0, 0), xpress(), ControlType.Battery, BRIDGE)
    assert out
    d = parsed(out)
    assert d["name"] == "Battery"
    assert d["unique_id"] == "casambi_0123456789abcdef0123456789abcdef_battery"
    assert d["state_topic"] == "casambi/unit/33/state"
    assert d["value_template"] == "{{ value_json.battery }}"
    assert d["device_class"] == "battery"
    assert d["unit_of_measurement"] == "%"
    assert d["state_class"] == "measurement"
    assert d["entity_category"] == "diagnostic"
    assert len(d["availability"]) == 2
    assert d["availability"][0]["topic"] == "casambi/bridge/availability"
    assert d["availability"][1]["topic"] == "casambi/bridge/mesh"
    assert d["availability_mode"] == "all"
    assert d["device"]["identifiers"][0] == "casambi_0123456789abcdef0123456789abcdef"
    assert d["device"]["name"] == "Switch"
    assert d["device"]["model"] == "Xpress"
    assert d["device"]["via_device"] == "casambi_bridge"
    assert ha.reading_component(ControlType.Battery) == "sensor"


def test_overheat_sensor_config() -> None:
    out = ha.reading_config(unit(12, "Ceiling", 0, 0), ted(), ControlType.Overheat, BRIDGE)
    assert out
    d = parsed(out)
    assert d["name"] == "Overheat"
    assert d["unique_id"] == "casambi_0123456789abcdef0123456789abcdef_overheat"
    assert d["state_topic"] == "casambi/unit/12/state"
    assert d["json_attributes_topic"] == "casambi/unit/12/state"
    assert d["device_class"] == "problem"
    assert d["entity_category"] == "diagnostic"
    assert d.get("unit_of_measurement") is None
    assert len(d["availability"]) == 3
    assert d["availability"][2]["topic"] == "casambi/unit/12/state"
    assert "value_json.online" in d["availability"][2]["value_template"]
    assert d["device"]["name"] == "Ceiling"
    assert ha.reading_component(ControlType.Overheat) == "binary_sensor"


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


def test_scene_link_and_sensor_configs() -> None:
    out = ha.scene_config(Scene(11, "Evening"), BRIDGE)
    assert out
    d = parsed(out)
    assert d["unique_id"] == "casambi_scene_11"
    assert d["command_topic"] == "casambi/scene/11/set"
    assert d["payload_on"] == "ON"
    assert d["availability"][1]["topic"] == "casambi/bridge/mesh"
    assert d["device"]["identifiers"][0] == "casambi_bridge"
    assert d["device"]["configuration_url"] == "http://bridge-test:8080/"
    assert (
        ha.bridge_device(ha.Bridge("build", "bridge-test", 80))["configuration_url"] == "http://bridge-test/"
    )
    assert d["origin"]["name"] == "casambi-bridge"
    out = ha.link_config(BRIDGE)
    assert out
    d = parsed(out)
    assert d["device_class"] == "connectivity"
    assert d["state_topic"] == "casambi/bridge/link"
    assert d["origin"]["name"] == "casambi-bridge"
    for b in ha.BRIDGE_SENSORS:
        out = ha.bridge_sensor_config(b, BRIDGE)
        assert out
        d = parsed(out)
        assert d["state_topic"] == "casambi/bridge/state"
        assert d["origin"]["name"] == "casambi-bridge"
        # A point in time: a unit or a state class would make Home Assistant expect a number.
        if b.key in ("uptime", "link_since"):
            assert d["device_class"] == ("uptime" if b.key == "uptime" else "timestamp")
            assert d.get("unit_of_measurement") is None
            assert d.get("state_class") is None


def test_serving_unit_sensor_config() -> None:
    serving = next((b for b in ha.BRIDGE_SENSORS if b.key == "gateway_unit"), None)
    assert serving is not None
    out = ha.bridge_sensor_config(serving, BRIDGE)
    assert out
    d = parsed(out)
    assert d["name"] == "Serving unit"
    assert d["unique_id"] == "casambi_bridge_gateway_unit"
    assert d["value_template"] == "{{ value_json.gateway_unit }}"
    assert d["entity_category"] == "diagnostic"
    assert d.get("unit_of_measurement") is None
    assert d.get("state_class") is None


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


def test_group_and_all_configs() -> None:
    g_house = house()
    out = ha.group_config(g_house, 0, BRIDGE)
    assert out
    d = parsed(out)
    assert d["name"] == "Hall"
    assert d["unique_id"] == "casambi_group_3"
    assert d["schema"] == "json"
    assert d["command_topic"] == "casambi/group/3/set"
    assert d["state_topic"] == "casambi/group/3/state"
    assert d["supported_color_modes"][0] == "brightness"
    assert d["flash"] is False
    assert d["transition"] is False
    assert len(d["availability"]) == 3
    assert d["availability"][1]["topic"] == "casambi/bridge/mesh"
    assert d["availability"][2]["topic"] == "casambi/group/3/state"
    assert d["availability_mode"] == "all"
    assert d["device"]["identifiers"][0] == "casambi_bridge"
    out = ha.group_config(g_house, 1, BRIDGE)
    assert parsed(out)["supported_color_modes"][0] == "onoff"  # a relay and a switch
    out = ha.group_config(g_house, -1, BRIDGE)
    assert out
    d = parsed(out)
    assert d["name"] == "All lights"
    assert d["unique_id"] == "casambi_bridge_all"
    assert d["command_topic"] == "casambi/all/set"
    assert d["state_topic"] == "casambi/all/state"
    assert d["availability"][2]["topic"] == "casambi/all/state"
    assert d["supported_color_modes"][0] == "brightness"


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
        f"{component} {uid} {state or '-'}\n" for component, uid, state in ha.each_gone(old, fresh)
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
        "light casambi_0000000000004000800000000000000b_ch0 casambi/light/2c0/state\n"
        "light casambi_0000000000004000800000000000000b_ch1 casambi/light/2c1/state\n"
        "light casambi_0000000000004000800000000000000c casambi/light/3/state\n"
        "sensor casambi_0000000000004000800000000000000d_battery casambi/unit/4/state\n"
        "scene casambi_scene_2 -\n"
        "light casambi_group_2 casambi/group/2/state\n"
    )
    assert gone_from(g_old, g_old) == ""
