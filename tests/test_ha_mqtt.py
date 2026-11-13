"""The MQTT bridge's own logic, and its publishing against a fake client: no broker, no socket."""

from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

import pytest

from casambi_bridge import ha_discovery as ha
from casambi_bridge import ha_mqtt, mesh, topics
from casambi_bridge.casambi_model import (
    MAX_STATE,
    Control,
    ControlType,
    FixtureType,
    Group,
    Network,
    Scene,
    Unit,
)
from casambi_bridge.command_queue import Command
from casambi_bridge.config import Config
from casambi_bridge.log import log_render_all


def config(host: str) -> Config:
    return Config(casambi_address="00:00:5e:00:53:01", casambi_password="change-me", mqtt_host=host)


def network() -> Network:
    """Unit 1, a dimmer at 200 in group 3; scene 11."""
    n = Network(revision=7)
    n.types.append(
        FixtureType(id=1, model="Dimmer", state_len=1, control=[Control(ControlType.Dimmer, 0, 8, 255)])
    )
    raw = bytearray(MAX_STATE)
    raw[0] = 200
    n.units.append(
        Unit(
            device_id=1,
            uuid="00000000-0000-4000-8000-000000000001",
            name="Hall",
            type=0,
            raw=raw,
            reported=True,
        )
    )
    n.units[0].online = n.units[0].on = True
    n.groups.append(Group(3, "Hall lights", 1))
    n.scenes.append(Scene(11, "Evening"))
    return n


def test_next_retry_doubles_up_to_a_minute() -> None:
    waits = [ha_mqtt.RETRY_MIN_MS]
    for _ in range(5):
        waits.append(ha_mqtt.next_retry(waits[-1]))
    assert waits == [5000, 10000, 20000, 40000, 60000, 60000]


def test_commands_from_the_set_topics() -> None:
    c = ha_mqtt.command_for("casambi/light/12/set", b'{"state":"ON","brightness":128}', 42)
    assert isinstance(c, Command)
    assert (c.kind, c.id, c.channel, c.at_ms, c.source) == (
        Command.Kind.Light,
        12,
        -1,
        42,
        Command.Source.Mqtt,
    )
    assert (c.light.on, c.light.brightness) == (True, 128)
    c = ha_mqtt.command_for("casambi/light/3c1/set", b'{"state":"OFF"}', 0)
    assert isinstance(c, Command)
    assert (c.kind, c.id, c.channel, c.light.on, c.light.brightness) == (Command.Kind.Light, 3, 1, False, -1)
    c = ha_mqtt.command_for("casambi/group/3/set", b'{"state":"ON"}', 0)
    assert isinstance(c, Command)
    assert (c.kind, c.id, c.channel) == (Command.Kind.Group, 3, -1)
    c = ha_mqtt.command_for("casambi/all/set", b'{"state":"OFF"}', 0)
    assert isinstance(c, Command)
    assert (c.kind, c.id, c.channel) == (Command.Kind.All, 0, -1)
    c = ha_mqtt.command_for("casambi/scene/11/set", b"ON", 0)  # a scene's payload is not read
    assert isinstance(c, Command)
    assert (c.kind, c.id, c.channel) == (Command.Kind.Scene, 11, -1)


def test_what_is_not_a_command() -> None:
    assert ha_mqtt.command_for("casambi/light/12/set", b"ON", 0) == "unreadable command"
    assert (
        ha_mqtt.command_for("casambi/group/3/set", b'{"state":"ON","brightness":256}', 0)
        == "unreadable command"
    )
    for topic in (
        "casambi/light/12/state",
        "casambi/light/256/set",
        "casambi/light/3c8/set",
        topics.HA_STATUS,
    ):
        assert ha_mqtt.command_for(topic, b'{"state":"ON"}', 0) is None


def test_the_serving_unit_by_name_or_id() -> None:
    n = network()
    assert ha_mqtt.serving_unit(n, 1) == "Hall"
    n.units[0].name = ""
    assert ha_mqtt.serving_unit(n, 1) == "unit 1"
    assert ha_mqtt.serving_unit(n, 99) == "unit 99"
    assert ha_mqtt.serving_unit(n, 300) == "unit 300"


