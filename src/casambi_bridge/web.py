"""The service's own web page and HTTP API: the link, every light with its controls, the scenes, what
the radio hears, the log. Opened from a phone standing under the lights, so the page is
self-contained and works with Home Assistant down. Every route is in api_routes.py and the OpenAPI
spec; tests/test_api.py holds this file to both."""

from __future__ import annotations

import contextlib
import dataclasses
import http.server
import json
import os
import platform
import re
import secrets
import socket
import socketserver
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from importlib import resources
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from . import fixture_health, health, mesh
from .api_routes import API_ROUTES
from .casambi_model import (
    MAX_STATE,
    Control,
    ControlType,
    FixtureType,
    LightCommand,
    LightKind,
    Network,
    battery_percent,
    battery_raw,
    count_controls,
    get_bits,
    group_light,
    is_light,
    light_kind,
    nth_control,
    overheat_raw,
    to_brightness,
    unit_is_on,
)
from .casambi_protocol import KexForm, access_name, condition_name, condition_problem, priority_name
from .command_journal import JOURNAL_ENTRIES, JournalEntry, Outcome, is_final, outcome_name
from .command_queue import PENDING_COMMANDS, PENDING_MAX_AGE_MS, Command
from .config import Config
from .confirm import CONFIRM_MS, ConfirmCounts
from .connect_policy import (
    COOL_MS,
    NETWORK_FAILURES_BEFORE_UNITS,
    NO_UNIT,
    SETTLE_MAX_MS,
    SETTLE_QUIET_MS,
    STABLE_MS,
)
from .http_origin import fib_trie_locals, host_is_ours, inet6_locals, origin_matches_host
from .log import (
    ERROR_LINES,
    LOG_LINE_LEN,
    LOG_LINES,
    errors_logged,
    log_after,
    log_evicted_seq,
    log_last_seq,
    log_render_all,
    logerror,
    logline,
    uptime_ms,
    uptime_s,
)
from .openapi import OPENAPI_JSON

Json = dict[str, Any]
_U32 = 0xFFFFFFFF
MAX_CLIENTS = 32  # connections served at once; one more is answered 503 and closed
REQUEST_DEADLINE_S = 30  # a whole request and its reply
_NO_NETWORK = "no network loaded yet: the radio has not started"


@dataclass
class BootFacts:
    p256_ok: bool  # the handshake's crypto passed its self-test
    network_loaded: bool
    address_ok: bool  # CASAMBI_ADDRESS parsed
    network_current: bool  # the stored network is in this build's format (network_doc.DOC_FORMAT)


@dataclass
class MqttState:
    connected: bool
    state: str  # "connected", or why not, in words
    publish_age_s: int  # -1: never published
    reconnects: int
    down_s: int = 0  # since the broker was last connected; 0 while it is


@dataclass
class Hooks:
    cloud_status: Callable[[], str]  # the last network fetch, in words
    cloud_age_s: Callable[[], int]  # since it, -1 for never
    refresh_network: Callable[[], None]  # ask for a fetch
    # Asks for a restart once the reply is out, the Bluetooth session ended first; says what comes back.
    restart: Callable[[], str]
    facts: Callable[[], BootFacts]
    restart_cause: Callable[[], str | None]  # what ended the previous run on purpose; None otherwise
    started_at: float  # time.time() when the service started
    mqtt: Callable[[], MqttState] | None = None  # None while MQTT is disabled
    # Seconds without a ready session, across restarts (health.py); 0 while ready.
    down_s: Callable[[], int] | None = None
    # Fixture faults within the window, in ms, for the kinds asked (fixture_health.py); None
    # before the units have been looked at once (no network loaded yet).
    faults: Callable[[int, tuple[str, ...]], list[fixture_health.Check] | None] | None = None


@dataclass
class _Request:
    method: str
    path: str
    args: dict[str, str]
    host: str | None
    origin: str | None


@dataclass
class _Reply:
    code: int
    type: str
    body: bytes
    headers: tuple[tuple[str, str], ...] = ()


_cfg = Config(casambi_address="", casambi_password="")
_network: Network | None = None
_hooks: Hooks | None = None
_hostname = ""
_port = 0
_page = b""
# The API reads it as a positive number; a caller following the log passes it back as boot=.
_boot_id = secrets.randbelow(0x7FFFFFFE) + 1
_server: _Server | None = None
_routes: dict[tuple[str, str], Callable[[_Request], _Reply]] = {}

_addresses: frozenset[str] = frozenset()
_addresses_at = -1e9
_addresses_lock = threading.Lock()
_refusal_lock = threading.Lock()
_refused_at: float | None = None

_KIND_NAMES = {LightKind.OnOff: "switch", LightKind.Dimmer: "dimmer", LightKind.Channels: "channels"}
_CONTROL_NAMES = {
    ControlType.Dimmer: "dimmer",
    ControlType.OnOff: "onoff",
    ControlType.Battery: "battery",
    ControlType.Overheat: "overheat",
}
_COMMAND_KINDS = {
    Command.Kind.Light: "light",
    Command.Kind.Scene: "scene",
    Command.Kind.Group: "group",
    Command.Kind.All: "all",
}
_SOURCES = {Command.Source.Web: "web", Command.Source.Mqtt: "mqtt", Command.Source.Fallback: "fallback"}
# strtol's grammar, which the firmware parsed with: no underscores, no trailing space, ASCII digits;
# and no more digits than any limit needs, so int() never meets its 4300-digit guard.
_INTEGER = re.compile(r"[ \t\n\v\f\r]{0,16}[+-]?[0-9]{1,18}")
_LENGTH = re.compile(r"[0-9]{1,5}")
_ADDRESS = re.compile(r"[0-9a-fA-F]{2}(:[0-9a-fA-F]{2}){5}")
_BAD_ADDRESS = (
    "address as six hex bytes with colons, most significant first, and type public or random, please"
)
_BAD_TIMING = (
    "interval_min <= interval_max, scan_window <= scan_interval, timeout x 4 > (1 + latency) x interval_max"
)
_PROBE_FIELDS = (
    ("interval_min", 6, 3200),
    ("interval_max", 6, 3200),
    ("latency", 0, 499),
    ("timeout", 10, 3200),
    ("scan_interval", 4, 16384),
    ("scan_window", 4, 16384),
    ("hold_ms", 0, 30000),
)


def _millis() -> int:
    return uptime_ms() & _U32


