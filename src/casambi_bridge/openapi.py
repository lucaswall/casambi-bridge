"""GET /openapi.json: the API described for agents and tools. Kept beside api_routes.py; the test
test_api holds both and web.py to the same routes. docs/api.md explains it."""

from __future__ import annotations

import json
from typing import Any

from .log import ERROR_LINES, LOG_LINES

Schema = dict[str, Any]


def _ref(kind: str, name: str) -> Schema:
    return {"$ref": f"#/components/{kind}/{name}"}


def _json(description: str, schema: Schema) -> Schema:
    return {"description": description, "content": {"application/json": {"schema": schema}}}


def _text(description: str) -> Schema:
    return {"description": description, "content": {"text/plain": {"schema": {"type": "string"}}}}


def _query(name: str, schema: Schema, description: str = "", required: bool = False) -> Schema:
    p: Schema = {"name": name, "in": "query", "required": required, "schema": schema}
    if description:
        p["description"] = description
    return p


def _int(lo: int, hi: int | None = None) -> Schema:
    s: Schema = {"type": "integer", "minimum": lo}
    if hi is not None:
        s["maximum"] = hi
    return s


_FLAG: Schema = {"type": "integer", "enum": [0, 1]}
_OBJECT: Schema = {"type": "object"}
_OBJECTS: Schema = {"type": "array", "items": {"type": "object"}}
_REPLY = _ref("schemas", "Reply")
_ERROR = _ref("schemas", "Error")
_BAD = _ref("responses", "Bad")
_CROSS = _ref("responses", "CrossOrigin")
_STATE = _query("state", {"type": "string", "enum": ["on", "off"]}, required=True)
_BRIGHTNESS = _query("brightness", _int(0, 255))


def _command(summary: str, parameters: list[Schema]) -> Schema:
    return {
        "post": {
            "summary": summary,
            "parameters": parameters,
            "responses": {
                "200": _ref("responses", "Taken"),
                "202": _ref("responses", "Held"),
                "400": _BAD,
                "404": _ref("responses", "Unknown"),
                "503": _ref("responses", "Refused"),
                "403": _CROSS,
            },
        }
    }


_NO_RADIO = _json("No network is loaded yet, so the radio has not started", _ERROR)


def _action(
    summary: str, description: str, extra: Schema | None = None, parameters: list[Schema] | None = None
) -> Schema:
    op: Schema = {"summary": summary}
    if parameters:
        op["parameters"] = parameters
    op["responses"] = {"202": _json(description, _REPLY), "403": _CROSS, **(extra or {})}
    return {"post": op}


_PROBE_PARAMETERS = [
    _query(
        "via",
        {"type": "string"},
        "A unit id heard advertising (heard[].unit), or network: dial the address it was last heard from. "
        "Or give address=",
    ),
    _query(
        "address",
        {"type": "string", "pattern": "^[0-9a-fA-F]{2}(:[0-9a-fA-F]{2}){5}$"},
        "Any Bluetooth address, most significant byte first",
    ),
    _query(
        "type",
        {"type": "string", "enum": ["public", "random"]},
        "The address type, with address=; public when left out",
    ),
    _query(
        "interval_min", _int(6, 3200), "Connection interval, 1.25 ms units; the service's own when left out"
    ),
    _query(
        "interval_max", _int(6, 3200), "Connection interval, 1.25 ms units; the service's own when left out"
    ),
    _query(
        "latency", _int(0, 499), "Peripheral latency, in connection events; the service's own when left out"
    ),
    _query(
        "timeout",
        _int(10, 3200),
        "Supervision timeout, 10 ms units; the service's own when left out. "
        "Must exceed (1 + latency) x interval_max / 4",
    ),
    _query("scan_interval", _int(4, 16384), "Initiator scan interval, 0.625 ms units"),
    _query("scan_window", _int(4, 16384), "Initiator scan window, 0.625 ms units, at most scan_interval"),
    _query("hold_ms", _int(0, 30000), "How long to keep the link before hanging up; 3000 by default"),
    _query(
        "repeat",
        _int(1, 50),
        "Dials in a row, each a connect, the hold and a hang-up: link.probe.tries, links and outcomes "
        "(one letter a dial: L linked and held, d linked then dropped during the hold, x never "
        "established 0x3e, t timed out, ? other)",
    ),
]

