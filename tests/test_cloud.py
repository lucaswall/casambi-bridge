"""The cloud fetch survives answers it does not expect: a failure, never an exception."""

from __future__ import annotations

import http.client
from typing import Any

import pytest

from casambi_bridge import cloud


def answering(*answers: Any) -> Any:
    it = iter(answers)

    def call(method: str, url: str, body: Any, session: str, deadline: float) -> tuple[int, Any]:
        a = next(it)
        if isinstance(a, BaseException):
            raise a
        return a

    return call


@pytest.mark.parametrize(
    "answers",
    [
        [(200, ["not", "an", "object"])],
        [(200, {"id": "n1"}), (200, "a string")],
        [http.client.IncompleteRead(b"partial", 100)],
        [http.client.BadStatusLine("garbage")],
    ],
)
def test_odd_answers_fail_the_fetch(monkeypatch: pytest.MonkeyPatch, answers: list[Any]) -> None:
    monkeypatch.setattr(cloud, "_call", answering(*answers, (500, None), (500, None)))
    r, doc, why = cloud.fetch("00:00:5e:00:53:01", "pw", 0, "")
    assert r == cloud.Result.Failed and doc is None and why


def test_a_long_network_id_is_cut_as_the_stored_one_is(monkeypatch: pytest.MonkeyPatch) -> None:
    long_id = "x" * 40
    seen: list[str] = []

    def call(method: str, url: str, body: Any, session: str, deadline: float) -> tuple[int, Any]:
        seen.append(url)
        return (200, {"id": long_id}) if not session and method == "GET" else (401, None)

    monkeypatch.setattr(cloud, "_call", call)
    cloud.fetch("00:00:5e:00:53:01", "pw", 5, "x" * 32)
    # The held id matched: no "not the one at this address" download, and the cut id in the URL.
    assert seen[1].endswith("/network/" + "x" * 32 + "/session")
