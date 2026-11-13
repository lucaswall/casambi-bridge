"""Every route the web server answers, for GET /api and for the test that holds the OpenAPI spec
(openapi.py) and web.py to the same list. docs/api.md is the reference."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ApiRoute:
    method: str
    path: str
    summary: str


API_ROUTES: tuple[ApiRoute, ...] = (
    ApiRoute("GET", "/", "the controller's page, for a person"),
    ApiRoute("GET", "/api", "this index"),
    ApiRoute("GET", "/openapi.json", "the OpenAPI 3.0 description of every endpoint"),
    ApiRoute(
        "GET", "/api/health", "cheap liveness for a health monitor: phase, ready, uptime, network, build"
    ),
    ApiRoute("GET", "/api/status", "live state: link, radio, network, lights, groups, scenes, device"),
    ApiRoute("GET", "/api/units", "every unit's raw state, flags, battery and overheat"),
    ApiRoute(
        "GET", "/api/faults", "fixture faults: overheat, low battery, a problem condition; 503 while any"
    ),
    ApiRoute("GET", "/api/network", "units with their fixtures and controls, groups with members, scenes"),
    ApiRoute("GET", "/api/commands", "recent commands and what became of each; ?ticket=N for one"),
    ApiRoute("GET", "/api/log", "the log as JSON; ?since=N for newer lines, ?errors=1 for the fault ring"),
    ApiRoute("GET", "/api/debug", "everything in one document, for a bug report"),
    ApiRoute("GET", "/log", "the log as text"),
    ApiRoute("GET", "/errors", "the fault ring as text"),
    ApiRoute("POST", "/api/light", "switch or dim a light: id, state=on|off, brightness 0-255, ch"),
    ApiRoute("POST", "/api/group", "switch or dim a group: id or all, state, brightness"),
    ApiRoute("POST", "/api/scene", "recall a scene: id"),
    ApiRoute("POST", "/api/reconnect", "end the Bluetooth session and start over"),
    ApiRoute("POST", "/api/connect", "dial a unit's own address once: via=<unit id>|network"),
    ApiRoute(
        "POST", "/api/survey", "listen for every advertiser for a few seconds; active=1 counts scan responses"
    ),
    ApiRoute("POST", "/api/probe", "link-layer test: dial an address with given parameters, then hang up"),
    ApiRoute("POST", "/api/radio", "test settings: sessions and standby (0 or 1); not kept across restarts"),
    ApiRoute("POST", "/api/failover", "end the main link as a drop would, for the standby to take over"),
    ApiRoute("POST", "/api/refresh", "fetch the network from the Casambi cloud"),
    ApiRoute("POST", "/api/restart", "restart the service, ending the Bluetooth session cleanly first"),
)