OPENAPI: Schema = {
    "openapi": "3.0.3",
    "info": {
        "title": "casambi-bridge",
        "version": "1",
        "description": (
            "A service on a Linux host that holds a Bluetooth session with a Casambi Evolution network. "
            "Local network only, no authentication. Every request must name the host by its own name "
            "(its hostname, bare or with .local, .lan, .home, .home.arpa, .internal or .localdomain), "
            "one of its IP addresses, localhost, or a name configured in HTTP_EXTRA_HOSTS; any other "
            "Host gets a plain-text 403 (DNS-rebinding protection). A browser POST from another origin "
            "gets a JSON 403. Light, group and scene commands reply with a ticket: read GET "
            "/api/commands?ticket=N until final is true to know whether the light changed; only "
            "confirmed and already mean the light was seen in that state. docs/api.md in the "
            "repository is the full reference."
        ),
    },
    "paths": {
        "/api": {
            "get": {
                "summary": "Short index: this spec's location and every endpoint",
                "responses": {
                    "200": _json(
                        "Index",
                        {
                            "type": "object",
                            "properties": {
                                "name": {"type": "string"},
                                "build": {"type": "string"},
                                "openapi": {"type": "string"},
                                "docs": {"type": "string"},
                                "note": {"type": "string"},
                                "endpoints": {
                                    "type": "array",
                                    "items": {
                                        "type": "object",
                                        "properties": {
                                            "method": {"type": "string"},
                                            "path": {"type": "string"},
                                            "summary": {"type": "string"},
                                        },
                                    },
                                },
                            },
                        },
                    )
                },
            }
        },
        "/openapi.json": {
            "get": {"summary": "This document", "responses": {"200": _json("OpenAPI 3.0", _OBJECT)}}
        },
        "/api/health": {
            "get": {
                "summary": (
                    "For the host's health monitor: the link's phase, whether it is ready, how long "
                    "the service has gone without a ready session across restarts (down_s), the "
                    "uptime, whether a network is loaded, and the build. 200, or 503 when max_down_s "
                    "is given and down_s exceeds it, or max_mqtt_down_s and mqtt_down_s (or MQTT is off)"
                ),
                "parameters": [
                    {
                        "name": "max_down_s",
                        "in": "query",
                        "required": False,
                        "description": "the caller's threshold: answer 503 when down_s is above it",
                        "schema": {"type": "integer", "minimum": 0},
                    },
                    {
                        "name": "max_mqtt_down_s",
                        "in": "query",
                        "required": False,
                        "description": (
                            "the caller's threshold for the broker: answer 503 when mqtt_down_s is above "
                            "it, or MQTT is off"
                        ),
                        "schema": {"type": "integer", "minimum": 0},
                    },
                ],
                "responses": {
                    "200": _json(
                        "Alive, and within the threshold if one was given", _ref("schemas", "Health")
                    ),
                    "400": _json("max_down_s or max_mqtt_down_s is not a number", _ERROR),
                    "503": _json(
                        "No ready session for longer than max_down_s, or no broker for longer than "
                        "max_mqtt_down_s",
                        _ref("schemas", "Health"),
                    ),
                },
            }
        },
        "/api/status": {
            "get": {
                "summary": (
                    "Live state: the link (phase, target, handshake, RSSI, counters, drops by reason, "
                    "confirmation counts), what the radio hears, the network, every light, group and "
                    "scene, and the service"
                ),
                "description": (
                    "Top-level objects: link, heard[], answerers[], network, lights[], groups[], scenes[], "
                    "device. Numbers that do not exist yet are null, not 0: lights[].on and brightness "
                    "until the light has reported, groups[].on and lights_on until one of its lights has, "
                    "heard[].scan_responses and "
                    "link.scan_responses_* are null unless the last survey was active (link.active_survey). "
                    "answerers[] lists up to 12 devices outside the network that answered a scan request in "
                    "the last active survey (address, type, rssi, answers, company id, name), strongest "
                    "first: something to probe that is not a Casambi unit. link.probe is the last POST "
                    "/api/probe: state waiting, running or done; connected, held, error (hex, the "
                    "controller's HCI status when it did not connect, or the drop reason), ms (the last "
                    "dial's time to a link or to giving up), and the interval, latency "
                    "and timeout the link settled on in Bluetooth units; null before the first. link.phase "
                    "is one of idle, scanning, connecting, handshake, reading the state burst, ready, "
                    "waiting to retry, paused; commands go out only in ready (link.ready)."
                ),
                "responses": {"200": _json("Status", _ref("schemas", "Status"))},
            }
        },
        "/api/units": {
            "get": {
                "summary": (
                    "Every unit, light or not: raw state bytes, flags, priority and its name, condition "
                    "(con, its name, problem), active scene (sid), battery, overheat, report age, control "
                    "layout"
                ),
                "responses": {
                    "200": _json("Units", {"type": "object", "properties": {"units": _OBJECTS}}),
                },
            }
        },
        "/api/faults": {
            "get": {
                "summary": (
                    "Faults the units report about themselves: an overheat flag (online units), a battery "
                    "at or below 20 %, a problem in the unit's condition byte (online units; a power "
                    "failure, what a light cut at the wall says, is not one). A fault counts while it is "
                    "reported and for within_s after it was last seen, so a flag raised between two "
                    "reads is still caught. 200 when every check read its units and found nothing; 503 "
                    "for a fault (listed) or when nothing could be read (determined false)"
                ),
                "parameters": [
                    _query(
                        "kind",
                        {"type": "string", "enum": ["overheat", "battery_low", "condition"]},
                        "One check only; all of them when left out",
                    ),
                    _query("within_s", _int(0, 86400), "How far back a cleared fault still counts; 3600"),
                ],
                "responses": {
                    "200": _json("No fault", _ref("schemas", "Faults")),
                    "400": _BAD,
                    "503": _json("A fault, or nothing could be read", _ref("schemas", "Faults")),
                },
            }
        },
        "/api/network": {
            "get": {
                "summary": (
                    "The network's structure from its stored document, never its keys: units with their "
                    "fixture and controls, groups with their members, scenes"
                ),
                "responses": {"200": _json("Network", _OBJECT)},
            }
        },
        "/api/commands": {
            "get": {
                "summary": "Recent commands and what became of each, oldest first; or one by ticket",
                "parameters": [
                    _query(
                        "ticket",
                        _int(1),
                        "One command; 404 once it has left the journal. It keeps the last 64, dropping "
                        "commands from Home Assistant and group members before an API ticket.",
                    )
                ],
                "responses": {
                    "200": _json(
                        "With ticket: one Command; without: {commands: Command[]}",
                        {
                            "oneOf": [
                                _ref("schemas", "Command"),
                                {
                                    "type": "object",
                                    "required": ["commands"],
                                    "properties": {
                                        "commands": {"type": "array", "items": _ref("schemas", "Command")}
                                    },
                                },
                            ]
                        },
                    ),
                    "404": _json("No such ticket in the journal", _ERROR),
                    "400": _BAD,
                },
            }
        },
        "/api/log": {
            "get": {
                "summary": (
                    "Log lines as JSON, each with a sequence number; since= returns only newer ones, so a "
                    "caller can follow the log"
                ),
                "parameters": [
                    _query(
                        "errors",
                        _FLAG,
                        f"1: the fault ring ({ERROR_LINES} lines no routine line can evict) instead of the "
                        f"log ({LOG_LINES} lines)",
                    ),
                    _query(
                        "since",
                        _int(0),
                        "Only lines with a larger seq: pass the previous reply's next. A collapsed repeat "
                        "moves its line to a new seq.",
                    ),
                    _query(
                        "boot",
                        _int(0),
                        "The boot a previous reply carried. If the service has restarted since, the reply "
                        "says restarted and starts over from the oldest line.",
                    ),
                ],
                "responses": {"200": _json("Lines", _ref("schemas", "Log")), "400": _BAD},
            }
        },
        "/api/debug": {
            "get": {
                "summary": (
                    "Everything in one document: device (the service: build, start, memory, Python, "
                    "restart cause, Bluetooth adapter, MQTT), settings, status, units and commands (the "
                    "arrays /api/units and /api/commands carry), network, log and errors. Never keys or "
                    "passwords."
                ),
                "responses": {"200": _json("Debug dump", _OBJECT)},
            }
        },
        "/log": {
            "get": {"summary": "The log as plain text, oldest first", "responses": {"200": _text("Text")}}
        },
        "/errors": {
            "get": {
                "summary": "The fault ring as plain text, oldest first",
                "responses": {"200": _text("Text")},
            }
        },
        "/api/light": _command(
            "Switch or dim one light, or one channel of a multi-channel unit",
            [
                _query("id", _int(0, 255), "Unit id (lights[].id)", required=True),
                _STATE,
                _BRIGHTNESS,
                _query(
                    "ch",
                    _int(-1, 7),
                    "Channel of a multi-channel unit (lights[].channel); -1 or absent: the whole unit",
                ),
            ],
        ),
        "/api/group": _command(
            "Switch or dim a Casambi group, or every light (id=all), with one mesh operation; members that "
            "do not show the state get their own command",
            [
                _query("id", {"type": "string"}, "Group id 1-255 (groups[].id) or all", required=True),
                _STATE,
                _BRIGHTNESS,
            ],
        ),
        "/api/scene": _command(
            "Recall a scene. Scenes have no state report to check, so a scene's ticket ends as sent.",
            [_query("id", _int(0, 255), required=True)],
        ),
        "/api/reconnect": _action(
            "End the Bluetooth session and start over", "Reconnecting", {"503": _NO_RADIO}
        ),
        "/api/connect": _action(
            "End the session and dial a given unit's own address once, or the network address",
            "Connecting",
            {"404": _json("Not heard", _ERROR), "400": _BAD, "503": _NO_RADIO},
            [
                _query(
                    "via",
                    {"type": "string"},
                    "A unit id heard as a node of this network (heard[].unit), or network",
                    required=True,
                )
            ],
        ),
        "/api/survey": _action(
            "Listen for every advertiser for a few seconds, beside the session or on the next attempt; read "
            "the result in /api/status heard[]",
            "Listening",
            {"400": _BAD, "503": _NO_RADIO},
            [
                _query(
                    "active",
                    _FLAG,
                    "1: send every advertiser a scan request and count the answers (heard[].scan_responses, "
                    "link.scan_responses_units and scan_responses_other). An answer proves the advertiser "
                    "heard this host's adapter; no light changes",
                )
            ],
        ),
        "/api/probe": _action(
            "Link-layer test: dial one address with the given connection parameters, note whether the link "
            "formed and held, then hang up. Nothing is read or written over the link and no light changes. "
            "Runs between sessions, at once while the link is down; read link.probe in /api/status, and "
            "the log",
            "Waiting to run",
            {
                "400": _BAD,
                "404": _json("via names a unit not heard", _ERROR),
                "409": _json("A probe is already waiting", _ERROR),
                "503": _NO_RADIO,
            },
            _PROBE_PARAMETERS,
        ),
        "/api/radio": {
            "post": {
                "summary": (
                    "Settings for testing what linking depends on; not kept across restarts. link.radio in "
                    "/api/status shows them"
                ),
                "parameters": [
                    _query(
                        "sessions",
                        _FLAG,
                        "0: end the session up and dial none, so probes run at once; 1 by default",
                    ),
                    _query(
                        "standby",
                        _FLAG,
                        "0: hold no standby session; 1 by default (STANDBY in .env sets it at start)",
                    ),
                ],
                "responses": {
                    "200": _json("Applied", _REPLY),
                    "400": _BAD,
                    "403": _CROSS,
                    "503": _json("The radio could not apply it; error says why", _ERROR),
                },
            }
        },
        "/api/failover": _action(
            "A test of the standby session: the main link ends as a drop would and the standby takes "
            "over, with no outage. Read link.promotions and link.standby in /api/status. No light changes",
            "Failing over",
            {
                "409": _json("No standby session is up (link.standby.state)", _ERROR),
                "503": _NO_RADIO,
            },
        ),
        "/api/refresh": _action(
            "Check the network in the Casambi cloud; read network.cloud in /api/status", "Fetching"
        ),
        "/api/restart": _action(
            "Restart the service after replying. The Bluetooth session is ended cleanly first so the unit "
            "frees its slot, and the container's restart policy brings the service back. "
            "device.restart_cause then reads 'asked for over the web API'.",
            "Restarting",
        ),
    },
    "components": {
        "responses": {
            "Taken": _json("The link is up and the command was taken; follow its ticket", _REPLY),
            "Held": _json(
                "The link is down (state held) or back but reading the units' first reports (state "
                "settling); held for 15 s at most and sent if the link is ready by then; follow its ticket",
                _REPLY,
            ),
            "Bad": _json("A parameter is missing or out of range", _ERROR),
            "Unknown": _json("No such light, group or scene in this network", _ERROR),
            "Refused": _json(
                "Not taken: no network is loaded yet. The ticket is real; its outcome is refused.",
                _ERROR,
            ),
            "CrossOrigin": _json("A browser POST whose Origin is not this host", _ERROR),
        },
        "schemas": {
            "Reply": {
                "type": "object",
                "properties": {
                    "ok": {"type": "boolean"},
                    "ticket": {
                        "type": "integer",
                        "nullable": True,
                        "description": (
                            "Light, group and scene commands: read GET /api/commands?ticket=N. null for "
                            "reconnect, connect, survey, probe, radio, refresh and restart."
                        ),
                    },
                    "state": {
                        "type": "string",
                        "description": (
                            "sent, held, settling, reconnecting, connecting, listening, probing, set, "
                            "fetching, restarting"
                        ),
                    },
                    "message": {"type": "string"},
                },
            },
            "Error": {
                "type": "object",
                "properties": {
                    "ok": {"type": "boolean", "enum": [False]},
                    "error": {"type": "string"},
                    "ticket": {
                        "type": "integer",
                        "nullable": True,
                        "description": "A 503 refusal carries the refused command's ticket; otherwise null",
                    },
                },
            },
            "Faults": {
                "type": "object",
                "properties": {
                    "ok": {"type": "boolean"},
                    "determined": {
                        "type": "boolean",
                        "description": "Every check read at least one of its units (or had none to read)",
                    },
                    "within_s": {"type": "integer"},
                    "checks": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "kind": {"type": "string"},
                                "watched": {"type": "integer", "description": "Units that carry it"},
                                "reported": {"type": "integer", "description": "Of those, units read"},
                                "determined": {"type": "boolean"},
                                "faults": {"type": "integer"},
                            },
                        },
                    },
                    "faults": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "kind": {"type": "string", "enum": ["overheat", "battery_low", "condition"]},
                                "unit": {"type": "integer"},
                                "name": {"type": "string"},
                                "detail": {"type": "string"},
                                "active": {"type": "boolean", "description": "Still reported now"},
                                "first_s_ago": {"type": "integer"},
                                "last_s_ago": {"type": "integer"},
                            },
                        },
                    },
                    "error": {"type": "string", "description": "Why nothing could be read"},
                },
            },
            "Health": {
                "type": "object",
                "properties": {
                    "ok": {"type": "boolean", "description": "False only with a 503"},
                    "phase": {"type": "string", "description": "link.phase"},
                    "ready": {"type": "boolean", "description": "Commands go out now"},
                    "down_s": {
                        "type": "integer",
                        "description": (
                            "Seconds without a ready session, counted across restarts from the last "
                            "ready moment (or the first start); 0 while ready. A stop by signal is not "
                            "counted; after a crash or a kill it can overstate the outage by up to 60 s"
                        ),
                    },
                    "mqtt_down_s": {
                        "type": "integer",
                        "nullable": True,
                        "description": (
                            "Seconds since the MQTT broker was last connected (since the start when it "
                            "never was); 0 while connected; null with MQTT off"
                        ),
                    },
                    "uptime_s": {"type": "integer"},
                    "network": {"type": "boolean", "description": "A network is loaded"},
                    "build": {"type": "string"},
                },
            },
            "Command": {
                "type": "object",
                "properties": {
                    "ticket": {"type": "integer"},
                    "parent": {
                        "type": "integer",
                        "nullable": True,
                        "description": (
                            "The group command this member's own command came from; null for a command "
                            "that was asked for"
                        ),
                    },
                    "source": {"type": "string", "enum": ["web", "mqtt", "fallback"]},
                    "kind": {"type": "string", "enum": ["light", "scene", "group", "all"]},
                    "id": {"type": "integer"},
                    "channel": {"type": "integer"},
                    "state": {
                        "type": "string",
                        "enum": ["on", "off", None],
                        "nullable": True,
                        "description": "null for a scene",
                    },
                    "brightness": {"type": "integer", "nullable": True},
                    "outcome": {
                        "type": "string",
                        "enum": [
                            "held",
                            "awaiting",
                            "confirmed",
                            "partial",
                            "unconfirmed",
                            "already",
                            "sent",
                            "superseded",
                            "replaced",
                            "expired",
                            "overflow",
                            "session_ended",
                            "invalid",
                            "refused",
                        ],
                    },
                    "final": {"type": "boolean", "description": "The outcome will not change"},
                    "writes": {"type": "integer"},
                    "failed_writes": {"type": "integer"},
                    "tracked": {
                        "type": "integer",
                        "description": "Units checked against their own state reports",
                    },
                    "reached": {
                        "type": "integer",
                        "description": (
                            "Of those, units that reported the commanded state or were already in it; not "
                            "the ones a newer command took over"
                        ),
                    },
                    "children": {
                        "type": "integer",
                        "description": (
                            "Group members sent their own command: on/off-only lights switched off one by "
                            "one, and members that did not show the state and that no newer command or "
                            "scene has named since"
                        ),
                    },
                    "age_ms": {"type": "integer", "description": "Since it arrived"},
                    "sent_after_ms": {
                        "type": "integer",
                        "nullable": True,
                        "description": "From arrival to the first write",
                    },
                    "done_after_ms": {
                        "type": "integer",
                        "nullable": True,
                        "description": "From arrival to its final outcome",
                    },
                    "latency_ms": {
                        "type": "integer",
                        "nullable": True,
                        "description": "From the write to the confirming report",
                    },
                },
                "required": ["ticket", "outcome", "final"],
            },
            "Log": {
                "type": "object",
                "properties": {
                    "next": {"type": "integer", "description": "Pass as since= on the next call"},
                    "gap": {
                        "type": "boolean",
                        "description": "Lines after since= left the ring before this call read them",
                    },
                    "lines": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "seq": {"type": "integer"},
                                "uptime_s": {"type": "integer"},
                                "repeats": {"type": "integer"},
                                "text": {"type": "string"},
                            },
                        },
                    },
                    "restarted": {
                        "type": "boolean",
                        "description": (
                            "The service restarted after the call that gave since= (boot= differs, or "
                            "since= is past every line): the lines start over from the oldest held"
                        ),
                    },
                    "boot": {
                        "type": "integer",
                        "description": "Drawn at every start; pass it back as boot= with since=",
                    },
                },
            },
            "Status": {
                "type": "object",
                "properties": {
                    "link": _OBJECT,
                    "heard": _OBJECTS,
                    "answerers": _OBJECTS,
                    "network": _OBJECT,
                    "lights": _OBJECTS,
                    "groups": _OBJECTS,
                    "scenes": _OBJECTS,
                    "switch_events": {
                        "type": "array",
                        "items": _OBJECT,
                        "description": "The last 16 button events of the network's switches and remotes, "
                        "newest first: unit, name, kind (button), number (from 1), type (press, "
                        "short_release, long_release, release), held_ms, s_ago",
                    },
                    "faults": {
                        "type": "array",
                        "nullable": True,
                        "items": _OBJECT,
                        "description": "As GET /api/faults lists them within the last hour; null before the "
                        "units were read",
                    },
                    "device": _OBJECT,
                },
            },
        },
    },
}

OPENAPI_JSON = json.dumps(OPENAPI, separators=(",", ":")).encode()
