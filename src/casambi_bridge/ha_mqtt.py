"""The network as Home Assistant devices over MQTT discovery: lights, readings, groups, scenes and the
bridge's diagnostics; commands come back on the set topics (topics.py). Off when MQTT_HOST is empty.

The connection has its own thread, "mqtt": it connects, backs off, and runs paho's network loop, whose
callbacks (commands, Home Assistant's restart) run there. Everything is published from loop(), on the
main thread."""

from __future__ import annotations

import socket
import threading
import time
from dataclasses import dataclass, field
from typing import Any

import paho.mqtt.client as mqtt
from paho.mqtt.enums import CallbackAPIVersion

from . import ha_discovery as ha
from . import mesh, topics
from .casambi_model import ControlType, LightKind, Network, count_controls, light_kind
from .command_queue import Command
from .config import Config
from .log import logerror, logline, uptime_ms
from .timing import elapsed

_U32 = 0xFFFFFFFF

CLIENT_ID = "casambi-bridge"
# A broker that is down is tried every 5 s at first, then less often up to once a minute: every failed
# attempt is a log line.
RETRY_MIN_MS = 5000
RETRY_MAX_MS = 60000
KEEPALIVE_S = 30
# Gateway signal moves without an event to publish it on.
BRIDGE_STATE_MS = 60000
# end() waits this long for the offline message to leave and the thread to finish.
END_WAIT_S = 2.0

_SET_TOPICS = (topics.LIGHT_SET_FILTER, topics.SCENE_SET_FILTER, topics.GROUP_SET_FILTER, topics.ALL_SET)


@dataclass
class _Session:
    network: Network = field(default_factory=Network)
    enabled: bool = False
    client: mqtt.Client | None = None
    thread: threading.Thread | None = None
    stop: threading.Event = field(default_factory=threading.Event)
    host: str = ""
    port: int = 0
    bridge: ha.Bridge = field(default_factory=lambda: ha.Bridge("", ""))
    boot: int = 0  # unix seconds the service started
    state: str = "off"
    attempted: bool = False
    last_attempt: int = 0
    retry_ms: int = RETRY_MIN_MS  # the wait after the next failure
    wait_ms: int = RETRY_MIN_MS  # the wait before the next attempt
    connections: int = 0
    refused: str = ""  # the broker's answer to the last CONNECT, when it was a refusal
    up: bool = False
    fresh: bool = False  # connected since loop() last announced
    announce: bool = False  # Home Assistant restarted, or the network was reloaded: everything again
    link: int = -1  # what topics.LINK last said: -1 nothing yet
    mesh: int = -1  # and topics.MESH
    hold: ha.MeshHold = field(default_factory=ha.MeshHold)
    held: bool = False  # what hold last said
    link_since: ha.LinkSince = field(default_factory=ha.LinkSince)
    last_bridge: int = 0
    last_drops: int = 0
    published: bool = False
    last_publish: int = 0
    # Buttons and inputs heard this run, (unit id, kind, index): their event entities are announced.
    events: dict[tuple[int, str, int], bool] = field(default_factory=dict)


_s = _Session()


def _millis() -> int:
    return uptime_ms() & _U32


# ---------------------------------------------------------------- pure logic


def next_retry(retry_ms: int) -> int:
    """The wait after a failed attempt: doubled each time, up to RETRY_MAX_MS."""
    return min(retry_ms * 2, RETRY_MAX_MS)


def command_for(topic: str, payload: bytes, at_ms: int) -> Command | str | None:
    """The command a message on a set topic carries. None when the topic is no set topic; a str
    saying why when the payload is no command."""
    c = Command(at_ms=at_ms, source=Command.Source.Mqtt, channel=-1)
    light = topics.parse_light_set(topic)
    group = topics.parse_group_set(topic) if light is None else None
    scene = topics.parse_scene_set(topic) if light is None and group is None else None
    if light is not None:
        c.kind = Command.Kind.Light
        c.id, c.channel = light
    elif group is not None:
        c.kind = Command.Kind.All if group < 0 else Command.Kind.Group
        c.id = max(group, 0)
    elif scene is not None:
        c.kind = Command.Kind.Scene
        c.id = scene
    else:
        return None
    if c.kind != Command.Kind.Scene:
        parsed = ha.parse_light_command(payload)
        if parsed is None:
            return "unreadable command"
        c.light = parsed
    return c


def serving_unit(n: Network, unit: int) -> str:
    """The serving unit by its name in the network, or its id when the network has none for it."""
    i = n.unit_index(unit) if 0 <= unit <= 255 else -1
    if i >= 0 and n.units[i].name:
        return n.units[i].name
    return f"unit {unit}"


# ---------------------------------------------------------------- publishing, from loop()


def _connected() -> bool:
    return _s.client is not None and _s.client.is_connected()


