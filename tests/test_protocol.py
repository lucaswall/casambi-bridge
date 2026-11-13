"""Framing against casambi-bt 0.4.0b5: the expected bytes come from its OperationsContextEvolution,
its key-exchange packing and its _parseUnitStates, run on the same inputs; the app's key-exchange
form from the rankjie fork's packing (_client.py, struct ">B32s32sBB")."""

from __future__ import annotations

from casambi_bridge.casambi_protocol import (
    AUTH_ANSWER_LEN,
    AUTH_PACKET_LEN,
    KEY_EXCHANGE_MAX,
    AuthAnswer,
    KexForm,
    OpCode,
    Target,
    TargetKind,
    UnitReport,
    access_name,
    auth_answer,
    auth_packet,
    condition_name,
    condition_problem,
    data_packet,
    is_key_exchange_ack,
    is_network_address,
    key_exchange_response,
    le32,
    network_id_from,
    next_origin,
    operation,
    parse_address,
    parse_advert,
    parse_device_pubkey,
    parse_first_response,
    parse_unit_states,
    priority_name,
)

unhex = bytes.fromhex


def assert_hex(expected: str, got: bytes | None) -> None:
    assert got is not None
    assert bytes(got) == unhex(expected)


def test_first_response_fields() -> None:
    r = unhex("010b5d002a0003a0a1a2a3a4a5a6a7a8a9aaabacadaeaf")
    info = parse_first_response(bytes(r), 11)
    assert info is not None
    assert info.mtu == 0x5D
    assert info.unit == 0x002A
    assert info.flags == 0x0003
    assert info.nonce[0] == 0xA0
    assert info.nonce[15] == 0xAF


def test_first_response_version_rules() -> None:
    r = bytearray(unhex("012b5d002a0003a0a1a2a3a4a5a6a7a8a9aaabacadaeaf0001"))
    assert parse_first_response(bytes(r[:23]), 11) is not None  # the 0x2B protocol 11 answers
    assert parse_first_response(bytes(r[:23]), 10) is not None
    assert parse_first_response(bytes(r), 11) is not None  # two trailing bytes
    r[1] = 0x2C  # flags 0x20 | protocol 12: a later Evolution firmware
    assert parse_first_response(bytes(r), 11) is not None
    r[1] = 0x0A
    assert parse_first_response(bytes(r), 11) is not None
    r[1] = 0x09  # Classic
    assert parse_first_response(bytes(r), 11) is None
    r[1] = 0x0B
    r[0] = 0x02
    assert parse_first_response(bytes(r), 11) is None
    r[0] = 0x01
    assert parse_first_response(bytes(r[:22]), 11) is None


def test_device_pubkey_and_our_response() -> None:
    note = bytearray(
        unhex(
            "02edd48202b8e566df6c6ddf2b152c4f3aa2699e99968f27283944b6f017e617"
            "0294576e30657c89f252965958c75ff4565a76a85aa83cda2d2d7197cbeb7d4a19"
        )
    )
    key = parse_device_pubkey(bytes(note))
    assert key is not None
    x, _y = key
    assert x[0] == 0x02  # little-endian on the wire, big-endian out
    assert x[31] == 0xED
    assert parse_device_pubkey(bytes(note[:64])) is None
    note[0] = 0x03
    assert parse_device_pubkey(bytes(note)) is None

    ox = unhex("d65a93977caa3d1b081852ff57a79e465f1660577304baead505dd3a48589cf3")
    oy = unhex("50185e895372df6221ea3a137557e473fddb6755f05bd507c3c533fce9c91285")
    out = key_exchange_response(ox, oy, KexForm.Library)
    assert len(out) == 66
    assert_hex(
        "02f39c58483add05d5eaba04735760165f469ea757ff5218081b3daa7c97935ad6"
        "8512c9e9fc33c5c307d55bf05567dbfd73e45775133aea2162df7253895e185001",
        out,
    )
    out = key_exchange_response(ox, oy, KexForm.App)
    assert len(out) == 67 == KEY_EXCHANGE_MAX
    assert_hex(
        "02f39c58483add05d5eaba04735760165f469ea757ff5218081b3daa7c97935ad6"
        "8512c9e9fc33c5c307d55bf05567dbfd73e45775133aea2162df7253895e18500d01",
        out,
    )