def test_without_a_host_nothing_connects(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_a: Any, **_k: Any) -> None:
        raise AssertionError("a client was made with MQTT off")

    monkeypatch.setattr(ha_mqtt.mqtt, "Client", refuse)
    ha_mqtt.begin(config(""), network())
    ha_mqtt.loop()  # the mesh stub raises if anything reads it
    ha_mqtt.announce_again()
    ha_mqtt.retract(Network())
    ha_mqtt.end()
    assert ha_mqtt.status() == {
        "enabled": False,
        "connected": None,
        "state": "off",
        "publish_age_s": None,
        "reconnects": 0,
    }
    assert any(line.endswith("MQTT off: MQTT_HOST is empty") for line in log_render_all(False))


@dataclass
class Info:
    rc: int = 0

    def wait_for_publish(self, timeout: float | None = None) -> None:
        pass


class FakeClient:
    """Records what is published; the network loop waits for disconnect()."""

    def __init__(self, *_a: Any, **_k: Any) -> None:
        self.published: list[tuple[str, str, bool]] = []
        self.subscribed: list[str] = []
        self.connected = False
        self.done = threading.Event()
        self.on_connect: Any = None
        self.on_disconnect: Any = None
        self.on_message: Any = None

    def username_pw_set(self, *_a: Any) -> None:
        pass

    def will_set(self, *_a: Any, **_k: Any) -> None:
        pass

    def connect(self, *_a: Any) -> int:
        return 0

    def loop_forever(self) -> int:
        self.done.wait(5)
        return 0

    def disconnect(self) -> int:
        self.connected = False
        self.done.set()
        return 0

    def is_connected(self) -> bool:
        return self.connected

    def subscribe(self, topic: str) -> None:
        self.subscribed.append(topic)

    def publish(self, topic: str, payload: str, retain: bool = False) -> Info:
        self.published.append((topic, payload, retain))
        return Info()

    def topics(self) -> list[str]:
        return [t for t, _p, _r in self.published]


def test_a_connection_announces_and_commands_reach_the_mesh(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ha_mqtt.mqtt, "Client", FakeClient)
    monkeypatch.setattr(mesh, "ready", lambda: True)
    monkeypatch.setattr(mesh, "settling", lambda: False)
    monkeypatch.setattr(mesh, "stats", lambda: mesh.Stats(link_rssi=-70, gateway_unit=1, sessions=1))
    monkeypatch.setattr(mesh, "take_changed", lambda: 0)
    submitted: list[Command] = []

    def submit(c: Command) -> tuple[bool, int]:
        submitted.append(c)
        return True, len(submitted)

    monkeypatch.setattr(mesh, "submit", submit)

    ha_mqtt.begin(config("broker.example"), network())
    client = ha_mqtt._s.client
    assert isinstance(client, FakeClient)
    try:
        assert ha_mqtt.status()["state"] == "connecting"
        ha_mqtt.loop()
        assert client.published == []  # nothing before the broker answers

        client.connected = True
        client.on_connect(client, None, None, SimpleNamespace(is_failure=False), None)
        expected = [topics.LIGHT_SET_FILTER, topics.SCENE_SET_FILTER, topics.GROUP_SET_FILTER, topics.ALL_SET]
        assert client.subscribed == [*expected, topics.HA_STATUS]
        ha_mqtt.loop()
        sent = client.topics()
        # Link and mesh go before availability: both may still say online from before a restart.
        assert sent[:3] == [topics.MESH, topics.LINK, topics.AVAILABILITY]
        assert all(retained for _t, _p, retained in client.published)
        configs = [t for t in sent if t.startswith("homeassistant/")]
        # Device discovery: the bridge first (the network names it as its via_device, the groups and
        # units the network or the bridge), then the network, its groups, and the unit.
        assert configs == [
            topics.device_topic("casambi_bridge"),
            topics.device_topic("casambi_network"),
            topics.device_topic("casambi_group_3"),
            topics.device_topic("casambi_00000000000040008000000000000001"),
        ]
        bridge = json.loads(next(p for t, p, _r in client.published if t == configs[0]))
        assert len(bridge["cmps"]) == 1 + len(ha.BRIDGE_SENSORS)  # link, sensors
        net_doc = json.loads(next(p for t, p, _r in client.published if t == configs[1]))
        assert len(net_doc["cmps"]) == 1 + 1  # all, scene
        for t in ("casambi/light/1/state", "casambi/group/3/state", "casambi/all/state", topics.BRIDGE_STATE):
            assert t in sent
        status = ha_mqtt.status()
        assert (status["enabled"], status["connected"], status["state"]) == (True, True, "connected")
        assert status["publish_age_s"] == 0

        client.published.clear()
        monkeypatch.setattr(ha_mqtt, "ANNOUNCE_DELAY_MS", (60000, 60000))
        client.on_message(client, None, SimpleNamespace(topic=topics.HA_STATUS, payload=b"online"))
        ha_mqtt.loop()
        assert topics.AVAILABILITY not in client.topics()  # a random pause first, as Home Assistant asks
        ha_mqtt._s.announce_wait = 0
        ha_mqtt.loop()
        assert topics.AVAILABILITY in client.topics()  # Home Assistant restarted: everything again

        client.on_message(
            client, None, SimpleNamespace(topic="casambi/light/1/set", payload=b'{"state":"OFF"}')
        )
        client.on_message(client, None, SimpleNamespace(topic="casambi/light/1/set", payload=b"OFF"))
        assert [(c.kind, c.id, c.light.on) for c in submitted] == [(Command.Kind.Light, 1, False)]

        client.published.clear()
        ha_mqtt.end()
        assert client.published == [(topics.AVAILABILITY, "offline", True)]
        assert ha_mqtt.status()["state"] == "off"
    finally:
        ha_mqtt.end()
        client.done.set()


