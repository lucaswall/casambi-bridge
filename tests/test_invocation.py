"""Type-7 invocation frames. The expected fields are what casambi-bt 0.4.0b5's
parse_invocation_stream returns for the same bytes; the first frame is a PTM215B press from
casambi-bt#51."""

from __future__ import annotations

from casambi_bridge.invocation import CopyFilter, Frame, is_client_frame, parse_invocations

U32 = 0xFFFFFFFF


def frames(hex: str) -> tuple[list[Frame], bool]:
    out: list[Frame] = []
    whole = parse_invocations(bytes.fromhex(hex), out.append)
    return out, whole


def assert_press(f: Frame) -> None:
    assert f.flags == 0x0804
    assert f.lifetime == 1
    assert f.opcode == 0x1D
    assert f.origin == 0x15B0
    assert f.target == 0x1506
    assert f.age == 1
    assert f.len == 4
    assert f.payload == bytes([0xF9, 0x00, 0x00, 0x00])


def test_one_frame() -> None:
    f, whole = frames("08041d15b015060001f9000000")
    assert whole
    assert len(f) == 1
    assert_press(f[0])
    assert f[0].handle == -1
    assert not is_client_frame(f[0])


def test_two_frames_back_to_back() -> None:
    f, whole = frames("08041d15b015060001f900000008041e15b215060002f9000000")
    assert whole
    assert len(f) == 2
    assert_press(f[0])
    assert f[1].opcode == 0x1E
    assert f[1].origin == 0x15B2
    assert f[1].age == 2


def test_the_handle_flag_adds_a_byte() -> None:
    f, whole = frames("0a041d15b015060001aaf9000000")
    assert whole
    assert len(f) == 1
    assert f[0].handle == 0xAA
    assert f[0].lifetime == 1
    assert f[0].payload[0] == 0xF9


def test_fewer_than_nine_bytes_are_no_frame() -> None:
    f, whole = frames("08041d15b0150600")
    assert len(f) == 0
    assert whole
    f, whole = frames("08041d15b015060001f9000000080420")
    assert len(f) == 1
    assert whole


def test_a_frame_past_the_end_stops_the_stream() -> None:
    f, whole = frames("08041d15b015060001f900000008041e15b215060002f900")
    assert not whole
    assert len(f) == 1
    assert_press(f[0])
    f, whole = frames("0a041d15b015060001")  # the handle is missing
    assert not whole
    assert len(f) == 0


# An operation this bridge sends: origin 0x0001.
def test_an_origin_without_a_unit_is_a_client() -> None:
    f, _ = frames("28010100010c01000080")
    assert len(f) == 1
    assert is_client_frame(f[0])
    assert f[0].lifetime == 5


def test_copies_are_recognised() -> None:
    first = frames("08041d15b015060001f9000000")[0]
    aged = frames("08041d15b015060087f9000000")[0]
    other = frames("08041d15b215060001f9000000")[0]
    changed = frames("08041d15b015060001f8000000")[0]
    c = CopyFilter()
    assert not c.copy(first[0], 1000)
    assert c.copy(aged[0], 2350)
    assert not c.copy(other[0], 2400)
    assert not c.copy(changed[0], 2450)
    assert not c.copy(first[0], 6100)  # 5.1 s after the first
    assert c.copy(aged[0], 6200)

    # The firmware's uint32 sums wrap; the masks reproduce the values it passes.
    wrap = CopyFilter()
    assert not wrap.copy(first[0], 0xFFFFFC00)
    assert wrap.copy(aged[0], (0xFFFFFC00 + 1350) & U32)
    assert not wrap.copy(aged[0], (0xFFFFFC00 + 5100) & U32)


def test_a_long_lifetime_widens_the_window() -> None:
    fs, _ = frames("78041d15b015060001f9000000")  # lifetime 15: 30 s
    f = fs[-1]
    assert f.lifetime == 15
    c = CopyFilter()
    assert not c.copy(f, 0)
    assert c.copy(f, 29999)
    assert not c.copy(f, 30000)


def test_a_full_filter_forgets_the_oldest() -> None:
    fs, _ = frames("08041d15b015060001f9000000")
    f = fs[-1]
    c = CopyFilter()
    for i in range(17):
        f.origin = 0x1500 | i
        assert not c.copy(f, 1000 + i)
    f.origin = 0x1500  # the oldest, pushed out by the seventeenth
    assert not c.copy(f, 1100)
    f.origin = 0x1510
    assert c.copy(f, 1101)
