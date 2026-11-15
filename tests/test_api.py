"""The API's three descriptions of itself agree: the route table GET /api serves, the OpenAPI spec
GET /openapi.json serves, and the routes web.py registers. Then the server itself, on loopback,
against a stand-in radio."""

from __future__ import annotations

import http.client
import json
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from casambi_bridge.api_routes import API_ROUTES
from casambi_bridge.openapi import OPENAPI_JSON

DOWN_S = {0: 0}  # what the service reports as down_s; tests set it

WEB_PY = Path(__file__).resolve().parents[1] / "src" / "casambi_bridge" / "web.py"


def spec() -> dict[str, Any]:
    return json.loads(OPENAPI_JSON)


def in_table(method: str, path: str) -> bool:
    return any(r.method.lower() == method and r.path == path for r in API_ROUTES)


def test_the_spec_is_openapi_3() -> None:
    doc = spec()
    assert doc["openapi"] == "3.0.3"
    assert isinstance(doc["info"]["title"], str)


# The page is for people; every other route is in the spec, and the spec has nothing else.
def test_the_spec_and_the_table_name_the_same_routes() -> None:
    doc = spec()
    for r in API_ROUTES:
        if r.path == "/":
            continue
        assert isinstance(doc["paths"].get(r.path, {}).get(r.method.lower()), dict), r.path
    for path, methods in doc["paths"].items():
        for method in methods:
            assert in_table(method, path), path


def refs_resolve(v: Any, doc: dict[str, Any]) -> None:
    if isinstance(v, dict):
        for key, value in v.items():
            if key == "$ref":
                assert value.startswith("#/components/"), value
                kind, name = value[len("#/components/") :].split("/", 1)
                assert isinstance(doc["components"].get(kind, {}).get(name), dict), value
            else:
                refs_resolve(value, doc)
    elif isinstance(v, list):
        for e in v:
            refs_resolve(e, doc)


def test_every_reference_resolves() -> None:
    doc = spec()
    refs_resolve(doc, doc)


# Every endpoint has a response, and every action documents a reply body.
def test_every_operation_has_a_summary_and_responses() -> None:
    doc = spec()
    for path, methods in doc["paths"].items():
        for op in methods.values():
            assert isinstance(op.get("summary"), str), path
            assert len(op.get("responses", {})) > 0, path


# web.py registers each route with route("<path>", "<METHOD>", ...): each one is in the table, and the
# table has nothing web.py does not register.
def test_web_py_registers_exactly_the_table() -> None:
    found = re.findall(r'\broute\(\s*"([^"]*)",\s*"([A-Z]+)"', WEB_PY.read_text())
    for path, method in found:
        assert in_table(method.lower(), path), path
    assert len(found) == len(API_ROUTES)
    assert len(set(found)) == len(found)


# docs/api.md says what each route is for: it names every one, and none the service does not have.
def test_the_reference_names_exactly_the_table() -> None:
    text = (WEB_PY.parents[2] / "docs" / "api.md").read_text()
    named = set(re.findall(r"\b(GET|POST) (/[A-Za-z0-9_./-]*)", text))
    assert named == {(r.method, r.path) for r in API_ROUTES if r.path != "/"}


# --- the server ------------------------------------------------------------------------------


class Radio:
    """The radio thread's side, as the web layer sees it."""

    def __init__(self) -> None:
        from casambi_bridge import mesh

        self.mesh = mesh
        self.submitted: list[Any] = []
        self.is_ready = True

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        m = self.mesh

        def submit(c: Any) -> tuple[bool, int]:
            self.submitted.append(c)
            return True, 7

        stand_ins: dict[str, Any] = {
            "stats": lambda: m.Stats(),
            "radio": lambda: m.Radio(),
            "probe_result": lambda: m.ProbeResult(),
            "probe_defaults": lambda: m.Probe(),
            "probe": lambda p: (3, ""),
            "advert_address": lambda unit: ("00:00:5e:00:53:01", 0) if unit == -1 else None,
            "advertisers": lambda: [],
            "answerers": lambda: [],
            "adapter": lambda: m.Adapter(dev=0, address="00:00:5e:00:53:02", hci_version=9),
            "second_adapter": lambda: None,
            "settings": lambda: m.Settings(),
            "commands": lambda: [],
            "command": lambda ticket: None,
            "ready": lambda: self.is_ready,
            "settling": lambda: False,
            "submit": submit,
            "set_radio": lambda r: None,
            "connect_via": lambda unit: unit == -1,
            "reconnect": lambda: True,
            "survey": lambda active=False: True,
            "started": lambda: True,
        }
        for name, fn in stand_ins.items():
            monkeypatch.setattr(m, name, fn)


