"""The HCI layer against a socket pair standing in for the adapter: commands, credits, connections."""

from __future__ import annotations

import socket
import struct
from collections.abc import Iterator

import pytest

import casambi_bridge.hci as hcimod
from casambi_bridge.hci import (
    PKT_ACL,
    PKT_CMD,
    PKT_EVENT,
    ConnParams,
    Hci,
    HciError,
    HciNoAnswer,
    Link,
)

LE_CREATE_CONNECTION = (0x08 << 10) | 0x000D


@pytest.fixture
def pair() -> Iterator[tuple[Hci, socket.socket]]:
    ours, adapter = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    hci = Hci(0)
    hci.sock = ours
    yield hci, adapter
    ours.close()
    adapter.close()


def sent(adapter: socket.socket) -> list[bytes]:
    adapter.setblocking(False)
    out = []
    while True:
        try:
            out.append(adapter.recv(4096))
        except BlockingIOError:
            return out


def event(code: int, params: bytes) -> bytes:
    return bytes((PKT_EVENT, code, len(params))) + params


def command_status(status: int, op: int) -> bytes:
    return event(0x0F, struct.pack("<BBH", status, 1, op))


def le_connection_complete(handle: int, peer: str = "00:00:5e:00:53:01") -> bytes:
    addr = bytes(reversed(bytes.fromhex(peer.replace(":", ""))))
    d = struct.pack("<BBHBB6sHHHB", 0x01, 0, handle, 0, 0, addr, 24, 0, 400, 0)
    return event(0x3E, d)


def acl(handle: int, pdu: bytes, cid: int = 4) -> bytes:
    l2 = struct.pack("<HH", len(pdu), cid) + pdu
    return struct.pack("<BHH", PKT_ACL, handle | 0x2000, len(l2)) + l2


def test_a_command_never_answered_raises_so_the_adapter_is_reset(pair: tuple[Hci, socket.socket]) -> None:
    hci, adapter = pair
    with pytest.raises(HciNoAnswer):
        hci.cmd(0x08, 0x000B, b"\x00" * 7, timeout=0.1, what="scan parameters")
    assert sent(adapter)[0][0] == PKT_CMD


def test_a_refused_connection_reports_the_controller_s_own_status(pair: tuple[Hci, socket.socket]) -> None:
    hci, adapter = pair
    adapter.send(command_status(0x12, LE_CREATE_CONNECTION))
    link, status = hci.connect("00:00:5e:00:53:01", 0, ConnParams(), 1.0)
    assert link is None and status == 0x12


def test_data_ahead_of_its_connection_event_is_kept_for_the_link(pair: tuple[Hci, socket.socket]) -> None:
    hci, adapter = pair
    adapter.send(command_status(0, LE_CREATE_CONNECTION))
    # Over USB the peer's first ATT packet can overtake the event that names its handle.
    adapter.send(acl(0x40, b"\x1b\x09\x00hello"))
    adapter.send(le_connection_complete(0x40))
    link, status = hci.connect("00:00:5e:00:53:01", 0, ConnParams(), 1.0)
    assert status == 0 and link is not None
    assert [(h, v) for _, h, v in link.notifications] == [(9, b"hello")]


def test_data_for_an_unknown_handle_outside_a_connect_is_dropped(pair: tuple[Hci, socket.socket]) -> None:
    hci, adapter = pair
    adapter.send(acl(0x41, b"\x1b\x09\x00late"))
    assert hci.pump(0.1)
    assert not hci._early_acl


def test_a_frame_longer_than_the_buffers_goes_out_one_fragment_per_credit(
    pair: tuple[Hci, socket.socket],
) -> None:
    hci, adapter = pair
    hci.acl_mtu, hci.acl_buffers, hci._credits = 27, 2, 1
    link = Link(0x40, "00:00:5e:00:53:01", 24, 0, 400)
    hci.links[link.handle] = link
    hci.send_l2(link, 4, bytes(66))  # 70 bytes with its header: three fragments
    hci._flush()
    first = sent(adapter)
    assert len(first) == 1 and hci._credits == 0
    assert struct.unpack_from("<H", first[0], 1)[0] >> 12 == 0  # the frame's start
    adapter.send(event(0x13, struct.pack("<BHH", 1, 0x40, 2)))  # two buffers free again
    hci.pump(0.1)
    rest = sent(adapter)
    assert len(rest) == 2 and hci._credits == 0
    assert all(struct.unpack_from("<H", p, 1)[0] >> 12 == 1 for p in rest)  # continuations
    assert sum(len(p) - 5 for p in first + rest) == 70


def test_every_wait_calls_the_heartbeat(pair: tuple[Hci, socket.socket]) -> None:
    hci, _adapter = pair
    beats: list[int] = []
    hci.on_wait = lambda: beats.append(1)
    assert not hci.wait(lambda: False, 0.2)
    assert len(beats) >= 2


def test_a_link_that_drops_before_it_is_polled_is_handed_back_lost(pair: tuple[Hci, socket.socket]) -> None:
    """The standby's dial is polled a pass later: a link that never established (0x3e) may have
    connected and dropped in between, and must not come back looking alive."""
    hci, adapter = pair
    adapter.send(command_status(0, LE_CREATE_CONNECTION))
    assert hci.connect_start("00:00:5e:00:53:01", 0, ConnParams()) == 0
    adapter.send(le_connection_complete(0x40))
    adapter.send(event(0x05, struct.pack("<BHB", 0, 0x40, 0x3E)))  # disconnection complete
    while hci.pump(0.05):
        pass
    got = hci.connect_poll()
    assert got is not None
    link, status = got
    assert status == 0 and link is not None and link.lost and link.reason == 0x3E
    assert 0x40 not in hci.links


ADAPTERS = {0: "00:00:5e:00:53:a0", 2: "00:00:5e:00:53:a1"}


def test_an_adapter_named_by_its_address_is_found_under_its_index_now(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(hcimod, "adapters", lambda: ADAPTERS)
    assert Hci("00:00:5e:00:53:a1").locate() == 2


def test_an_adapter_once_opened_is_followed_by_its_address(monkeypatch: pytest.MonkeyPatch) -> None:
    # Replugged while this process held hci1, it came back as hci2.
    monkeypatch.setattr(hcimod, "adapters", lambda: ADAPTERS)
    h = Hci(1)
    assert h.locate() == 1  # its address is not known before its first open
    h.address = "00:00:5e:00:53:a1"
    assert h.locate() == 2


def test_an_adapter_not_on_the_host_is_an_adapter_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hcimod, "adapters", lambda: {0: "00:00:5e:00:53:a0"})
    with pytest.raises(HciError, match="00:00:5e:00:53:a1"):
        Hci("00:00:5e:00:53:a1").locate()


def test_an_index_is_kept_when_the_adapters_cannot_be_listed(monkeypatch: pytest.MonkeyPatch) -> None:
    def refused() -> dict[int, str]:
        raise OSError(97, "Address family not supported by protocol")

    monkeypatch.setattr(hcimod, "adapters", refused)
    h = Hci(1)
    h.address = "00:00:5e:00:53:a1"
    assert h.locate() == 1
    with pytest.raises(HciError, match="listed"):
        Hci("00:00:5e:00:53:a1").locate()