def _i32(v: int) -> int:
    v &= _U32
    return v - (1 << 32) if v & 0x80000000 else v


def _or_null(has: bool, value: Any) -> Any:
    """A number, or null when there is none yet: an agent reads a 0 as a measurement."""
    return value if has else None


def _net() -> Network:
    assert _network is not None, "web.begin() first"
    return _network


def _hook() -> Hooks:
    assert _hooks is not None, "web.begin() first"
    return _hooks


def _kind(t: FixtureType | None) -> LightKind:
    return light_kind(t) if t is not None else LightKind.None_


def _json(doc: Any, code: int = 200) -> _Reply:
    return _Reply(
        code, "application/json", json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode()
    )


def _text(code: int, text: str) -> _Reply:
    return _Reply(code, "text/plain; charset=utf-8", text.encode())


def reply_json(code: int, ok: bool, state: str | None, message: str, ticket: int = 0) -> _Reply:
    """Every reply to an action and every refusal: {ok, ticket, state, message} or {ok:false, error}."""
    doc: Json = {"ok": ok, "ticket": _or_null(ticket != 0, ticket)}
    if ok:
        doc["state"] = state
        doc["message"] = message
    else:
        doc["error"] = message
    return _json(doc, code)


def _arg_int(req: _Request, name: str, lo: int, hi: int) -> int | None:
    v = req.args.get(name)
    if v is None or not _INTEGER.fullmatch(v):
        return None
    try:
        n = int(v)
    except ValueError:
        return None
    return n if lo <= n <= hi else None


# --- status ----------------------------------------------------------------------------------


def _unit_names() -> dict[int, str]:
    return {u.device_id: u.name for u in _net().units}


def _probe(pr: mesh.ProbeResult) -> Json | None:
    if not pr.id:
        return None
    a = pr.asked
    return {
        "id": pr.id,
        "state": "done" if pr.done else "running" if pr.running else "waiting",
        "address": pr.address,
        "type": "random" if a.type else "public",
        "asked": {
            "interval_min": a.interval_min,
            "interval_max": a.interval_max,
            "latency": a.latency,
            "timeout": a.timeout,
            "scan_interval": a.scan_interval,
            "scan_window": a.scan_window,
            "hold_ms": a.hold_ms,
            "repeat": a.repeat,
        },
        "connected": pr.connected,
        "held": pr.held,
        "error": f"0x{pr.error & _U32:08x}" if pr.done and pr.error != 0 else None,
        "ms": _or_null(pr.done, pr.ms),
        "interval": _or_null(pr.connected, pr.interval),
        "latency": _or_null(pr.connected, pr.latency),
        "timeout": _or_null(pr.connected, pr.timeout),
        "tries": _or_null(pr.done, pr.tries),
        "links": _or_null(pr.done, pr.links),
        "outcomes": _or_null(pr.done, pr.outcomes),
    }


def _link(s: mesh.Stats, names: dict[int, str]) -> Json:
    no_via = s.via_unit == NO_UNIT
    auth: Json | None = None
    if s.auth_bytes >= 0:
        auth = {
            "code": _or_null(s.auth_code >= 0, s.auth_code),
            "bytes": s.auth_bytes,
            "role": _or_null(s.auth_role >= 0, s.auth_role),
            "access": access_name(s.auth_role),
            "gateway_proof": None if s.auth_proof < 0 else "matched" if s.auth_proof else "mismatched",
        }
    node = None
    if s.node_bytes:
        node = {"version": s.node_version, "mtu": s.node_mtu, "flags": s.node_flags, "bytes": s.node_bytes}
    burst = None
    if s.burst_units >= 0:
        burst = {
            "first_ms": _or_null(s.burst_first_ms >= 0, s.burst_first_ms),
            "units": s.burst_units,
            "online": s.burst_online,
            "ms": s.burst_ms,
        }
    config = None
    if s.config_bytes >= 0:
        config = {"bytes": s.config_bytes, "head": _or_null(s.config_bytes >= 2, s.config_head)}
    c = s.confirm if s.confirm is not None else ConfirmCounts()
    request = None
    if s.param_requests:
        r = s.last_request
        request = {
            "interval_min_ms": r.interval_min * 1.25,
            "interval_max_ms": r.interval_max * 1.25,
            "latency": r.latency,
            "timeout_ms": r.timeout * 10,
        }
    return {
        "phase": mesh.phase_name(s.phase),
        "ready": s.phase == mesh.Phase.Ready,
        "gateway_unit": s.gateway_unit,
        "gateway_name": names.get(s.gateway_unit),
        "via": None if no_via else s.via_address,
        "via_unit": s.via_unit,
        "via_name": names.get(s.via_unit),
        "via_reason": None if no_via else s.via_reason,
        "via_advert_rssi": _or_null(s.via_advert_rssi != 0, s.via_advert_rssi),
        "network_failures": s.network_failures,
        "auth": auth,
        "node": node,
        "kex_form": "app" if s.kex_form == KexForm.App else "casambi-bt",
        "kex_locked": s.kex_locked,
        "burst": burst,
        "gateway_rssi": _or_null(s.gateway_rssi != 0, s.gateway_rssi),
        "link_rssi": _or_null(s.link_rssi != 0, s.link_rssi),
        "settled_rssi": _or_null(s.settled_rssi != 0, s.settled_rssi),
        "session_s": s.session_ms // 1000,
        "valid_rx_age_s": s.valid_rx_age_ms // 1000,
        "longest_gap_ms": s.longest_gap_ms,
        "longest_s": s.longest_session_ms // 1000,
        "last_reconnect_ms": s.last_reconnect_ms,
        "attempts": s.attempts,
        "sessions": s.sessions,
        "drops": s.drops,
        "drops_timeout": s.drops_timeout,
        "drops_closed": s.drops_closed,
        "drops_desync": s.drops_desync,
        "drops_other": s.drops_other,
        "failures": s.failures,
        "last_failure": s.last_failure,
        "last_disconnect": s.last_disconnect,
        "interval_ms": s.interval_us / 1000,
        "supervision_ms": s.supervision_ms,
        "mtu": s.mtu,
        "packets_in": s.packets_in,
        "packets_out": s.packets_out,
        "bad_packets": s.bad_packets,
        "last_write_ms": s.last_write_ms,
        "max_write_ms": s.max_write_ms,
        "switch_packets": s.switch_packets,
        "switch_frames": s.switch_frames,
        "switch_copies": s.switch_copies,
        "client_frames": s.client_frames,
        "config": config,
        "confirm": {
            "confirmed": c.confirmed,
            "unconfirmed": c.unconfirmed,
            "noop_reported": c.noop_reported,
            "noop_silent": c.noop_silent,
            "confirm_dropped": c.dropped,
            "last_latency_ms": c.last_latency_ms,
            "max_latency_ms": c.max_latency_ms,
        },
        "param_requests": s.param_requests,
        "param_request": request,
        "surveying": s.surveying,
        "active_survey": s.active_survey,
        "radio": dataclasses.asdict(mesh.radio()),
        "standby": {
            "state": s.standby_state,
            "unit": _or_null(s.standby_unit >= 0, s.standby_unit),
            "unit_name": names.get(s.standby_unit) if s.standby_unit >= 0 else None,
            "rssi": _or_null(s.standby_rssi != 0, s.standby_rssi),
            "adapter": _or_null(s.standby_dev >= 0, s.standby_dev),
            "session_s": s.standby_session_ms // 1000 if s.standby_state == "up" else None,
            "dials": s.standby_dials,
            "failures": s.standby_failures,
            "drops": s.standby_drops,
            "last": s.standby_last or None,
        },
        "promotions": s.promotions,
        "probe": _probe(mesh.probe_result()),
        "scan_responses_units": _or_null(s.active_survey, s.scan_responses_units),
        "scan_responses_other": _or_null(s.active_survey, s.scan_responses_other),
        "pending": s.pending,
        "pending_dropped": s.pending_dropped,
    }