# The official app 3.21.1 takes any type-3 notification as the ack.
def test_key_exchange_ack() -> None:
    ack, longer, other = b"\x03", b"\x03\x01", b"\x05"
    assert is_key_exchange_ack(ack)
    assert is_key_exchange_ack(longer)
    assert not is_key_exchange_ack(other)
    assert not is_key_exchange_ack(ack[:0])


def test_auth_packet_layout() -> None:
    digest = unhex("0ad17c9e6f51cf39ad089fab14b11a58c6c1a87925b4aa559f3b7819942808c9")
    out = auth_packet(2, digest)
    assert len(out) == AUTH_PACKET_LEN
    assert_hex("0100000004020ad17c9e6f51cf39ad089fab14b11a58c6c1a87925b4aa559f3b7819942808c9", out)


# Every public decrypted answer is 05 03 and 32 bytes (casambi-bt-hass#33, #41, #53, #94, #146,
# casambi-bt#9). The official app 3.21.1: byte 1 is the access role, 0 denied; 06 is unit state.
def test_auth_answers() -> None:
    body = bytearray(AUTH_ANSWER_LEN)
    body[0], body[1] = 0x05, 0x03
    verdict, role = auth_answer(bytes(body))
    assert verdict == AuthAnswer.Accepted
    assert role == 3
    assert access_name(role) == "admin"
    verdict, role = auth_answer(bytes(body[:1]))
    assert verdict == AuthAnswer.Accepted
    assert role == -1
    assert access_name(role) is None
    body[1] = 0x01
    verdict, role = auth_answer(bytes(body))
    assert verdict == AuthAnswer.Accepted
    assert access_name(role) == "user"
    body[1] = 0x00
    verdict, role = auth_answer(bytes(body[:2]))
    assert verdict == AuthAnswer.Refused
    assert role == 0
    assert access_name(role) == "denied"
    body[0] = 0x06
    assert auth_answer(bytes(body))[0] == AuthAnswer.Unexpected
    body[0] = 0x07
    assert auth_answer(bytes(body))[0] == AuthAnswer.Unexpected
    assert auth_answer(bytes(body[:0]))[0] == AuthAnswer.Unexpected


# The condition byte and priority as the official app 3.21.1 names them.
def test_condition_and_priority_names() -> None:
    assert condition_name(-1) is None
    assert not condition_problem(-1)
    assert condition_name(0x80) == "ok"
    assert not condition_problem(0x80)
    assert condition_name(0xB0) == "ok"  # info bits 5-4 ignored
    assert condition_name(0x81) == "overheated"
    assert condition_problem(0x81)
    assert condition_problem(0x91)
    assert condition_name(0x85) == "configuration failure"
    assert condition_name(0x87) == "startup state"
    assert not condition_problem(0x87)
    assert not condition_problem(0x88)
    assert condition_name(0x8B) == "open circuit"
    assert condition_problem(0x8B)
    assert not condition_problem(0x8C)
    assert condition_name(0x40) == "power failure"
    assert condition_problem(0x40)
    assert condition_name(0xA0) == "ok"
    assert not condition_problem(0xA0)
    assert condition_name(0xA3) == "vendor error"
    assert condition_problem(0xA3)
    assert condition_name(0xFE) == "offline"
    assert not condition_problem(0xFE)
    assert not condition_problem(0xC1)  # test mode
    assert priority_name(3) == "manual"
    assert priority_name(15) == "startup"
    assert priority_name(7) is None


# The app reads origin >> 8 as the emitting unit, so the high byte stays 0.
def test_origin_wraps_below_any_unit_id() -> None:
    o = 1
    for _ in range(300):
        o = next_origin(o)
        assert o != 0
        assert o <= 255
    assert next_origin(255) == 1
    out = operation(255, OpCode.SetLevel, Target(TargetKind.Unit, 12), b"\x80")
    assert out is not None
    assert len(out) == 10
    assert out[3] == 0x00
    assert out[4] == 0xFF