@pytest.fixture
def radio(monkeypatch: pytest.MonkeyPatch) -> Radio:
    r = Radio()
    r.install(monkeypatch)
    return r


RESTARTS: list[int] = []


@pytest.fixture(scope="module")
def server() -> Iterator[int]:
    from casambi_bridge import web
    from casambi_bridge.casambi_model import Control, ControlType, FixtureType, Group, Network, Scene, Unit
    from casambi_bridge.config import Config

    dimmer = FixtureType(
        id=1,
        model="Dim 1",
        state_len=2,
        control=[Control(type=ControlType.Dimmer, offset=0, length=8)],
    )
    lamp = Unit(device_id=5, name="Lamp", type=0, reported=True, heard=True, online=True, on=True)
    lamp.raw[0] = 128
    network = Network(
        id="0123456789abcdef",
        name="Test",
        revision=3,
        protocol=10,
        key=b"\x01" * 16,
        types=[dimmer],
        units=[lamp, Unit(device_id=9, name="Switch", type=-1)],
        scenes=[Scene(id=1, name="Evening")],
        groups=[Group(id=2, name="Room", members=0b01)],
    )

    def restart() -> str:
        RESTARTS.append(1)
        return "restarting; the service comes back by itself"

    hooks = web.Hooks(
        cloud_status=lambda: "up to date at revision 3",
        cloud_age_s=lambda: -1,
        refresh_network=lambda: None,
        restart=restart,
        facts=lambda: web.BootFacts(p256_ok=True, network_loaded=True, address_ok=True, network_current=True),
        restart_cause=lambda: None,
        started_at=0.0,
        down_s=lambda: DOWN_S[0],
    )
    cfg = Config(
        casambi_address="00:00:5e:00:53:01",
        casambi_password="x",
        http_bind="127.0.0.1",
        http_port=0,
        http_extra_hosts=("lights.example.net",),
        build="test",
    )
    yield web.begin(cfg, network, hooks).server_address[1]
    web.stop()


@pytest.fixture
def port(server: int, radio: Radio) -> int:
    RESTARTS.clear()
    return server