def _heard(s: mesh.Stats, names: dict[int, str]) -> list[Json]:
    return [
        {
            "address": a.address,
            "rssi": a.rssi,
            "network": a.network,
            "connectable": a.connectable,
            "unit": a.unit,
            "name": names.get(a.unit),
            "len": a.len,
            "protocol": a.protocol,
            "candidate": a.candidate,
            "cooling_s": _or_null(a.cooling_ms != 0, (a.cooling_ms + 999) // 1000),
            "distrusted": a.distrusted,
            "age_s": a.age_ms // 1000,
            "scan_responses": _or_null(s.active_survey, a.scan_responses),
        }
        for a in mesh.advertisers()
    ]


def _answerers() -> list[Json]:
    return [
        {
            "address": a.address,
            "type": "random" if a.type else "public",
            "rssi": a.rssi,
            "answers": a.answers,
            "company": _or_null(a.company >= 0, a.company),
            "name": a.name or None,
        }
        for a in mesh.answerers()
    ]


def _lights() -> list[Json]:
    net = _net()
    out: list[Json] = []
    for u in net.units:
        t = net.type_of(u)
        kind = _kind(t)
        channels = (
            count_controls(t, ControlType.Dimmer) if t is not None and kind == LightKind.Channels else 0
        )
        for ch in range(channels) if channels else (-1,):
            light: Json = {
                "id": u.device_id,
                "channel": ch,
                "name": u.name,
                "model": t.model if t is not None else "unknown type",
                "kind": _KIND_NAMES.get(kind, "none"),
                "reported": u.reported,
                "online": u.online,
                "unconfirmed": u.unconfirmed,
            }
            out.append(light)
            if t is None or kind == LightKind.None_:
                continue
            if not u.reported:
                # Never reported: no state to show, and a 0 would read as one (docs/api.md).
                light["on"] = None
                if ch >= 0 or kind == LightKind.Dimmer:
                    light["brightness"] = None
                continue
            if ch >= 0:
                c = nth_control(t, ControlType.Dimmer, ch)
                assert c is not None
                v = get_bits(u.raw, t.state_len, c.offset, c.length)
                light["on"] = v != 0
                light["brightness"] = to_brightness(v, c.length)
            else:
                light["on"] = unit_is_on(u, t)
                if kind == LightKind.Dimmer:
                    c = nth_control(t, ControlType.Dimmer, 0)
                    assert c is not None
                    light["brightness"] = to_brightness(
                        get_bits(u.raw, t.state_len, c.offset, c.length), c.length
                    )
    return out


def _groups() -> list[Json]:
    """All lights first, then each group, as Home Assistant reads them."""
    net = _net()
    out: list[Json] = []
    for g in range(-1, len(net.groups)):
        gl = group_light(net, net.members(g))
        o: Json = (
            {"id": "all", "name": "All lights"}
            if g < 0
            else {"id": net.groups[g].id, "name": net.groups[g].name}
        )
        o.update(
            lights=gl.lights,
            lights_on=_or_null(gl.reported > 0, gl.on),
            dims=gl.dims,
            reported=gl.reported,
            online=gl.online,
            on=_or_null(gl.reported > 0, gl.on > 0),
        )
        if gl.dims and gl.on:
            o["brightness"] = gl.brightness
        out.append(o)
    return out


def _scenes() -> list[Json]:
    return [{"id": sc.id, "name": sc.name} for sc in _net().scenes]


def _mqtt() -> Json:
    st = _hook().mqtt
    if not _cfg.mqtt_enabled or st is None:
        return {
            "enabled": _cfg.mqtt_enabled,
            "connected": None,
            "state": "off",
            "publish_age_s": None,
            "reconnects": 0,
            "down_s": None,
        }
    m = st()
    return {
        "enabled": True,
        "connected": m.connected,
        "state": m.state,
        "publish_age_s": _or_null(m.publish_age_s >= 0, m.publish_age_s),
        "reconnects": m.reconnects,
        "down_s": m.down_s,
    }


def _rss_kb() -> int | None:
    try:
        with open("/proc/self/status") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1])
    except (OSError, ValueError, IndexError):
        pass
    return None


def _adapter(a: mesh.Adapter) -> Json:
    opened = bool(a.address)
    return {
        "dev": a.dev,
        "address": _or_null(opened, a.address),
        "hci_version": _or_null(opened, a.hci_version),
        "manufacturer": _or_null(opened, a.manufacturer),
        "acl_mtu": _or_null(opened, a.acl_mtu),
        "acl_buffers": _or_null(opened, a.acl_buffers),
        "hci_errors": a.hci_errors,
    }