def test_operations_match_the_library() -> None:
    level, on, scene, off = b"\x80", b"\xff\x05", b"\xff", b"\x00"
    assert_hex("28010100010c01000080", operation(1, OpCode.SetLevel, Target(TargetKind.Unit, 12), level))
    assert_hex("28020100020c010000ff05", operation(2, OpCode.SetLevel, Target(TargetKind.Unit, 12), on))
    assert_hex("28010100030b040000ff", operation(3, OpCode.SetLevel, Target(TargetKind.Scene, 11), scene))
    assert_hex("28010100040000000000", operation(4, OpCode.SetLevel, Target(TargetKind.All, 0), off))


# casambi-bt's _getTarget: a Group is id << 8 | 2, and None, every unit, is 0.
def test_group_and_all_targets_match_the_library() -> None:
    assert Target(TargetKind.Group, 3).code() == 0x0302
    assert Target(TargetKind.All, 0).code() == 0x0000
    off, on = b"\x00", b"\xff\x05"
    assert_hex("28010100010302000000", operation(1, OpCode.SetLevel, Target(TargetKind.Group, 3), off))
    assert_hex("280201000100000000ff05", operation(1, OpCode.SetLevel, Target(TargetKind.All, 0), on))


def test_set_state_opcode_and_limits() -> None:
    payload = b"\x22\x03" + bytes(62)
    assert_hex(
        "2802301234070100002203", operation(0x1234, OpCode.SetState, Target(TargetKind.Unit, 7), payload[:2])
    )
    assert operation(1, OpCode.SetState, Target(TargetKind.Unit, 7), payload[:64]) is None
    # The firmware's third assertion (an output buffer of 10 refused) has no Python counterpart:
    # there is no caller-sized output buffer.


def test_data_packet_framing() -> None:
    op = unhex("28010100010c01000080")
    assert_hex("020000000728010100010c01000080", data_packet(2, op))
    # The firmware's short-output-buffer assertion has no Python counterpart, as above.


def test_the_packet_counter_reads_back() -> None:
    op = unhex("28010100010c01000080")
    assert le32(data_packet(0x12345678, op)) == 0x12345678


def test_unit_states_match_the_library() -> None:
    blob = unhex("0c0310c801140200ff051f00aabbcc330743004400090300")
    seen: list[UnitReport] = []
    assert parse_unit_states(blob, seen.append)
    assert len(seen) == 4
    assert seen[0].id == 12
    assert seen[0].online and seen[0].on
    assert len(seen[0].state) == 2
    assert seen[0].state[0] == 0xC8
    assert seen[0].state[1] == 0x01
    assert seen[1].id == 20
    assert seen[1].online
    assert not seen[1].on
    assert seen[1].state[0] == 0xFF
    assert seen[2].id == 5  # three optional bytes skipped
    assert seen[2].state[0] == 0x33
    assert seen[3].id == 7  # one padding byte skipped
    assert seen[3].state[0] == 0x44


def assert_report(
    r: UnitReport, id: int, flags: int, priority: int, con: int, sid: int, extra: int, state: str
) -> None:
    assert r.id == id
    assert r.flags == flags
    assert r.priority == priority
    assert r.con == con
    assert r.sid == sid
    assert r.extra == extra
    assert r.state_len == len(r.state)
    assert_hex(state, r.state)


# Bodies from casambi-bt-hass#41 and #94; the expected fields are the rankjie fork's
# _parseUnitStates output on the same bytes.
def test_unit_state_optional_bytes() -> None:
    seen: list[UnitReport] = []
    assert parse_unit_states(unhex("011f0380040a00081f13800408081c"), seen.append)
    assert len(seen) == 2
    assert_report(seen[0], 1, 0x1F, 3, 0x80, 4, 0x0A, "00")
    assert_report(seen[1], 8, 0x1F, 3, 0x80, 4, 0x08, "081c")
    seen.clear()
    assert parse_unit_states(unhex("011b130180ff00"), seen.append)
    assert len(seen) == 1
    assert_report(seen[0], 1, 0x1B, 3, -1, 1, 0x80, "ff00")
    seen.clear()
    assert parse_unit_states(unhex("0c0300c8"), seen.append)
    assert_report(seen[0], 12, 0x03, 0, -1, -1, 0xFF, "c8")