def _publish(topic: str, payload: str, retained: bool) -> bool:
    if _s.client is None or not _s.client.is_connected():
        return False
    info = _s.client.publish(topic, payload, retain=retained)
    if info.rc != mqtt.MQTT_ERR_SUCCESS:
        size = len(payload.encode())
        logerror("mqtt", f"publish to {topic} failed ({size} bytes): {mqtt.error_string(info.rc)}")
        return False
    _s.published = True
    _s.last_publish = _millis()
    return True


def _publish_unit(index: int) -> None:
    """Its lights' states and its own readings."""
    n = _s.network
    out: list[tuple[str, str | None]] = []
    with mesh.model_lock:
        u = n.units[index]
        t = n.type_of(u)
        if t is None:
            return
        kind = light_kind(t)
        if kind != LightKind.None_ and u.reported:
            channels = count_controls(t, ControlType.Dimmer) if kind == LightKind.Channels else 0
            for ch in range(channels) if channels else (-1,):
                out.append((topics.light_topic(u.device_id, ch, "state"), ha.light_state(u, t, ch)))
        out.append((topics.unit_topic(u.device_id, "state"), ha.unit_state(u, t)))
    for topic, payload in out:
        if payload:
            _publish(topic, payload, True)


def _publish_group(group: int) -> None:
    """group: an index into the network's groups, or -1 for All lights."""
    n = _s.network
    with mesh.model_lock:
        payload = ha.group_state(n, group)
        group_id = n.groups[group].id if group >= 0 else -1
    if payload:
        _publish(topics.group_topic(group_id, "state"), payload, True)


def _publish_groups(changed: int) -> None:
    """The groups with a member among `changed` (bit i: units[i]), and All lights."""
    if not changed:
        return
    with mesh.model_lock:
        touched = [g for g, grp in enumerate(_s.network.groups) if grp.members & changed]
    for g in touched:
        if not _connected():
            return
        _publish_group(g)
    _publish_group(-1)


def _publish_bridge_state() -> None:
    s = mesh.stats()
    ready = mesh.ready()
    now = int(time.time())
    with mesh.model_lock:
        unit = serving_unit(_s.network, s.gateway_unit) if ready and s.gateway_unit >= 0 else None
        revision = _s.network.revision
    # The host keeps its clock with NTP, so it is trusted from the start.
    since = _s.link_since.update(ready, True, s.sessions, s.session_ms, now)
    b = ha.BridgeState(
        gateway_rssi=s.link_rssi,
        drops=s.drops,
        last_reconnect_ms=s.last_reconnect_ms,
        link_since=since,
        boot=_s.boot,
        revision=revision,
        gateway_unit=unit,
    )
    _publish(topics.BRIDGE_STATE, ha.bridge_state(b), True)
    _s.last_bridge = _millis()
    _s.last_drops = s.drops


def _publish_discovery() -> None:
    """The bridge's own entities first: they create the device every light names as its via_device."""
    b, n = _s.bridge, _s.network
    docs = [(topics.discovery_topic("binary_sensor", topics.bridge_uid("link")), ha.link_config(b))]
    for sensor in ha.BRIDGE_SENSORS:
        docs.append(
            (
                topics.discovery_topic("sensor", topics.bridge_uid(sensor.key)),
                ha.bridge_sensor_config(sensor, b),
            )
        )
    with mesh.model_lock:
        for sc in n.scenes:
            docs.append((topics.discovery_topic("scene", topics.scene_uid(sc.id)), ha.scene_config(sc, b)))
        for g in range(-1, n.ngroups):
            uid = topics.group_uid(n.groups[g].id if g >= 0 else -1)
            docs.append((topics.discovery_topic("light", uid), ha.group_config(n, g, b)))
        for i, ch in ha.each_light(n):
            u = n.units[i]
            t = n.type_of(u)
            assert t is not None  # each_light skips a unit without its fixture type
            docs.append(
                (topics.discovery_topic("light", topics.unit_uid(u.uuid, ch)), ha.light_config(u, t, ch, b))
            )
        for i, which in ha.each_reading(n):
            u = n.units[i]
            t = n.type_of(u)
            assert t is not None
            topic = topics.discovery_topic(ha.reading_component(which), ha.reading_uid(u.uuid, which))
            docs.append((topic, ha.reading_config(u, t, which, b)))
    docs += _event_docs(list(_s.events))
    for topic, payload in docs:
        if not _connected():
            return
        _publish(topic, payload, True)


