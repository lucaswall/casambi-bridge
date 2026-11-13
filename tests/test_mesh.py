"""The radio module's thread-facing functions, without a radio thread."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from casambi_bridge import mesh
from casambi_bridge.command_journal import Outcome
from casambi_bridge.command_queue import Command


def test_an_age_is_never_a_wrap() -> None:
    assert mesh.age_ms(1000, 400) == 600
    assert mesh.age_ms(5, 0xFFFFFFFE) == 7  # across the 32-bit rollover
    # A stamp written after `now` was read: 0, not 49 days.
    assert mesh.age_ms(1000, 1001) == 0


def test_a_heartbeat_newer_than_the_clock_is_not_a_stall(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mesh, "_e", SimpleNamespace(heartbeat=mesh.millis() + 50))
    assert mesh.heartbeat_age_ms() == 0


def test_a_command_with_no_network_has_a_ticket_that_reads_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mesh, "_e", None)
    c = Command(kind=Command.Kind.All, source=Command.Source.Web, id=0, channel=-1, at_ms=mesh.millis())
    taken, ticket = mesh.submit(c)
    assert not taken and ticket > 0
    entry = mesh.command(ticket)
    assert entry is not None and entry.outcome == Outcome.Refused


def test_the_actions_say_when_no_network_is_loaded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mesh, "_e", None)
    assert mesh.probe(mesh.probe_defaults()) == (0, "no network loaded yet")
    assert not mesh.reconnect()
    assert not mesh.survey(True)
    assert mesh.alive()


# --- the handshake against a fake gateway -------------------------------------------------------

NONCE = bytes(range(16))


class Gateway:
    """Runs the key exchange as a unit does. Whether it holds the network key shows only in the
    proof its authentication answer carries."""

    def __init__(self, network_key: bytes) -> None:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ec

        self.ec, self.serialization = ec, serialization
        self.d = ec.generate_private_key(ec.SECP256R1())
        pub = self.d.public_key().public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
        )
        self.x, self.y = pub[1:33], pub[33:65]
        self.network_key = network_key
        self.counter = -1  # the first packet is numbered 0

    def first(self) -> bytes:
        return bytes((0x01, 10, 5)) + (247).to_bytes(2, "big") + bytes(2) + NONCE

    def public_key(self) -> bytes:
        return b"\x02" + self.x[::-1] + self.y[::-1]

    def session_key(self, ours: bytes) -> bytes:
        from casambi_bridge.casambi_crypto import transport_key

        peer = self.ec.EllipticCurvePublicKey.from_encoded_point(
            self.ec.SECP256R1(), b"\x04" + ours[1:33][::-1] + ours[33:65][::-1]
        )
        return transport_key(self.d.exchange(self.ec.ECDH(), peer))

    def sealed(self, key: bytes, body: bytes) -> bytes:
        from casambi_bridge.casambi_crypto import encrypt_then_mac, incoming_nonce

        self.counter += 1
        header = self.counter.to_bytes(4, "little")
        out = encrypt_then_mac(key, incoming_nonce(NONCE, header), header + body)
        assert out is not None
        return out

    def proof(self, ours: bytes, key: bytes) -> bytes:
        from casambi_bridge.casambi_crypto import gateway_proof

        return gateway_proof(self.network_key, ours[1:65], key)


def engine_against(answers: Any) -> Any:
    """An engine whose link is the gateway; answers(ours, key) gives the bodies it sends after
    the authentication, in order."""
    from casambi_bridge.casambi_model import Network, Unit
    from casambi_bridge.hci import Link

    net = Network(
        id="n",
        name="t",
        revision=1,
        protocol=10,
        key=b"\x01" * 16,
        units=[Unit(device_id=5, name="L", type=-1)],
    )
    e = mesh._Engine(net, "00:00:5e:00:53:01")
    e.link = Link(0x40, "00:00:5e:00:53:01", 24, 0, 400)
    e.vh, e.cccd = 9, 10
    gw = Gateway(net.key)
    written: list[bytes] = []
    rx: list[bytes] = []

    def att_request(link: Any, pdu: bytes, want: int, timeout: float = 10.0) -> bytes:
        return b"\x0b" + gw.first() if pdu[0] == 0x0A else b"\x13"

    def write(data: bytes, timed: bool = False) -> bool:
        written.append(data)
        if len(written) == 1:
            rx.append(b"\x03")
        else:
            ours = written[0]
            key = gw.session_key(ours)
            rx.extend(gw.sealed(key, body) for body in answers(ours, key, gw))
        return True

    def wait_rx(timeout_ms: int = 0) -> tuple[int, bytes] | None:
        if not rx:
            return None
        return mesh.millis(), rx.pop(0)

    rx.append(gw.public_key())
    e.hci.att_request = att_request
    e.write = write
    e.wait_rx = wait_rx
    return e


def test_a_gateway_that_proves_the_network_key_is_taken() -> None:
    e = engine_against(lambda ours, key, gw: [b"\x05\x03" + gw.proof(ours, key)])
    assert e.handshake() == mesh.End.Failed  # handshake's "no verdict yet": it went on to settle
    assert e.stats_copy().auth_proof == 1


@pytest.mark.parametrize(
    "answer",
    [
        lambda ours, key, gw: [b"\x05\x03"],  # admin, and no proof at all
        lambda ours, key, gw: [b"\x05\x03" + bytes(32)],  # a proof made without the key
        lambda ours, key, gw: [b"\x42"],  # not an answer
        lambda ours, key, gw: [b""],  # nothing
    ],
)
def test_a_device_without_the_network_key_never_reaches_ready(answer: Any) -> None:
    e = engine_against(answer)
    with pytest.raises(mesh._Fail):
        e.handshake()


def test_unit_states_before_the_answer_wait_for_it_and_are_kept() -> None:
    e = engine_against(lambda ours, key, gw: [b"\x06", b"\x05\x03" + gw.proof(ours, key)])
    assert e.handshake() == mesh.End.Failed
    assert e.stats_copy().auth_proof == 1
    assert e.in_counter == 1


def test_unit_states_and_never_an_answer_fail() -> None:
    e = engine_against(lambda ours, key, gw: [b"\x06"])
    with pytest.raises(mesh._Fail):
        e.handshake()


def test_a_first_packet_numbered_0_does_not_deafen_the_session() -> None:
    gw_box: dict[str, Any] = {}

    def answers(ours: bytes, key: bytes, gw: Any) -> list[bytes]:
        gw_box.update(gw=gw, key=key)
        return [b"\x06", b"\x05\x03" + gw.proof(ours, key)]

    e = engine_against(answers)
    e.handshake()
    gw, key = gw_box["gw"], gw_box["key"]
    e.handle(mesh.millis(), gw.sealed(key, b"\x06"))  # the session's next packet, counter 2
    assert e.stats_copy().bad_packets == 0


def test_other_packets_before_the_answer_are_kept_not_fatal() -> None:
    e = engine_against(lambda ours, key, gw: [b"\x09\x00\x00", b"\xff", b"\x05\x03" + gw.proof(ours, key)])
    assert e.handshake() == mesh.End.Failed
    assert e.stats_copy().auth_proof == 1


def test_a_full_handoff_drops_the_oldest_not_the_newest(monkeypatch: pytest.MonkeyPatch) -> None:
    e = engine_against(lambda ours, key, gw: [])
    monkeypatch.setattr(mesh, "_e", e)
    monkeypatch.setattr(mesh, "HANDOFF_COMMANDS", 4)  # small enough for the journal to show it
    tickets = []
    for i in range(mesh.HANDOFF_COMMANDS + 2):
        c = Command(kind=Command.Kind.All, source=Command.Source.Mqtt, id=0, channel=-1, at_ms=i)
        taken, t = mesh.submit(c)
        assert taken
        tickets.append(t)
    assert len(e.handoff) == mesh.HANDOFF_COMMANDS
    assert [x.ticket for x in e.handoff][-1] == tickets[-1]
    first = mesh.command(tickets[0])
    assert first is not None and first.outcome == Outcome.Overflow
