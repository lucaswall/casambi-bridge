from __future__ import annotations

import pytest

from casambi_bridge.advert_table import FRESH_MS, AdvSlot, note_rssi, slot_for

U32 = 0xFFFFFFFF


@pytest.fixture
def table() -> list[AdvSlot]:
    return [AdvSlot() for _ in range(3)]


def heard(table: list[AdvSlot], address: str, network: bool, now: int, rssi: int = -60) -> AdvSlot | None:
    s = slot_for(table, address, now)
    if s is not None:
        note_rssi(s, rssi, now)
        s.network = network
    return s


def test_an_address_keeps_its_slot(table: list[AdvSlot]) -> None:
    a = heard(table, "00:00:5e:00:53:02", False, 10)
    b = heard(table, "00:00:5e:00:53:03", False, 20)
    assert a is not None
    assert a is not b
    assert heard(table, "00:00:5e:00:53:02", False, 30) is a
    assert a.samples == 2
    assert not table[2].used


def test_a_full_table_gives_up_its_oldest_unit_never_the_network(table: list[AdvSlot]) -> None:
    net = heard(table, "00:00:5e:00:53:01", True, 100)
    a = heard(table, "00:00:5e:00:53:02", False, 200)
    b = heard(table, "00:00:5e:00:53:03", False, 300)
    assert a is not None
    assert heard(table, "00:00:5e:00:53:04", False, 400) is a
    assert a.text == "00:00:5e:00:53:04"
    assert a.samples == 1
    assert heard(table, "00:00:5e:00:53:01", True, 500) is net
    assert heard(table, "00:00:5e:00:53:05", False, 600) is b


# The unit heard just after the rollover reads 49, below the one heard before it. The firmware's
# uint32 sums wrap; the masks reproduce the values it passes.
def test_ages_compare_across_the_clock_rollover(table: list[AdvSlot]) -> None:
    before = U32 - 50
    heard(table, "00:00:5e:00:53:01", True, 0)
    old = heard(table, "00:00:5e:00:53:02", False, before)
    heard(table, "00:00:5e:00:53:03", False, (before + 100) & U32)
    assert heard(table, "00:00:5e:00:53:04", False, (before + 200) & U32) is old


def test_the_signal_is_smoothed_and_starts_over_when_stale(table: list[AdvSlot]) -> None:
    a = heard(table, "00:00:5e:00:53:02", False, 1000, -60)
    assert a is not None
    heard(table, "00:00:5e:00:53:02", False, 1100, -70)
    assert a.rssi == -63
    assert a.samples == 2
    heard(table, "00:00:5e:00:53:02", False, 1100 + FRESH_MS, -80)  # 30 s: still current
    assert a.rssi == -67
    heard(table, "00:00:5e:00:53:02", False, 1100 + FRESH_MS + 31000, -90)
    assert a.rssi == -90
    assert a.samples == 1