def test_a_button_s_first_press_announces_its_entity(monkeypatch: pytest.MonkeyPatch) -> None:
    from casambi_bridge.switch_events import Event

    monkeypatch.setattr(ha_mqtt.mqtt, "Client", FakeClient)
    monkeypatch.setattr(ha_mqtt, "FIRST_EVENT_DELAY_S", 0.05)
    monkeypatch.setattr(mesh, "ready", lambda: True)
    monkeypatch.setattr(mesh, "settling", lambda: False)
    monkeypatch.setattr(mesh, "stats", lambda: mesh.Stats())
    monkeypatch.setattr(mesh, "take_changed", lambda: 0)
    saved: list[dict[str, list[int]]] = []
    ids = {"casambi_00000000000040008000000000000001": "light.hall_ceiling"}
    ha_mqtt.begin(config("broker.example"), network(), ids, {}, saved.append)
    client = ha_mqtt._s.client
    assert isinstance(client, FakeClient)
    device = topics.device_topic("casambi_00000000000040008000000000000001")
    try:
        assert mesh._switch_listener is ha_mqtt._on_switch
        client.connected = True
        ha_mqtt._on_switch(Event(1, "button", 0, "press", 0))
        ha_mqtt._on_switch(Event(1, "button", 0, "short_release", 0, held_ms=120))
        time.sleep(0.2)
        doc = json.loads(next(p for t, p, _r in client.published if t == device))
        assert doc["cmps"]["button1"]["p"] == "event"
        assert doc["cmps"]["light"]["default_entity_id"] == "light.hall_ceiling"
        assert saved[-1] == {"1": [0]}  # kept for the next start
        events = [(p, r) for t, p, r in client.published if t == "casambi/unit/1/button/1"]
        assert sorted(json.loads(p)["event_type"] for p, _r in events) == ["press_end", "press_start"]
        assert not any(r for _p, r in events)  # events are not retained
        assert sum(t == device for t, _p, _r in client.published) == 1  # announced once
        ha_mqtt._on_switch(Event(99, "button", 0, "press", 0))  # not a unit of this network
        assert not any("/unit/99/" in t for t, _p, _r in client.published)
    finally:
        ha_mqtt.end()
        mesh.set_switch_listener(None)
        client.done.set()


def test_buttons_heard_before_are_announced_at_the_start(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ha_mqtt.mqtt, "Client", FakeClient)
    monkeypatch.setattr(mesh, "ready", lambda: True)
    monkeypatch.setattr(mesh, "settling", lambda: False)
    monkeypatch.setattr(mesh, "stats", lambda: mesh.Stats())
    monkeypatch.setattr(mesh, "take_changed", lambda: 0)
    ha_mqtt.begin(config("broker.example"), network(), {}, {"1": [2]})
    client = ha_mqtt._s.client
    assert isinstance(client, FakeClient)
    try:
        client.connected = True
        client.on_connect(client, None, None, SimpleNamespace(is_failure=False), None)
        ha_mqtt.loop()
        device = topics.device_topic("casambi_00000000000040008000000000000001")
        doc = json.loads(next(p for t, p, _r in client.published if t == device))
        assert "button3" in doc["cmps"]
    finally:
        ha_mqtt.end()
        mesh.set_switch_listener(None)
        client.done.set()