def _device() -> Json:
    facts = _hook().facts()
    second = mesh.second_adapter()
    return {
        "build": _cfg.build,
        "started": datetime.fromtimestamp(_hook().started_at, UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "uptime_s": uptime_s(),
        "pid": os.getpid(),
        "rss_kb": _rss_kb(),
        "python": platform.python_version(),
        "restart_cause": _hook().restart_cause() or None,
        "boot_id": _boot_id,
        "p256_self_test": facts.p256_ok,
        "address_ok": facts.address_ok,
        "network_loaded": facts.network_loaded,
        "network_current": facts.network_current,
        "mqtt": _mqtt(),
        "adapter": _adapter(mesh.adapter()),
        "second_adapter": _adapter(second) if second is not None else None,
        "errors_logged": errors_logged(),
    }


def _status() -> Json:
    s = mesh.stats()
    with mesh.model_lock:
        names = _unit_names()
    link = _link(s, names)
    heard = _heard(s, names)
    answerers = _answerers()
    hooks = _hook()
    age = hooks.cloud_age_s()
    with mesh.model_lock:
        net = _net()
        network = {
            "id_is_address": s.id_is_address,
            "name": net.name,
            "revision": net.revision,
            "protocol": net.protocol,
            "units": len(net.units),
            "groups": len(net.groups),
            "groups_skipped": net.groups_skipped,
            "cloud": hooks.cloud_status(),
            "cloud_age_s": _or_null(age >= 0, age),
        }
        lights, groups, scenes = _lights(), _groups(), _scenes()
    return {
        "link": link,
        "heard": heard,
        "answerers": answerers,
        "network": network,
        "lights": lights,
        "groups": groups,
        "scenes": scenes,
        # Within the last hour, as the host's monitor reads them; null before the units were read.
        "faults": (_faults(3600, fixture_health.KINDS) or {}).get("faults"),
        "switch_events": _switch_events(names),
        "device": _device(),
    }


# --- units, network, commands, log -----------------------------------------------------------


def _controls(t: FixtureType | None) -> list[Control]:
    return t.control if t is not None else []


def _units() -> list[Json]:
    """One entry per unit, lights or not, for the page's raw table while it is open: the live states,
    names and public fixture layouts, never the network document."""
    now = _millis()
    out: list[Json] = []
    with mesh.model_lock:
        net = _net()
        for u in net.units:
            t = net.type_of(u)
            condition = condition_name(u.con) if u.heard else None
            size = t.state_len if t is not None else MAX_STATE
            battery = battery_raw(u, t) if t is not None else -1
            percent = battery_percent(battery) if battery >= 0 else -1
            overheat = overheat_raw(u, t) if t is not None else -1
            out.append(
                {
                    "id": u.device_id,
                    "name": u.name,
                    "model": t.model if t is not None else None,
                    "controls": " ".join(
                        f"{_CONTROL_NAMES.get(c.type, 'other')}@{c.offset}/{c.length}" for c in _controls(t)
                    ),
                    "reported": u.heard,
                    "report_age_s": _or_null(u.heard, ((now - u.reported_at) & _U32) // 1000),
                    "online": u.online,
                    "flags": _or_null(u.heard, u.flags),
                    "priority": _or_null(u.heard, u.priority),
                    "priority_name": priority_name(u.priority) if u.heard else None,
                    "con": _or_null(u.heard and u.con >= 0, u.con),
                    "condition": condition,
                    "problem": condition_problem(u.con) if condition else None,
                    "sid": _or_null(u.heard and u.sid >= 0, u.sid),
                    "extra": _or_null(u.heard and bool(u.flags & 0x10), u.extra),
                    "state": bytes(u.raw[:size]).hex() if u.heard else None,
                    "battery_raw": _or_null(battery >= 0, battery),
                    "battery": _or_null(percent >= 0, percent),
                    "overheat": _or_null(overheat >= 0, overheat),
                    "unconfirmed": u.unconfirmed,
                }
            )
    return out


def _network_doc() -> Json:
    """The network's structure, as an agent needs it to address things: never its keys or its id."""
    with mesh.model_lock:
        net = _net()
        units = []
        for u in net.units:
            t = net.type_of(u)
            kind = _kind(t)
            units.append(
                {
                    "id": u.device_id,
                    "name": u.name,
                    "fixture": u.type_id,
                    "model": t.model if t is not None else None,
                    "kind": _KIND_NAMES.get(kind, "none"),
                    "channels": count_controls(t, ControlType.Dimmer)
                    if t is not None and kind == LightKind.Channels
                    else 0,
                    "state_bytes": t.state_len if t is not None else 0,
                    "controls": [
                        {
                            "type": _CONTROL_NAMES.get(c.type, "other"),
                            "offset": c.offset,
                            "bits": c.length,
                            "readonly": c.readonly,
                        }
                        for c in _controls(t)
                    ],
                }
            )
        groups = [
            {
                "id": g.id,
                "name": g.name,
                "members": [u.device_id for i, u in enumerate(net.units) if net.members(gi) >> i & 1],
            }
            for gi, g in enumerate(net.groups)
        ]
        return {
            "name": net.name,
            "revision": net.revision,
            "protocol": net.protocol,
            "units": units,
            "groups": groups,
            "groups_skipped": net.groups_skipped,
            "scenes": _scenes(),
        }


def _command_json(e: JournalEntry, now: int) -> Json:
    scene = e.kind == Command.Kind.Scene
    return {
        "ticket": e.ticket,
        "parent": _or_null(e.parent != 0, e.parent),
        "source": _SOURCES.get(e.source, "?"),
        "kind": _COMMAND_KINDS.get(e.kind, "?"),
        "id": e.id,
        "channel": e.channel,
        "state": None if scene else "on" if e.on else "off",
        "brightness": _or_null(not scene and e.brightness >= 0, e.brightness),
        "outcome": outcome_name(e.outcome),
        "final": is_final(e.outcome),
        "writes": e.writes,
        "failed_writes": e.failed_writes,
        "tracked": e.tracked,
        "reached": e.reached,
        "children": e.children,
        "age_ms": (now - e.at_ms) & _U32,
        "sent_after_ms": _or_null(e.sent_ms != 0, _i32(e.sent_ms - e.at_ms)),
        "done_after_ms": _or_null(e.done_ms != 0, _i32(e.done_ms - e.at_ms)),
        "latency_ms": _or_null(e.outcome == Outcome.Confirmed and e.latency_ms != 0, e.latency_ms),
    }


def _log_json(errors: bool, since: int, other_boot: bool) -> Json:
    """next is passed as since= on the following call, with boot=. restarted: the service has
    restarted since (boot= differs, or since= is past every line), and the lines start over from the
    oldest held. gap: lines after since= left the ring before they were read."""
    last = log_last_seq(errors)
    restarted = other_boot or since > last
    if restarted:
        since = 0
    lines = []
    seq = since
    while (line := log_after(errors, seq)) is not None:
        lines.append(
            {"seq": line.seq, "uptime_s": line.seconds, "repeats": line.repeats, "text": line.message}
        )
        seq = line.seq
    return {
        "boot": _boot_id,
        "restarted": restarted,
        "lines": lines,
        "gap": since < log_evicted_seq(errors),
        "next": max(seq, last),
    }


def _settings() -> Json:
    """What this build asks of the link and how long it holds things: the numbers the log lines and
    the counters are read against."""
    m = mesh.settings()
    return {
        "link": {
            "interval_min_ms": m.interval_min_ms,
            "interval_max_ms": m.interval_max_ms,
            "supervision_ms": m.supervision_ms,
            "mtu": m.mtu,
            "scan_ms": m.scan_ms,
            "survey_ms": m.survey_ms,
            "connect_timeout_ms": m.connect_timeout_ms,
            "step_timeout_ms": m.step_timeout_ms,
            "backoff_max_ms": m.backoff_max_ms,
        },
        "policy": {
            "settle_quiet_ms": SETTLE_QUIET_MS,
            "settle_max_ms": SETTLE_MAX_MS,
            "node_cool_ms": COOL_MS,
            "network_failures_before_units": NETWORK_FAILURES_BEFORE_UNITS,
            "stable_session_ms": STABLE_MS,
        },
        "commands": {
            "held_max": PENDING_COMMANDS,
            "held_max_age_ms": PENDING_MAX_AGE_MS,
            "confirm_ms": CONFIRM_MS,
            "journal": JOURNAL_ENTRIES,
        },
        "log": {"lines": LOG_LINES, "errors": ERROR_LINES, "line_len": LOG_LINE_LEN},
    }


# --- routes ----------------------------------------------------------------------------------


def send_page(req: _Request) -> _Reply:
    return _Reply(200, "text/html; charset=utf-8", _page, (("X-Frame-Options", "DENY"),))


def send_index(req: _Request) -> _Reply:
    return _json(
        {
            "name": "casambi-bridge",
            "build": _cfg.build,
            "openapi": "/openapi.json",
            "docs": "docs/api.md in the casambi-bridge repository",
            "note": "Actions reply with a ticket; read /api/commands?ticket=N until final is true.",
            "endpoints": [{"method": r.method, "path": r.path, "summary": r.summary} for r in API_ROUTES],
        }
    )


def send_openapi(req: _Request) -> _Reply:
    return _Reply(200, "application/json", OPENAPI_JSON)


def send_health(req: _Request) -> _Reply:
    max_down = _arg_int(req, "max_down_s", 0, 10**9) if "max_down_s" in req.args else None
    if "max_down_s" in req.args and max_down is None:
        return reply_json(400, False, None, "max_down_s must be a number of seconds")
    max_mqtt = _arg_int(req, "max_mqtt_down_s", 0, 10**9) if "max_mqtt_down_s" in req.args else None
    if "max_mqtt_down_s" in req.args and max_mqtt is None:
        return reply_json(400, False, None, "max_mqtt_down_s must be a number of seconds")
    phase: str | None = None
    ready = False
    try:
        s = mesh.stats()
        phase, ready = mesh.phase_name(s.phase), s.phase == mesh.Phase.Ready
    except Exception:
        pass  # liveness answers 200 whatever the radio thread is doing
    hook = _hook()
    down = hook.down_s() if hook.down_s is not None else None
    mqtt_down = hook.mqtt().down_s if _cfg.mqtt_enabled and hook.mqtt is not None else None
    # MQTT off fails a caller that asks for MQTT: Home Assistant has no lights then.
    mqtt_ok = max_mqtt is None or (mqtt_down is not None and health.healthy(mqtt_down, max_mqtt))
    ok = (down is None or health.healthy(down, max_down)) and mqtt_ok
    body = {
        "ok": ok,
        "phase": phase,
        "ready": ready,
        "down_s": down,
        "mqtt_down_s": mqtt_down,
        "uptime_s": uptime_s(),
        "network": hook.facts().network_loaded,
        "build": _cfg.build,
    }
    # 503 only when the caller set a threshold and the session, or MQTT, has been down longer.
    return _json(body) if ok else _json(body, 503)


def _switch_events(names: dict[int, str]) -> list[Json]:
    """The last presses of the network's switches and its units' inputs, newest first."""
    now = _millis()
    return [
        {
            "unit": e.unit,
            "name": names.get(e.unit),
            "kind": e.kind,
            "number": e.index + 1,
            "type": e.type,
            "held_ms": _or_null(e.held_ms >= 0, e.held_ms),
            "s_ago": ((now - e.at) & _U32) // 1000,
        }
        for e in reversed(mesh.switch_events())
    ]


def _fault_json(f: fixture_health.Fault, now_ms: int) -> Json:
    return {
        "kind": f.kind,
        "unit": f.unit,
        "name": f.name,
        "detail": f.detail,
        "active": f.active,
        "first_s_ago": (now_ms - f.first_ms) // 1000,
        "last_s_ago": (now_ms - f.last_ms) // 1000,
    }


def _faults(within_s: int, kinds: tuple[str, ...]) -> Json | None:
    hook = _hook().faults
    now = uptime_ms()
    checks = hook(within_s * 1000, kinds) if hook is not None else None
    if checks is None:
        return None
    return {
        "ok": all(c.ok for c in checks),
        "determined": all(c.determined for c in checks),
        "within_s": within_s,
        "checks": [
            {
                "kind": c.kind,
                "watched": c.watched,
                "reported": c.reported,
                "determined": c.determined,
                "faults": len(c.faults),
            }
            for c in checks
        ],
        "faults": [_fault_json(f, now) for c in checks for f in c.faults],
    }


def send_faults(req: _Request) -> _Reply:
    """200 when every check asked for read its units and found nothing; 503 for a fault (it is in
    the body) or when nothing could be read: a monitor sees both, as the health check's 503 does."""
    kinds: tuple[str, ...] = fixture_health.KINDS
    if "kind" in req.args:
        if req.args["kind"] not in fixture_health.KINDS:
            return reply_json(400, False, None, "kind must be one of " + ", ".join(fixture_health.KINDS))
        kinds = (req.args["kind"],)
    within = _arg_int(req, "within_s", 0, 86400) if "within_s" in req.args else 3600
    if within is None:
        return reply_json(400, False, None, "within_s must be 0-86400 seconds")
    body = _faults(within, kinds)
    if body is None:
        return _json({"ok": False, "determined": False, "error": "no network loaded yet"}, 503)
    return _json(body, 200 if body["ok"] else 503)


def send_status(req: _Request) -> _Reply:
    return _json(_status())


def send_units(req: _Request) -> _Reply:
    return _json({"units": _units()})


def send_network(req: _Request) -> _Reply:
    return _json(_network_doc())


def send_commands(req: _Request) -> _Reply:
    if "ticket" in req.args:
        ticket = _arg_int(req, "ticket", 1, 0x7FFFFFFF)
        if ticket is None:
            return reply_json(400, False, None, "ticket must be a positive number")
        e = mesh.command(ticket)
        if e is None:
            return reply_json(
                404,
                False,
                None,
                f"no such ticket: never issued, or one of the oldest past the last {JOURNAL_ENTRIES}",
            )
        return _json(_command_json(e, _millis()))
    now = _millis()
    return _json({"commands": [_command_json(e, now) for e in mesh.commands()]})


def send_log_json(req: _Request) -> _Reply:
    since = _arg_int(req, "since", 0, 0x7FFFFFFF) if "since" in req.args else 0
    if since is None:
        return reply_json(400, False, None, "since must be a number from a previous reply's next")
    boot = _arg_int(req, "boot", 0, 0x7FFFFFFF) if "boot" in req.args else None
    if "boot" in req.args and boot is None:
        return reply_json(400, False, None, "boot must be the number a previous reply carried")
    errors = req.args.get("errors") == "1"
    return _json(_log_json(errors, since, boot is not None and boot != _boot_id))


def send_debug(req: _Request) -> _Reply:
    now = _millis()
    return _json(
        {
            "device": _device(),
            "settings": _settings(),
            "status": _status(),
            "units": _units(),
            "network": _network_doc(),
            "commands": [_command_json(e, now) for e in mesh.commands()],
            "log": _log_json(False, 0, False),
            "errors": _log_json(True, 0, False),
        }
    )


def send_log(errors: bool) -> _Reply:
    return _text(200, "".join(line + "\n" for line in log_render_all(errors)))


def _note_refusal(what: str, host: str | None) -> None:
    """A scanner or a stale bookmark repeats itself every few seconds, and none of it is a fault of
    this service: a line a minute in the log, never the fault ring."""
    global _refused_at
    with _refusal_lock:
        now = time.monotonic()
        if _refused_at is not None and now - _refused_at < 60:
            return
        _refused_at = now
    logline("web", f"refused {what}, Host '{host or ''}'")


def _local_addresses() -> frozenset[str]:
    """This machine's own addresses as the kernel holds them now; with host networking, the host's."""
    found: set[str] = set()
    with contextlib.suppress(OSError):
        found |= fib_trie_locals(Path("/proc/net/fib_trie").read_text())
    with contextlib.suppress(OSError, ValueError):
        found |= inet6_locals(Path("/proc/net/if_inet6").read_text())
    if not found:
        with contextlib.suppress(OSError):
            found = {str(info[4][0]) for info in socket.getaddrinfo(socket.gethostname(), None)}
    return frozenset(found)


def _host_is_ours(host: str | None) -> bool:
    """Read the addresses again before refusing, at most every 10 s: DHCP may have given a new one."""
    global _addresses, _addresses_at
    if host_is_ours(host, _hostname, _addresses, _cfg.http_extra_hosts):
        return True
    with _addresses_lock:
        if time.monotonic() - _addresses_at < 10:
            return False
        _addresses, _addresses_at = _local_addresses(), time.monotonic()
    return host_is_ours(host, _hostname, _addresses, _cfg.http_extra_hosts)


def _same_origin(req: _Request) -> _Reply | None:
    """None when the request may act: a browser's Origin, when it sends one, must be the Host the
    first check has already accepted."""
    if req.origin is None or origin_matches_host(req.origin, req.host):
        return None
    _note_refusal("a cross-origin POST", req.host)
    return reply_json(403, False, None, "cross-origin request refused")


def _queued(taken: bool, ticket: int) -> _Reply:
    """200 only while the link is up: a held command expires if the link is not back in time."""
    if not taken:
        return reply_json(
            503, False, None, "not sent: the controller could not take it; the reason is under Errors", ticket
        )
    if mesh.ready():
        return reply_json(200, True, "sent", "sent", ticket)
    if mesh.settling():
        return reply_json(
            202,
            True,
            "settling",
            f"the link is back; held until the units have reported, {SETTLE_MAX_MS // 1000} s at most",
            ticket,
        )
    return reply_json(
        202,
        True,
        "held",
        f"the link is down; held for {PENDING_MAX_AGE_MS // 1000} s and sent if it is back by then",
        ticket,
    )


def _submit(c: Command) -> _Reply:
    taken, ticket = mesh.submit(c)
    return _queued(taken, ticket)


def light(req: _Request) -> _Reply:
    if refused := _same_origin(req):
        return refused
    uid = _arg_int(req, "id", 0, 255)
    ch = _arg_int(req, "ch", -1, 7) if "ch" in req.args else -1
    brightness = _arg_int(req, "brightness", 0, 255) if "brightness" in req.args else -1
    if uid is None or ch is None or brightness is None:
        return reply_json(400, False, None, "id 0-255, ch -1..7 and brightness 0-255, please")
    state = req.args.get("state", "")
    if state not in ("on", "off"):
        return reply_json(400, False, None, "state must be on or off")
    # Checked here so the reply can say so: the radio thread would discard it after the page had said
    # sent. With no network loaded there is nothing to check against: the command is refused (503).
    if mesh.started():
        with mesh.model_lock:
            takes = is_light(_net(), uid, ch)
        if not takes:
            return reply_json(404, False, None, "that unit is not a light")
    return _submit(
        Command(
            kind=Command.Kind.Light,
            source=Command.Source.Web,
            id=uid,
            channel=ch,
            light=LightCommand(on=state == "on", brightness=brightness),
            at_ms=_millis(),
        )
    )


def group(req: _Request) -> _Reply:
    """A Casambi group by its id, or "all": one operation on the mesh."""
    if refused := _same_origin(req):
        return refused
    every = req.args.get("id") == "all"
    gid = 0 if every else _arg_int(req, "id", 1, 255)
    brightness = _arg_int(req, "brightness", 0, 255) if "brightness" in req.args else -1
    if gid is None or brightness is None:
        return reply_json(400, False, None, "id 1-255 or all, and brightness 0-255, please")
    state = req.args.get("state", "")
    if state not in ("on", "off"):
        return reply_json(400, False, None, "state must be on or off")
    if not every and mesh.started():
        with mesh.model_lock:
            known = _net().group_index(gid) >= 0
        if not known:
            return reply_json(404, False, None, "no such group")
    return _submit(
        Command(
            kind=Command.Kind.All if every else Command.Kind.Group,
            source=Command.Source.Web,
            id=gid,
            channel=-1,
            light=LightCommand(on=state == "on", brightness=brightness),
            at_ms=_millis(),
        )
    )


def scene(req: _Request) -> _Reply:
    if refused := _same_origin(req):
        return refused
    sid = _arg_int(req, "id", 0, 255)
    if sid is None:
        return reply_json(400, False, None, "id 0-255, please")
    if mesh.started():
        with mesh.model_lock:
            known = _net().scene_index(sid) >= 0
        if not known:
            return reply_json(404, False, None, "no such scene")
    return _submit(
        Command(kind=Command.Kind.Scene, source=Command.Source.Web, id=sid, channel=-1, at_ms=_millis())
    )


def reconnect(req: _Request) -> _Reply:
    if refused := _same_origin(req):
        return refused
    if not mesh.reconnect():
        return reply_json(503, False, None, _NO_NETWORK)
    logline("web", "reconnect asked for")
    return reply_json(202, True, "reconnecting", "reconnecting")


def connect_through(req: _Request) -> _Reply:
    if refused := _same_origin(req):
        return refused
    unit = -1 if req.args.get("via") == "network" else _arg_int(req, "via", 0, 255)
    if unit is None:
        return reply_json(400, False, None, "via 0-255 or network, please")
    what = f"unit {unit}" if unit >= 0 else "the network address"
    if not mesh.started():
        return reply_json(503, False, None, _NO_NETWORK)
    if not mesh.connect_via(unit):
        why = "is not heard as a node of this network" if unit >= 0 else "has not been heard"
        return reply_json(404, False, None, f"{what} {why}")
    logline("web", f"connecting via {what} asked for")
    return reply_json(202, True, "connecting", f"connecting via {what}")


def survey(req: _Request) -> _Reply:
    if refused := _same_origin(req):
        return refused
    active = req.args.get("active", "")
    if active not in ("", "0", "1"):
        return reply_json(400, False, None, "active must be 0 or 1")
    if not mesh.survey(active == "1"):
        return reply_json(503, False, None, _NO_NETWORK)
    message = "listening beside the session" if mesh.ready() else "listening on the next attempt"
    return reply_json(202, True, "listening", message)


def probe_link(req: _Request) -> _Reply:
    if refused := _same_origin(req):
        return refused
    p = dataclasses.replace(mesh.probe_defaults())
    if "address" in req.args:
        kind = req.args.get("type", "")
        address = req.args["address"]
        if not _ADDRESS.fullmatch(address) or kind not in ("", "public", "random"):
            return reply_json(400, False, None, _BAD_ADDRESS)
        p.addr, p.type = address.lower(), 1 if kind == "random" else 0
    else:
        unit = -1 if req.args.get("via") == "network" else _arg_int(req, "via", 0, 255)
        if unit is None:
            return reply_json(400, False, None, "via=<unit id>|network or address=, please")
        heard = mesh.advert_address(unit)
        if heard is None:
            what = "that unit" if unit >= 0 else "the network address"
            return reply_json(404, False, None, f"{what} has not been heard")
        p.addr, p.type = heard
    for name, lo, hi in _PROBE_FIELDS:
        if name not in req.args:
            continue
        v = _arg_int(req, name, lo, hi)
        if v is None:
            return reply_json(400, False, None, f"{name} {lo}-{hi}, please")
        setattr(p, name, v)
    if "repeat" in req.args:
        v = _arg_int(req, "repeat", 1, 50)
        if v is None:
            return reply_json(400, False, None, "repeat 1-50, please")
        p.repeat = v
    # Bluetooth's own rules: the timeout must outlast two intervals stretched by the latency.
    if (
        p.interval_min > p.interval_max
        or p.scan_window > p.scan_interval
        or 4 * p.timeout <= (1 + p.latency) * p.interval_max
    ):
        return reply_json(400, False, None, _BAD_TIMING)
    pid, why = mesh.probe(p)
    if not pid:
        return reply_json(409 if mesh.started() else 503, False, None, why)
    logline("web", f"probe {pid} asked for")
    return reply_json(202, True, "probing", f"probe {pid}: read link.probe in /api/status")


def set_radio(req: _Request) -> _Reply:
    """Radio settings for testing what linking depends on; each 0 or 1."""
    if refused := _same_origin(req):
        return refused
    r = dataclasses.replace(mesh.radio())
    for name in ("sessions", "standby"):
        if name in req.args:
            v = _arg_int(req, name, 0, 1)
            if v is None:
                return reply_json(400, False, None, f"{name} 0 or 1, please")
            setattr(r, name, v == 1)
    why = mesh.set_radio(r)
    if why is not None:
        return reply_json(503, False, None, why)
    return reply_json(200, True, "set", "read link.radio in /api/status")


def failover(req: _Request) -> _Reply:
    """A test of the standby: the main link ends as a drop would, and the standby takes over."""
    if refused := _same_origin(req):
        return refused
    why = mesh.failover()
    if why is not None:
        return reply_json(503 if not mesh.started() else 409, False, None, why)
    logline("web", "failover asked for")
    return reply_json(202, True, "failing over", "read link.promotions and link.standby in /api/status")


def refresh(req: _Request) -> _Reply:
    if refused := _same_origin(req):
        return refused
    logline("web", "network refresh asked for")
    _hook().refresh_network()
    return reply_json(202, True, "fetching", "fetching the network from the cloud")


def restart(req: _Request) -> _Reply:
    if refused := _same_origin(req):
        return refused
    logline("web", "restart asked for")
    return reply_json(202, True, "restarting", _hook().restart())


def route(path: str, method: str, fn: Callable[[_Request], _Reply]) -> None:
    """Every route goes through here and is in api_routes.py, which GET /api serves and the OpenAPI
    spec is tested against."""
    if not any(r.path == path and r.method == method for r in API_ROUTES):
        logerror("web", f"{path} is missing from api_routes.py")
    _routes[(method, path)] = fn


def _register() -> None:
    _routes.clear()
    route("/", "GET", send_page)
    route("/api", "GET", send_index)
    route("/openapi.json", "GET", send_openapi)
    route("/api/health", "GET", send_health)
    route("/api/status", "GET", send_status)
    route("/api/units", "GET", send_units)
    route("/api/faults", "GET", send_faults)
    route("/api/network", "GET", send_network)
    route("/api/commands", "GET", send_commands)
    route("/api/log", "GET", send_log_json)
    route("/api/debug", "GET", send_debug)
    route("/log", "GET", lambda req: send_log(False))
    route("/errors", "GET", lambda req: send_log(True))
    route("/api/light", "POST", light)
    route("/api/group", "POST", group)
    route("/api/scene", "POST", scene)
    route("/api/reconnect", "POST", reconnect)
    route("/api/connect", "POST", connect_through)
    route("/api/survey", "POST", survey)
    route("/api/probe", "POST", probe_link)
    route("/api/radio", "POST", set_radio)
    route("/api/failover", "POST", failover)
    route("/api/refresh", "POST", refresh)
    route("/api/restart", "POST", restart)


def _respond(req: _Request) -> _Reply:
    # Every request: the Host must be a name this host answers to, or a DNS-rebinding page reads the
    # names, the addresses and the log as its own. See http_origin.py.
    if not _host_is_ours(req.host):
        _note_refusal("a request", req.host)
        return _text(403, f"open http://{_hostname}:{_port}/ or this host's IP address\n")
    # HEAD is GET without the body, which _Handler leaves out.
    fn = _routes.get(("GET" if req.method == "HEAD" else req.method, req.path))
    if fn is None:
        return reply_json(404, False, None, "not found; GET /api lists the endpoints")
    try:
        return fn(req)
    except Exception as e:  # one request's failure is reported, never the server's end
        logerror("web", f"{req.method} {req.path} failed: {type(e).__name__}: {e}")
        return reply_json(500, False, None, "failed inside the service; the reason is under Errors")


class _Handler(http.server.BaseHTTPRequestHandler):
    server_version = "casambi-bridge"
    sys_version = ""
    timeout = 30  # a client silent this long is dropped; _Server bounds the whole exchange as well

    def log_message(self, format: str, *args: Any) -> None:
        pass

    def _handle(self) -> None:
        try:
            url = urlsplit(self.path)
            args: dict[str, str] = {}
            for k, v in parse_qsl(url.query, keep_blank_values=True):
                args.setdefault(k, v)
        except ValueError:
            reply = reply_json(400, False, None, "malformed request target")
        else:
            # Parameters go in the query string; a body is read and dropped so the reply is not reset.
            length = self.headers.get("Content-Length", "")
            try:
                if _LENGTH.fullmatch(length) and int(length) <= 65536:
                    self.rfile.read(int(length))
            except OSError:
                return
            reply = _respond(
                _Request(self.command, url.path, args, self.headers.get("Host"), self.headers.get("Origin"))
            )
        try:
            self.send_response(reply.code)
            self.send_header("Content-Type", reply.type)
            self.send_header("Content-Length", str(len(reply.body)))
            self.send_header("Cache-Control", "no-store")
            for name, value in reply.headers:
                self.send_header(name, value)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(reply.body)
            self.wfile.flush()
        except OSError:
            return

    do_GET = do_POST = do_HEAD = do_PUT = do_DELETE = do_PATCH = do_OPTIONS = _handle


class _Server(http.server.ThreadingHTTPServer):
    """A thread per connection, at most MAX_CLIENTS at once, each with REQUEST_DEADLINE_S for the
    whole exchange: a client trickling bytes holds a thread no longer than a silent one, and enough
    of them cannot grow the process into the container's memory limit and take the radio with it."""

    daemon_threads = True

    def __init__(self, address: tuple[str, int]) -> None:
        if ":" in address[0]:
            self.address_family = socket.AF_INET6
        self._slots = threading.BoundedSemaphore(MAX_CLIENTS)
        self._deadlines: dict[Any, float] = {}
        self._deadlines_lock = threading.Lock()
        super().__init__(address, _Handler)
        threading.Thread(target=self._reap, name="web-deadlines", daemon=True).start()

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._slots.acquire(blocking=False):
            with contextlib.suppress(OSError):
                request.settimeout(1)
                request.sendall(b"HTTP/1.0 503 Service Unavailable\r\nContent-Length: 0\r\n\r\n")
            self.shutdown_request(request)
            return
        with self._deadlines_lock:
            self._deadlines[request] = time.monotonic() + REQUEST_DEADLINE_S
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._release(request)
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._release(request)

    def _release(self, request: Any) -> None:
        with self._deadlines_lock:
            if self._deadlines.pop(request, None) is not None:
                self._slots.release()

    def _reap(self) -> None:
        while True:
            time.sleep(1)
            now = time.monotonic()
            with self._deadlines_lock:
                late = [r for r, at in self._deadlines.items() if at < now]
            for r in late:
                with contextlib.suppress(OSError):
                    r.shutdown(socket.SHUT_RDWR)

    def server_bind(self) -> None:
        # HTTPServer's own looks the bound address up in DNS, which a host without one waits on.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = _hostname, self.server_address[1]


def begin(cfg: Config, network: Network, hooks: Hooks) -> http.server.ThreadingHTTPServer:
    """Serves on cfg.http_bind:cfg.http_port from its own thread, and returns at once. network is
    the model the radio thread updates; it is read under mesh.model_lock."""
    global _cfg, _network, _hooks, _hostname, _port, _page, _server, _addresses, _addresses_at
    _cfg, _network, _hooks = cfg, network, hooks
    _hostname = socket.gethostname()
    _page = resources.files("casambi_bridge").joinpath("page.html").read_bytes()
    _addresses, _addresses_at = _local_addresses(), time.monotonic()
    _register()
    _server = _Server((cfg.http_bind, cfg.http_port))
    _port = _server.server_address[1]
    threading.Thread(target=_server.serve_forever, name="web", daemon=True).start()
    logline("web", f"http://{_hostname}:{_port}/")
    return _server


def stop() -> None:
    global _server
    if _server is not None:
        _server.shutdown()
        _server.server_close()
        _server = None
