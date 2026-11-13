"""The network document from the Casambi cloud: id lookup, login, the network, and the fixture types
it uses. The password is sent to the cloud and nowhere else; the answer carries the network's keys
and is handed to the store only."""

from __future__ import annotations

import enum
import http.client
import json
import time
import urllib.error
import urllib.request
from typing import Any

from . import network_doc
from .casambi_model import NETWORK_ID_LEN
from .log import logerror, logline

API = "https://api.casambi.com"
DEVICE_NAME = "casambi-bridge"
# The whole fetch, every request included: a cloud that hangs must not hold the next check.
BUDGET_S = 90
REQUEST_TIMEOUT_S = 30


class Result(enum.IntEnum):
    Failed = 0
    Unchanged = 1
    Updated = 2


class _Http(Exception):
    def __init__(self, code: int, what: str) -> None:
        super().__init__(what)
        self.code = code


def _call(
    method: str, url: str, body: dict[str, Any] | None, session: str, deadline: float
) -> tuple[int, Any]:
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError("the cloud took longer than 90 s in all")
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    req.add_header("User-Agent", DEVICE_NAME)
    if session:
        req.add_header("X-Casambi-Session", session)
    try:
        with urllib.request.urlopen(req, timeout=min(REQUEST_TIMEOUT_S, left)) as r:
            raw = r.read()
            return r.status, json.loads(raw) if raw else None
    except urllib.error.HTTPError as e:
        return e.code, None


def fetch(
    address: str, password: str, revision: int, held_id: str
) -> tuple[Result, dict[str, Any] | None, str]:
    """(result, document, why). revision 0 asks for the whole network. The document is the pruned
    network plus its fixture types, ready for network_doc.load_network and the store."""
    deadline = time.monotonic() + BUDGET_S
    uuid = address.replace(":", "").lower()
    try:
        code, ans = _call("GET", f"{API}/network/uuid/{uuid}", None, "", deadline)
        if code != 200:
            why = "the cloud knows no network at this address" if code == 404 else "network lookup failed"
            return Result.Failed, None, f"{why} (HTTP {code})"
        # Cut as load_network cuts the stored one, or the two never compare equal.
        nid = network_doc.copy(NETWORK_ID_LEN, str(_field(ans, "id")))
        if not nid:
            return Result.Failed, None, "network lookup answered without an id"
        # The address now names another network: its revision can match the one held.
        if revision != 0 and held_id != nid:
            logerror("cloud", "the stored network is not the one at this address; downloading it whole")
            revision = 0

        code, ans = _call(
            "POST",
            f"{API}/network/{nid}/session",
            dict(password=password, deviceName=DEVICE_NAME),
            "",
            deadline,
        )
        if code != 200:
            why = "the cloud refused the network password" if code in (401, 403) else "login failed"
            return Result.Failed, None, f"{why} (HTTP {code})"
        session = str(_field(ans, "session"))

        body = {"formatVersion": 1, "deviceName": DEVICE_NAME, "revision": revision}
        code, ans = _call("PUT", f"{API}/network/{nid}/", body, session, deadline)
        if code != 200 or not isinstance(ans, dict):
            why = "the cloud says the network is gone" if code == 410 else "network download failed"
            return Result.Failed, None, f"{why} (HTTP {code})"
        if ans.get("status") == "UPTODATE":
            return Result.Unchanged, None, ""
        doc = network_doc.network_filter(ans)
        logline("cloud", f"network answer {len(json.dumps(ans))} bytes")
        # A full answer at the revision held: loading it means a restart, and the same answer
        # after that restart would be a loop.
        if revision != 0 and (doc.get("network") or {}).get("revision", 0) == revision:
            return Result.Unchanged, None, ""

        fixtures: list[dict[str, Any]] = []
        for type_id in network_doc.missing_fixtures(doc):
            code, fx = _call("GET", f"{API}/fixture/{type_id}", None, "", deadline)
            # A type the cloud does not have is final; anything else fails the fetch, or the gap
            # would be stored and every later check would answer UPTODATE.
            if code == 404:
                logerror("cloud", f"fixture {type_id}: the cloud has no such type; its units get no light")
                continue
            if code != 200 or not isinstance(fx, dict):
                return Result.Failed, None, f"fixture {type_id} could not be fetched (HTTP {code})"
            fx = network_doc.fixture_filter(fx)
            if not network_doc.fixture_usable(fx):
                logerror(
                    "cloud", f"fixture {type_id} is beyond what this service models; its units get no light"
                )
                continue
            fixtures.append(fx)
        doc.pop("status", None)
        doc.setdefault("fixtures", []).extend(fixtures)
        _, bad = network_doc.load_network(doc)
        if bad:
            return Result.Failed, None, f"the downloaded network is unusable: {bad}"
        doc["network"]["id"] = nid
        return Result.Updated, doc, ""
    except (urllib.error.URLError, http.client.HTTPException, OSError, TimeoutError, ValueError) as e:
        return Result.Failed, None, f"cloud unreachable: {type(e).__name__}: {e}"


def _field(ans: Any, name: str) -> Any:
    """A field of a JSON object answer; "" when the answer is not an object or lacks it."""
    return (ans.get(name) or "") if isinstance(ans, dict) else ""