def _event_docs(keys: list[tuple[int, str, int]]) -> list[tuple[str, str]]:
    """Discovery for the switches' buttons and the inputs heard so far: (unit id, kind, index)."""
    n, out = _s.network, []
    with mesh.model_lock:
        for unit, kind, index in keys:
            i = n.unit_index(unit)
            if i < 0:
                continue
            u = n.units[i]
            out.append(
                (
                    topics.discovery_topic("event", topics.unit_event_uid(u.uuid, kind, index)),
                    ha.event_config(u, n.type_of(u), kind, index, _s.bridge),
                )
            )
    return out


def _on_switch(ev: Any) -> None:
    """On the radio thread: a button or an input of a unit of this network. The first event of each
    announces its entity; Home Assistant subscribes to it then, so it sees the events after that."""
    if not _connected():
        return
    key = (ev.unit, ev.kind, ev.index)
    if key not in _s.events:
        docs = _event_docs([key])
        if not docs:
            return
        _s.events[key] = True
        for topic, payload in docs:
            _publish(topic, payload, True)
    _publish(topics.unit_event_topic(ev.unit, ev.kind, ev.index), ha.event_payload(ev), False)


def _publish_link() -> bool:
    """LINK is the session as it is, for the Mesh link sensor; MESH is what the lights' and scenes'
    availability follows (ha.MeshHold). True when the session went up or down."""
    link = 1 if mesh.ready() else 0
    held = 1 if _s.held else 0
    if held != _s.mesh:
        _s.mesh = held
        _publish(topics.MESH, "online" if held else "offline", True)
    if link == _s.link:
        return False
    _s.link = link
    _publish(topics.LINK, "online" if link else "offline", True)
    return True


def _announce() -> None:
    # Link and mesh before availability: both are retained without a will and may still say online
    # from before a restart.
    _s.link = _s.mesh = -1
    _publish_link()
    _publish(topics.AVAILABILITY, "online", True)
    _publish_discovery()
    for i in range(_s.network.nunits):
        if not _connected():
            break
        _publish_unit(i)
    with mesh.model_lock:
        everyone = _s.network.members(-1)
    _publish_groups(everyone)
    _publish_bridge_state()


# ---------------------------------------------------------------- the connection, on its own thread


def _on_connect(client: mqtt.Client, _userdata: Any, _flags: Any, reason: Any, _props: Any) -> None:
    if reason.is_failure:
        _s.refused = str(reason)
        return
    _s.connections += 1
    _s.up = True
    _s.state = "connected"
    _s.last_attempt = _millis()
    _s.retry_ms = _s.wait_ms = RETRY_MIN_MS
    logline("mqtt", f"connected to {_s.host}:{_s.port}{' (reconnect)' if _s.connections > 1 else ''}")
    for t in (*_SET_TOPICS, topics.HA_STATUS):
        client.subscribe(t)
    _s.fresh = True


def _on_disconnect(_client: mqtt.Client, _userdata: Any, _flags: Any, reason: Any, _props: Any) -> None:
    if not _s.up or _s.stop.is_set():
        return
    _s.up = False
    _s.state = f"lost ({reason})"
    logerror("mqtt", f"connection {_s.state}")


def _on_message(_client: mqtt.Client, _userdata: Any, msg: mqtt.MQTTMessage) -> None:
    if msg.topic == topics.HA_STATUS:
        if msg.payload == b"online":
            _s.announce = True
        return
    c = command_for(msg.topic, bytes(msg.payload), _millis())
    if c is None:
        return
    if isinstance(c, str):
        logerror("mqtt", f"{c} on {msg.topic}")
        return
    taken, _ticket = mesh.submit(c)
    if not taken:
        logerror("mqtt", f"command on {msg.topic} dropped")


def _failed(why: str) -> None:
    _s.state = why
    # Stamped after the attempt: one that burns its whole timeout must not find the window expired.
    _s.last_attempt = _millis()
    _s.wait_ms = _s.retry_ms
    _s.retry_ms = next_retry(_s.retry_ms)
    logerror("mqtt", f"{_s.host}:{_s.port} {why}, retry in {_s.wait_ms // 1000}s")


def _run(client: mqtt.Client) -> None:
    while not _s.stop.is_set():
        if _s.attempted:
            wait_ms = _s.wait_ms - ((_millis() - _s.last_attempt) & _U32)
            if wait_ms > 0 and _s.stop.wait(wait_ms / 1000):
                return
        _s.attempted = True
        _s.refused = ""
        before = _s.connections
        try:
            client.connect(_s.host, _s.port, KEEPALIVE_S)
        except Exception as e:  # OSError, and paho's ValueError for a bad port: the thread goes on
            _failed(f"connect failed ({type(e).__name__}: {e})")
            continue
        if _s.stop.is_set():
            client.disconnect()
            return
        try:
            client.loop_forever()  # until the connection ends
        except Exception as e:
            _failed(f"connection failed ({type(e).__name__}: {e})")
            continue
        if _s.connections == before and not _s.stop.is_set():
            _failed(f"connect refused ({_s.refused})" if _s.refused else "closed before the broker answered")