def call(
    port: int, method: str, path: str, host: str = "localhost", origin: str | None = None
) -> tuple[int, dict[str, str], bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    headers = {"Host": f"{host}:{port}" if ":" not in host else host}
    if origin is not None:
        headers["Origin"] = origin
    conn.request(method, path, headers=headers)
    r = conn.getresponse()
    body = r.read()
    conn.close()
    return r.status, {k.lower(): v for k, v in r.getheaders()}, body


def get(port: int, path: str) -> tuple[int, Any]:
    status, headers, body = call(port, "GET", path)
    assert headers["content-type"] == "application/json"
    return status, json.loads(body)


def test_the_server_registers_exactly_the_table(port: int) -> None:
    from casambi_bridge import web

    assert set(web._routes) == {(r.method, r.path) for r in API_ROUTES}
    status, index = get(port, "/api")
    assert status == 200
    assert [(e["method"], e["path"]) for e in index["endpoints"]] == [(r.method, r.path) for r in API_ROUTES]
    status, served = get(port, "/openapi.json")
    assert served == spec()


def test_the_page_is_whole_unframed_and_self_contained(port: int) -> None:
    status, headers, body = call(port, "GET", "/")
    assert status == 200
    assert headers["content-type"] == "text/html; charset=utf-8"
    assert headers["x-frame-options"] == "DENY"
    assert headers["cache-control"] == "no-store"
    page = body.decode()
    assert "<title>casambi-bridge</title>" in page and page.rstrip().endswith("</html>")
    assert not re.search(r"""(src|href)=["']?(https?:)?//""", page)
    assert ".innerHTML" not in page


def test_health_is_cheap_and_always_200(port: int, radio: Radio, monkeypatch: pytest.MonkeyPatch) -> None:
    status, health = get(port, "/api/health")
    assert status == 200
    assert health == {
        "ok": True,
        "phase": "idle",
        "ready": False,
        "down_s": 0,
        "mqtt_down_s": None,
        "uptime_s": health["uptime_s"],
        "network": True,
        "build": "test",
    }

    def broken() -> Any:
        raise RuntimeError("the radio thread is gone")

    monkeypatch.setattr(radio.mesh, "stats", broken)
    status, health = get(port, "/api/health")
    assert status == 200 and health["phase"] is None


def test_health_answers_503_past_the_callers_threshold(port: int, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(DOWN_S, 0, 900)
    status, health = get(port, "/api/health")
    assert status == 200 and health["ok"] and health["down_s"] == 900
    assert get(port, "/api/health?max_down_s=900")[0] == 200
    status, health = get(port, "/api/health?max_down_s=899")
    assert status == 503 and health["ok"] is False and health["down_s"] == 900
    assert get(port, "/api/health?max_down_s=soon")[0] == 400


def test_health_answers_503_when_the_broker_is_gone_past_the_callers_threshold(
    port: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    import dataclasses

    from casambi_bridge import web

    # MQTT off: a caller asking about the broker gets 503, since Home Assistant has no lights then.
    status, health = get(port, "/api/health?max_mqtt_down_s=300")
    assert status == 503 and health["mqtt_down_s"] is None
    assert get(port, "/api/health")[0] == 200
    assert get(port, "/api/health?max_mqtt_down_s=later")[0] == 400

    down = {"s": 301}
    monkeypatch.setattr(web, "_cfg", dataclasses.replace(web._cfg, mqtt_host="broker.example"))
    monkeypatch.setattr(web._hook(), "mqtt", lambda: web.MqttState(False, "lost", 5, 1, down_s=down["s"]))
    status, health = get(port, "/api/health?max_mqtt_down_s=300")
    assert status == 503 and health["ok"] is False and health["mqtt_down_s"] == 301
    down["s"] = 0
    status, health = get(port, "/api/health?max_mqtt_down_s=300")
    assert status == 200 and health["ok"] and health["mqtt_down_s"] == 0
    _, s = get(port, "/api/status")
    assert s["device"]["mqtt"]["down_s"] == 0


def test_status_has_every_part_and_the_service_as_device(port: int) -> None:
    status, s = get(port, "/api/status")
    assert status == 200
    assert list(s) == [
        "link",
        "heard",
        "answerers",
        "network",
        "lights",
        "groups",
        "scenes",
        "faults",
        "switch_events",
        "device",
    ]
    assert s["faults"] is None  # the service has not looked at the units
    assert s["link"]["phase"] == "idle" and s["link"]["via"] is None and s["link"]["probe"] is None
    assert s["link"]["radio"] == {"sessions": True, "standby": True}
    assert s["link"]["standby"]["state"] == "off" and s["link"]["promotions"] == 0
    assert s["link"]["standby"]["adapter"] is None and s["device"]["second_adapter"] is None
    assert s["network"]["units"] == 2 and s["network"]["cloud_age_s"] is None
    lamp, switch = s["lights"]
    assert lamp["name"] == "Lamp" and lamp["kind"] == "dimmer" and lamp["on"] and lamp["brightness"] == 128
    assert switch["kind"] == "none" and "on" not in switch
    assert [g["id"] for g in s["groups"]] == ["all", 2]
    assert s["scenes"] == [{"id": 1, "name": "Evening"}]
    d = s["device"]
    for gone in ("heap", "wifi", "reset", "ota", "chip", "boots"):
        assert gone not in d
    assert d["build"] == "test" and d["started"] == "1970-01-01T00:00:00Z" and d["pid"] > 0
    assert d["mqtt"] == {
        "enabled": False,
        "connected": None,
        "state": "off",
        "publish_age_s": None,
        "reconnects": 0,
        "down_s": None,
    }
    assert d["adapter"]["address"] == "00:00:5e:00:53:02" and d["network_current"] is True


def test_the_network_never_carries_its_keys_or_its_id(port: int) -> None:
    for path in ("/api/network", "/api/debug", "/api/units", "/api/status"):
        status, headers, body = call(port, "GET", path)
        assert status == 200
        assert b"0123456789abcdef" not in body and b'"key' not in body, path
    status, n = get(port, "/api/network")
    assert n["units"][0]["controls"] == [{"type": "dimmer", "offset": 0, "bits": 8, "readonly": False}]
    assert n["groups"] == [{"id": 2, "name": "Room", "members": [5]}]


def test_debug_has_every_section(port: int) -> None:
    status, d = get(port, "/api/debug")
    assert status == 200
    assert list(d) == ["device", "settings", "status", "units", "network", "commands", "log", "errors"]
    assert "truncated" not in d and d["settings"]["log"]["lines"] > 0


def test_a_name_this_host_does_not_answer_to_is_refused_in_plain_text(port: int) -> None:
    status, headers, body = call(port, "GET", "/api/status", host="attacker.example")
    assert status == 403 and headers["content-type"].startswith("text/plain")
    assert call(port, "GET", "/api/health", host="lights.example.net")[0] == 200
    assert call(port, "GET", "/api/health", host="127.0.0.1")[0] == 200


def test_a_cross_origin_post_is_refused(port: int, radio: Radio) -> None:
    status, headers, body = call(port, "POST", "/api/light?id=5&state=on", origin="http://attacker.example")
    assert status == 403 and json.loads(body) == {
        "ok": False,
        "ticket": None,
        "error": "cross-origin request refused",
    }
    assert radio.submitted == []
    status, headers, body = call(port, "POST", "/api/light?id=5&state=on", origin=f"http://localhost:{port}")
    assert status == 200


def test_a_light_command_replies_with_its_ticket(port: int, radio: Radio) -> None:
    from casambi_bridge.command_queue import Command

    status, headers, body = call(port, "POST", "/api/light?id=5&state=on&brightness=128")
    assert status == 200
    assert json.loads(body) == {"ok": True, "ticket": 7, "state": "sent", "message": "sent"}
    (c,) = radio.submitted
    assert c.kind == Command.Kind.Light and c.source == Command.Source.Web
    assert (c.id, c.channel, c.light.on, c.light.brightness) == (5, -1, True, 128)


def test_a_command_while_the_link_is_down_is_held(port: int, radio: Radio) -> None:
    radio.is_ready = False
    status, headers, body = call(port, "POST", "/api/group?id=all&state=off")
    reply = json.loads(body)
    assert status == 202 and reply["state"] == "held" and "15 s" in reply["message"]
    assert radio.submitted[0].kind.name == "All"


@pytest.mark.parametrize(
    "path, status",
    [
        ("/api/light?id=256&state=on", 400),
        ("/api/light?id=5&state=dim", 400),
        ("/api/light?id=5&state=on&ch=8", 400),
        ("/api/light?id=5_0&state=on", 400),
        ("/api/light?id=5%20&state=on", 400),
        ("/api/light?id=9&state=on", 404),
        ("/api/group?id=3&state=on", 404),
        ("/api/group?id=0&state=on", 400),
        ("/api/scene?id=2", 404),
        ("/api/survey?active=2", 400),
        ("/api/radio?sessions=2", 400),
        ("/api/connect?via=12", 404),
        ("/api/probe?via=12", 404),
        ("/api/probe?address=00:00:5e:00:53:0g", 400),
        ("/api/probe?via=network&interval_min=40&interval_max=24", 400),
        ("/api/probe?via=network&repeat=51", 400),
    ],
)
def test_a_bad_or_unknown_target_is_refused(port: int, radio: Radio, path: str, status: int) -> None:
    got, headers, body = call(port, "POST", path)
    assert got == status, body
    assert json.loads(body)["ok"] is False
    assert radio.submitted == []


def test_the_other_actions_reply_202_without_a_ticket(port: int, radio: Radio) -> None:
    for path, state in [
        ("/api/scene?id=1", "sent"),
        ("/api/reconnect", "reconnecting"),
        ("/api/connect?via=network", "connecting"),
        ("/api/survey?active=1", "listening"),
        ("/api/probe?address=00:00:5E:00:53:01&type=random&repeat=5", "probing"),
        ("/api/refresh", "fetching"),
    ]:
        status, headers, body = call(port, "POST", path)
        reply = json.loads(body)
        assert reply["state"] == state, path
        assert status == (200 if state == "sent" else 202)
    status, headers, body = call(port, "POST", "/api/radio?sessions=0")
    assert status == 200 and json.loads(body)["state"] == "set"


def test_restart_asks_main_and_says_what_comes_back(port: int, radio: Radio) -> None:
    status, headers, body = call(port, "POST", "/api/restart")
    assert status == 202
    assert json.loads(body) == {
        "ok": True,
        "ticket": None,
        "state": "restarting",
        "message": "restarting; the service comes back by itself",
    }
    assert RESTARTS == [1]


def test_an_unknown_route_or_method_is_a_json_404(port: int) -> None:
    for method, path in [
        ("GET", "/api/clock"),
        ("POST", "/api/reboot"),
        ("GET", "/api/light"),
        ("POST", "/api/status"),
    ]:
        status, headers, body = call(port, method, path)
        assert status == 404 and json.loads(body)["error"].startswith("not found"), path


def test_the_log_is_followed_with_since_and_boot(port: int) -> None:
    from casambi_bridge.log import logline

    logline("test", "a line to follow")
    status, first = get(port, "/api/log")
    assert status == 200 and first["restarted"] is False
    assert any(line["text"].endswith("a line to follow") for line in first["lines"])
    status, again = get(port, f"/api/log?since={first['next']}&boot={first['boot']}")
    assert again["lines"] == [] and again["next"] == first["next"]
    status, other = get(port, f"/api/log?since={first['next']}&boot={first['boot'] + 1}")
    assert other["restarted"] is True and other["lines"]
    assert get(port, "/api/log?since=x")[0] == 400
    status, headers, body = call(port, "GET", "/log")
    assert headers["content-type"] == "text/plain; charset=utf-8" and b"a line to follow\n" in body


def test_a_handler_that_fails_answers_500_and_logs_it(
    port: int, radio: Radio, monkeypatch: pytest.MonkeyPatch
) -> None:
    from casambi_bridge.log import log_render_all

    def broken() -> Any:
        raise RuntimeError("stand-in failure")

    monkeypatch.setattr(radio.mesh, "commands", broken)
    status, reply = get(port, "/api/commands")
    assert status == 500 and reply["ok"] is False
    assert any("stand-in failure" in line for line in log_render_all(True))
    assert get(port, "/api/health")[0] == 200


def test_an_overlong_number_is_a_400_not_a_fault(port: int) -> None:
    from casambi_bridge import log

    before = log.errors_logged()
    status, reply = get(port, "/api/commands?ticket=" + "1" * 5000)
    assert status == 400 and reply["ok"] is False
    assert log.errors_logged() == before


def test_head_answers_as_get_without_a_body(port: int) -> None:
    status, headers, body = call(port, "HEAD", "/api/health")
    assert status == 200 and body == b""
    assert int(headers["content-length"]) > 0


def test_an_unknown_ticket_s_404_carries_no_ticket(port: int) -> None:
    status, reply = get(port, "/api/commands?ticket=99")
    assert status == 404 and reply["ticket"] is None


def test_a_malformed_body_length_still_gets_an_answer(port: int) -> None:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    conn.putrequest("GET", "/api/health", skip_host=True)
    conn.putheader("Host", f"localhost:{port}")
    conn.putheader("Content-Length", "²")
    conn.endheaders()
    r = conn.getresponse()
    assert r.status == 200
    conn.close()


def test_a_light_that_never_reported_has_no_state(port: int) -> None:
    from casambi_bridge import web

    assert web._network is not None
    lamp = web._network.units[0]
    lamp.reported = False
    try:
        status, s = get(port, "/api/status")
        light = next(x for x in s["lights"] if x["id"] == lamp.device_id)
        assert light["on"] is None and light["brightness"] is None
        room = next(g for g in s["groups"] if g["id"] == 2)
        assert room["on"] is None and room["lights_on"] is None
    finally:
        lamp.reported = True


def test_actions_with_no_network_loaded_answer_503(port: int, monkeypatch: pytest.MonkeyPatch) -> None:
    from casambi_bridge import mesh

    monkeypatch.setattr(mesh, "reconnect", lambda: False)
    monkeypatch.setattr(mesh, "survey", lambda active=False: False)
    monkeypatch.setattr(mesh, "started", lambda: False)
    monkeypatch.setattr(mesh, "probe", lambda p: (0, "no network loaded yet"))
    for path in (
        "/api/reconnect",
        "/api/survey",
        "/api/connect?via=network",
        "/api/probe?address=00:00:5E:00:53:01",
    ):
        status, _headers, body = call(port, "POST", path)
        assert status == 503, path
        assert json.loads(body)["ok"] is False


def test_a_second_probe_while_one_waits_is_409(port: int, monkeypatch: pytest.MonkeyPatch) -> None:
    from casambi_bridge import mesh

    monkeypatch.setattr(mesh, "probe", lambda p: (0, "a probe is already waiting"))
    status, _headers, body = call(port, "POST", "/api/probe?address=00:00:5E:00:53:01")
    assert status == 409


def test_a_command_with_no_network_is_a_503_with_its_ticket(
    port: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    from casambi_bridge import mesh

    monkeypatch.setattr(mesh, "started", lambda: False)
    monkeypatch.setattr(mesh, "submit", lambda c: (False, 8))
    for path in ("/api/light?id=200&state=on", "/api/group?id=99&state=off", "/api/scene?id=77"):
        status, _headers, body = call(port, "POST", path)
        reply = json.loads(body)
        assert status == 503 and reply["ticket"] == 8, path


def test_faults_answer_503_with_the_fault_and_200_without(port: int) -> None:
    from casambi_bridge import fixture_health as fh
    from casambi_bridge import web
    from casambi_bridge.log import uptime_ms

    hooks = web._hook()
    watch = fh.Watch()
    old = hooks.faults
    # The service's clock, as the web layer reads it for the ages.
    hooks.faults = lambda within_ms, kinds: watch.report(uptime_ms(), within_ms, kinds)
    try:
        status, body = get(port, "/api/faults")
        assert status == 503 and body["determined"] is False  # nothing observed yet
        watch.observe(
            [fh.Reading(fh.OVERHEAT, 5, "Lamp", True, True, "overheat flag set")], uptime_ms() - 4000
        )
        status, body = get(port, "/api/faults?kind=overheat")
        assert status == 503 and [f["unit"] for f in body["faults"]] == [5]
        assert body["faults"][0]["first_s_ago"] in (4, 5)
        status, body = get(port, "/api/faults?kind=battery_low")
        assert status == 200 and body["ok"] and body["faults"] == []
        status, s = get(port, "/api/status")
        assert [f["kind"] for f in s["faults"]] == ["overheat"]
        assert get(port, "/api/faults?kind=heat")[0] == 400
        assert get(port, "/api/faults?within_s=x")[0] == 400
    finally:
        hooks.faults = old


def test_failover_and_the_standby_setting(port: int, monkeypatch: pytest.MonkeyPatch) -> None:
    from casambi_bridge import mesh

    asked: list[Any] = []
    monkeypatch.setattr(mesh, "set_radio", lambda r: asked.append(r))
    status, _headers, body = call(port, "POST", "/api/radio?standby=0")
    assert status == 200 and asked[-1].standby is False and asked[-1].sessions is True
    assert call(port, "POST", "/api/radio?standby=2")[0] == 400
    monkeypatch.setattr(mesh, "failover", lambda: None)
    assert call(port, "POST", "/api/failover")[0] == 202
    monkeypatch.setattr(mesh, "failover", lambda: "no standby session is up")
    assert call(port, "POST", "/api/failover")[0] == 409
    monkeypatch.setattr(mesh, "started", lambda: False)
    monkeypatch.setattr(mesh, "failover", lambda: "no network loaded yet")
    assert call(port, "POST", "/api/failover")[0] == 503