def test_a_state_running_past_the_end_is_refused() -> None:
    blob = bytes([0x0C, 0x03, 0x00, 0xC8, 0x05, 0x03, 0x30, 0x01])  # second wants 4 bytes
    seen: list[UnitReport] = []
    assert not parse_unit_states(blob, seen.append)
    assert len(seen) == 1


def test_short_bodies_emit_nothing() -> None:
    blob = bytes([0x0C, 0x03, 0x00])
    seen: list[UnitReport] = []
    assert parse_unit_states(blob, seen.append)
    assert parse_unit_states(blob[:0], seen.append)
    assert len(seen) == 0


def test_addresses_parse_in_either_form() -> None:
    # RFC 7042's documentation range, so no real address ever sits in the tree.
    a = parse_address("00:00:5E:00:53:Af")
    assert a is not None
    assert a[2] == 0x5E
    assert a[5] == 0xAF
    a = parse_address("00005e0053af")
    assert a is not None
    assert a[4] == 0x53
    assert parse_address("00:00:5e:00:53") is None
    assert parse_address("00:00:5e:00:53:af:00") is None
    assert parse_address("00:00:5e:00:53:ag") is None
    assert parse_address("") is None


# The layouts the rankjie fork's select_gateway reads (from the official app's ip.s), run on these
# payloads: it picks the 23-byte node, refuses protocol 9, 22 bytes, another id, and a 22-byte
# short form, and takes a 21-byte one.
def test_adverts_tell_the_network_from_its_units() -> None:
    net = bytes([0x00, 0x00, 0x5E, 0x00, 0x53, 0x01])
    a = parse_advert(unhex("c30300005e0053010b"), net)  # the short form: the network id and the protocol
    assert a is not None
    assert a.unit == -1
    assert a.len == 7
    md = bytearray(unhex("c303a1a2a3a4a5a6a7a8a9aaabac00005e005301072b0000f2"))
    a = parse_advert(bytes(md), net)
    assert a is not None
    assert a.unit == 7
    assert a.len == 23
    assert a.protocol == 11
    md[2 + 19] = 0x09
    a = parse_advert(bytes(md), net)
    assert a is not None
    assert a.protocol == 9
    a = parse_advert(bytes(md[:-1]), net)
    assert a is not None
    assert a.len == 22
    assert a.unit == 7
    assert (
        parse_advert(unhex("c303a1a2a3a4a5a6a7a8a9aaabac00005e005301"), net) is None
    )  # cut before the unit id
    assert (
        parse_advert(unhex("c303a1a2a3a4a5a6a7a8a9aaabac010203040506072b0000f2"), net) is None
    )  # another network
    assert parse_advert(unhex("c3030102030405060b"), net) is None
    assert parse_advert(unhex("4c0000005e0053010b"), net) is None  # another company


def test_the_network_id_comes_from_the_short_form() -> None:
    want = bytes([0x00, 0x00, 0x5E, 0x00, 0x53, 0x01])
    assert network_id_from(unhex("c30300005e0053010b")) == want
    md = unhex("c30300005e00530100000000000000000000000000000000")  # 22 bytes: a node's length
    assert network_id_from(md) is None
    assert network_id_from(md[:-1]) == want
    assert network_id_from(md[:8]) is None  # 6 bytes
    assert network_id_from(unhex("4c0000005e0053010b")) is None


def test_the_network_is_recognised_by_its_address() -> None:
    net = bytes([0x00, 0x00, 0x5E, 0x00, 0x53, 0x01])  # as written: first byte first
    radio = bytes([0x01, 0x53, 0x00, 0x5E, 0x00, 0x00])  # least significant byte first
    other = bytes([0x02, 0x53, 0x00, 0x5E, 0x00, 0x00])
    assert is_network_address(radio, net)
    assert not is_network_address(net, net)
    assert not is_network_address(other, net)