# ---------------------------------------------------------------- the API


def begin(cfg: Config, network: Network) -> None:
    """An empty MQTT_HOST leaves MQTT off: nothing connects, and every other function does nothing."""
    global _s
    _s = _Session(network=network)
    if not cfg.mqtt_host:
        logline("mqtt", "MQTT off: MQTT_HOST is empty")
        return
    # The page's address, for the Casambi Bridge device's link: the container shares the host's network.
    _s.bridge = ha.Bridge(cfg.build, socket.gethostname(), cfg.http_port)
    _s.boot = int(time.time() - uptime_ms() / 1000)
    _s.host, _s.port, _s.enabled, _s.state = cfg.mqtt_host, cfg.mqtt_port, True, "connecting"
    client = mqtt.Client(CallbackAPIVersion.VERSION2, client_id=CLIENT_ID, reconnect_on_failure=False)
    if cfg.mqtt_user:
        client.username_pw_set(cfg.mqtt_user, cfg.mqtt_password or None)
    client.will_set(topics.AVAILABILITY, "offline", retain=True)
    client.on_connect = _on_connect
    client.on_disconnect = _on_disconnect
    client.on_message = _on_message
    _s.client = client
    mesh.set_switch_listener(_on_switch)
    _s.thread = threading.Thread(target=_run, args=(client,), name="mqtt", daemon=True)
    _s.thread.start()


def loop() -> None:
    if _s.client is None:
        return
    # Every pass, MQTT up or not: a drop during an outage is held from when it happened, not from the
    # reconnect. Reading the state burst counts as up, or the wait for it would eat the hold.
    _s.held = _s.hold.online(mesh.ready() or mesh.settling(), _millis())
    if not _s.client.is_connected():
        return
    if _s.fresh or _s.announce:
        if _s.announce and not _s.fresh:
            logline("mqtt", "announcing the network again")
        _s.fresh = _s.announce = False
        _announce()
    if _publish_link():
        _publish_bridge_state()
    changed = left = mesh.take_changed()
    while left:
        _publish_unit((left & -left).bit_length() - 1)
        left &= left - 1
    _publish_groups(changed)
    if elapsed(_millis(), _s.last_bridge, BRIDGE_STATE_MS) or mesh.stats().drops != _s.last_drops:
        _publish_bridge_state()


def end() -> None:
    """Availability offline, then a clean disconnect: a DISCONNECT makes the broker drop the will."""
    client = _s.client
    if client is None:
        return
    _s.stop.set()
    if client.is_connected():
        try:
            client.publish(topics.AVAILABILITY, "offline", retain=True).wait_for_publish(END_WAIT_S)
        except (RuntimeError, ValueError) as e:
            logerror("mqtt", f"offline not sent: {e}")
    client.disconnect()
    if _s.thread is not None:
        _s.thread.join(END_WAIT_S)
    _s.client = None
    _s.up = False
    _s.state = "off"


def announce_again() -> None:
    """The network was (re)loaded: discovery and states go out again on the next loop."""
    if _s.client is not None:
        _s.announce = True


def retract(fresh: Network) -> None:
    """Removes from Home Assistant the entities that fresh, the revision about to load, lacks."""
    if _s.client is None:
        return
    with mesh.model_lock:
        gone = list(ha.each_gone(_s.network, fresh))
        kept = {u.uuid for u in fresh.units}
        for unit, kind, index in list(_s.events):
            i = _s.network.unit_index(unit)
            if i >= 0 and _s.network.units[i].uuid not in kept:
                gone.append(("event", topics.unit_event_uid(_s.network.units[i].uuid, kind, index), None))
    for component, uid, state in gone:
        _publish(topics.discovery_topic(component, uid), "", True)
        if state:
            _publish(state, "", True)
    if not gone:
        return
    if _connected():
        logline("mqtt", f"{len(gone)} entities left the network: removed from Home Assistant")
    else:
        logerror(
            "mqtt", f"{len(gone)} entities left the network; MQTT is down, so they stay in Home Assistant"
        )


def state() -> str:
    """ "connected", "off", or why the last attempt failed."""
    return _s.state


def connected() -> bool:
    return _connected()


def publish_age_s() -> int:
    """-1 before the first publish."""
    return ((_millis() - _s.last_publish) & _U32) // 1000 if _s.published else -1


def reconnects() -> int:
    """Connections after the first."""
    return max(_s.connections - 1, 0)


def status() -> dict[str, Any]:
    """For the API: null, not zero, where nothing is known."""
    age = publish_age_s()
    return {
        "enabled": _s.enabled,
        "connected": _connected() if _s.enabled else None,
        "state": _s.state,
        "publish_age_s": age if age >= 0 else None,
        "reconnects": reconnects(),
    }
