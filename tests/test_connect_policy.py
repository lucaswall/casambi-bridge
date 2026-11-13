"""Which address each attempt dials and what its ending leads to. The settle exits come from the
state-packet timing in casambi-bt-hass#33 and #94, the RSSI gate from akumap/esp32-casambi's config.h,
the choice of address from the rules under "The network" in docs/protocol.md."""

from __future__ import annotations

import pytest

from casambi_bridge.advert_table import FRESH_MS, AdvSlot
from casambi_bridge.casambi_protocol import AuthAnswer, KexForm
from casambi_bridge.connect_policy import (
    COOL_MS,
    NETWORK_FAILURES_BEFORE_UNITS,
    Attempt,
    Choice,
    End,
    LinkPolicy,
    NodePolicy,
    UnitSet,
    Why,
    backs_off,
    reason_text,
    settle_done,
)

U32 = 0xFFFFFFFF
UINT32_MAX = U32
K_NOW = 100000

table: list[AdvSlot] = []
nodes = NodePolicy()


@pytest.fixture(autouse=True)
def _set_up() -> None:
    table[:] = [AdvSlot() for _ in range(8)]


EVERY_END = (End.Failed, End.Refused, End.Asked, End.Dropped, End.Desynchronised, End.WriteFailed)


def form_after(end: End, reply_written: bool) -> KexForm:
    p = LinkPolicy()
    p.after_attempt(Attempt(reply_written, end))
    return p.form()


def test_the_app_form_is_tried_first() -> None:
    p = LinkPolicy()
    assert p.form() == KexForm.App
    assert not p.locked()


# Failed covers a type-3 refusal, no answer within a step and a link drop, after the reply. Dropped,
# Desynchronised and WriteFailed here are sessions that ended before STABLE_MS.
def test_any_failure_after_the_reply_flips_the_form() -> None:
    assert form_after(End.Failed, True) == KexForm.Library
    assert form_after(End.Refused, True) == KexForm.Library
    assert form_after(End.Dropped, True) == KexForm.Library
    assert form_after(End.Desynchronised, True) == KexForm.Library
    assert form_after(End.WriteFailed, True) == KexForm.Library


def test_a_failure_before_the_reply_flips_nothing() -> None:
    for e in EVERY_END:
        assert form_after(e, False) == KexForm.App


def test_asked_flips_nothing() -> None:
    assert form_after(End.Asked, True) == KexForm.App


def test_the_form_alternates_until_a_session_lasts_then_locks() -> None:
    p = LinkPolicy()
    assert p.after_attempt(Attempt(True, End.Failed))
    assert p.form() == KexForm.Library
    assert p.after_attempt(Attempt(True, End.Dropped))
    assert p.form() == KexForm.App
    p.on_lasting()
    assert p.locked()
    for e in EVERY_END:
        assert not p.after_attempt(Attempt(True, e))
    assert p.form() == KexForm.App


def test_a_refused_key_flips_first_and_asks_the_cloud_second() -> None:
    p = LinkPolicy()
    assert not p.on_auth(AuthAnswer.Refused)
    assert p.after_attempt(Attempt(True, End.Refused))
    assert p.on_auth(AuthAnswer.Refused)
    assert p.on_auth(AuthAnswer.Refused)
    assert not p.on_auth(AuthAnswer.Accepted)
    assert not p.on_auth(AuthAnswer.Refused)


def test_an_unexpected_answer_neither_counts_nor_resets() -> None:
    p = LinkPolicy()
    assert not p.on_auth(AuthAnswer.Unexpected)
    assert not p.on_auth(AuthAnswer.Unexpected)
    assert not p.on_auth(AuthAnswer.Refused)
    assert not p.on_auth(AuthAnswer.Unexpected)
    assert p.on_auth(AuthAnswer.Refused)


def test_only_failures_and_short_sessions_back_off() -> None:
    assert backs_off(End.Failed, False)
    assert backs_off(End.Refused, False)
    assert backs_off(End.Dropped, False)
    assert backs_off(End.Desynchronised, False)
    assert backs_off(End.WriteFailed, False)
    assert not backs_off(End.Dropped, True)
    assert not backs_off(End.Asked, False)


def test_the_settle_ends_at_4_s_whatever_happened() -> None:
    assert settle_done(4000, 2000, False, False, 0)
    assert not settle_done(3999, 0, False, False, 3999)


def test_the_minimum_holds_an_early_end_back() -> None:
    assert not settle_done(1999, 2000, True, True, 1500)
    assert settle_done(2000, 2000, True, True, 0)
    assert settle_done(2000, 2000, False, True, 600)


# casambi-bt-hass#33: a 375 ms gap inside one burst.
def test_600_ms_of_quiet_after_a_report_ends_it() -> None:
    assert settle_done(900, 0, False, True, 600)
    assert not settle_done(900, 0, False, True, 599)
    assert not settle_done(900, 0, False, True, 375)


def test_every_unit_reported_ends_it_at_once() -> None:
    assert settle_done(350, 0, True, True, 0)


# --- which address to dial -------------------------------------------------------------------------


def lights_for_units_1_to_20() -> None:
    global nodes
    lights = UnitSet()
    for u in range(1, 21):
        lights.add(u)
    nodes = NodePolicy()
    nodes.set_lights(lights)


def node(row: int, unit: int, rssi: int) -> AdvSlot:
    """A unit's own advertisement, heard twice and just now, at 00:00:5e:00:53:<unit>."""
    s = table[row] = AdvSlot()
    s.text = f"00:00:5e:00:53:{unit:02x}"
    s.addr = bytes((unit, 0x53, 0x00, 0x5E, 0x00, 0x00))
    s.rssi = rssi
    s.samples = 2
    s.unit = unit
    s.len = 23
    s.protocol = 11
    s.connectable = True
    s.used = True
    s.seen = K_NOW
    return s


def network(row: int, rssi: int) -> AdvSlot:
    s = node(row, 0xFF, rssi)
    s.network = True
    s.unit = -1
    s.len = 7
    s.protocol = 0
    return s


def choose(now: int = K_NOW) -> Choice:
    return nodes.choose(table, now)


def failed(end: End) -> Attempt:
    return Attempt(False, end, False, False, False)


def attempt(a: Attempt, now: int = K_NOW) -> NodePolicy.Outcome:
    """Dials what choose() picks and ends the attempt that way."""
    nodes.dial(choose(now))
    return nodes.after_attempt(a, now)


def test_what_makes_a_node_a_candidate() -> None:
    lights_for_units_1_to_20()
    assert nodes.candidate(node(0, 7, -60), K_NOW)
    assert not nodes.candidate(node(0, 7, -60), K_NOW + FRESH_MS + 1)
    node(0, 7, -60).len = 22
    assert not nodes.candidate(table[0], K_NOW)
    node(0, 7, -60).protocol = 9
    assert not nodes.candidate(table[0], K_NOW)
    node(0, 7, -60).samples = 1
    assert not nodes.candidate(table[0], K_NOW)
    node(0, 7, -60).connectable = False
    assert not nodes.candidate(table[0], K_NOW)
    assert not nodes.candidate(node(0, 21, -60), K_NOW)  # no light: the battery switch
    echo = node(0, 7, -60)  # the network's short form from another address (a TV)
    echo.unit = -1
    echo.len = 7
    assert not nodes.candidate(echo, K_NOW)

    node(0, 7, -60)
    attempt(failed(End.Failed))
    assert not nodes.candidate(table[0], K_NOW)
    assert nodes.candidate(node(1, 8, -70), K_NOW)
    nodes.dial(choose())
    assert nodes.on_node_info(9)
    assert nodes.distrusted(8)
    assert not nodes.candidate(table[1], K_NOW)


def test_the_network_row_needs_only_to_be_current_and_connectable() -> None:
    lights_for_units_1_to_20()
    assert nodes.candidate(network(0, -80), K_NOW)
    assert not nodes.candidate(table[0], K_NOW + FRESH_MS + 1)
    network(0, -80).connectable = False
    assert not nodes.candidate(table[0], K_NOW)


def fail_through_the_network_address(times: int) -> None:
    for _ in range(times):
        c = choose()
        assert c.why == Why.Network
        nodes.dial(c)
        nodes.after_attempt(failed(End.Failed), K_NOW)


# As the official app: the network address first, whatever the units' signal.
def test_the_network_address_is_dialled_first() -> None:
    lights_for_units_1_to_20()
    network(0, -90)
    node(1, 7, -50)
    node(2, 8, -55)
    c = choose()
    assert c.any
    assert c.why == Why.Network
    assert c.via.unit == -1
    assert c.rssi == -90
    assert c.network_rssi == -90
    assert c.nodes == 2


def test_three_network_failures_in_a_row_go_to_the_strongest_unit() -> None:
    lights_for_units_1_to_20()
    network(0, -60)
    node(1, 7, -75)
    node(2, 8, -70)
    fail_through_the_network_address(NETWORK_FAILURES_BEFORE_UNITS - 1)
    assert nodes.network_failures() == NETWORK_FAILURES_BEFORE_UNITS - 1
    fail_through_the_network_address(1)
    c = choose()
    assert c.why == Why.NetworkFailing
    assert c.via.unit == 8
    assert c.nodes == 2
    assert c.network_rssi == -60


# Neither a request nor a refused key says the address fails to link; a lasting session ends the run.
def test_only_failures_to_link_count_against_the_network_address() -> None:
    lights_for_units_1_to_20()
    network(0, -60)
    node(1, 7, -70)
    for end in (End.Asked, End.Refused):
        assert not attempt(failed(end)).cooled
    assert nodes.network_failures() == 0
    attempt(Attempt(True, End.Dropped, lasting=True, link_lost=True, form_locked=True))
    assert nodes.network_failures() == 0
    fail_through_the_network_address(NETWORK_FAILURES_BEFORE_UNITS - 1)
    nodes.on_lasting()
    assert nodes.network_failures() == 0
    fail_through_the_network_address(NETWORK_FAILURES_BEFORE_UNITS - 1)
    attempt(failed(End.Dropped))  # ready, then gone under STABLE_MS
    assert choose().why == Why.NetworkFailing


def test_after_a_unit_attempt_the_network_address_again() -> None:
    lights_for_units_1_to_20()
    network(0, -60)
    node(1, 7, -70)
    node(2, 8, -72)
    fail_through_the_network_address(NETWORK_FAILURES_BEFORE_UNITS)
    o = attempt(failed(End.Failed))
    assert o.cooled
    assert nodes.target().unit == 7
    assert nodes.network_failures() == 0
    assert choose().why == Why.Network
    fail_through_the_network_address(NETWORK_FAILURES_BEFORE_UNITS)
    c = choose()
    assert c.why == Why.NetworkFailing
    assert c.via.unit == 8  # unit 7 cooling down
    nodes.dial(c)
    nodes.on_lasting()
    nodes.after_attempt(Attempt(True, End.Dropped, lasting=True, link_lost=True, form_locked=True), K_NOW)
    assert nodes.cool_left_ms(8, K_NOW) == 0
    assert choose().why == Why.Network


def test_an_unheard_network_address_gives_the_strongest_unit() -> None:
    lights_for_units_1_to_20()
    node(1, 7, -70)
    node(2, 8, -65)
    c = choose()
    assert c.why == Why.NetworkUnheard
    assert c.via.unit == 8
    assert c.network_rssi == 0
    network(0, -60).seen = K_NOW - FRESH_MS - 1
    assert choose().why == Why.NetworkUnheard
    network(0, -60).connectable = False
    assert choose().why == Why.NetworkUnheard
    network(0, -60)
    assert choose().why == Why.Network


# The page beats every rule, and a cool-down, once.
def test_the_page_override_wins() -> None:
    lights_for_units_1_to_20()
    node(1, 7, -90).seen = (K_NOW - 600000) & U32  # stale
    node(2, 8, -60)
    attempt(failed(End.Failed))  # unit 8 cooled
    network(0, -80)
    assert nodes.ask(table, 8)
    c = choose()
    assert c.any
    assert c.why == Why.Asked
    assert c.via.unit == 8
    assert nodes.ask(table, 7)
    assert choose().via.unit == 7
    nodes.dial(choose())
    assert choose().why == Why.Network
    fail_through_the_network_address(NETWORK_FAILURES_BEFORE_UNITS)
    assert nodes.ask(table, -1)
    assert nodes.network_failures() == 0
    c = choose()
    assert c.why == Why.Asked
    assert c.via.unit == -1
    assert not nodes.ask(table, 9)
    node(3, 9, -60).len = 22
    assert not nodes.ask(table, 9)


def test_nothing_heard_gives_nothing() -> None:
    lights_for_units_1_to_20()
    c = choose()
    assert not c.any
    assert c.why == Why.Nothing
    node(1, 21, -50)  # not a light
    assert not choose().any
    network(0, -80).seen = K_NOW - FRESH_MS - 1
    assert not choose().any


# Only units reset the failures: with none usable, waiting for one could last for good.
def test_a_failing_network_address_with_no_usable_unit_is_dialled_again() -> None:
    lights_for_units_1_to_20()
    network(0, -80)
    node(1, 21, -50)  # not a light
    fail_through_the_network_address(NETWORK_FAILURES_BEFORE_UNITS)
    c = choose()
    assert c.why == Why.NoNode
    assert c.via.unit == -1


def test_what_cools() -> None:
    lights_for_units_1_to_20()
    node(1, 7, -60)
    o = attempt(failed(End.Refused))  # 06: the network's refusal
    assert not o.cooled
    o = attempt(Attempt(True, End.Failed))  # a key exchange, form unlocked
    assert not o.cooled
    o = attempt(Attempt(True, End.Failed, link_lost=True))  # the link dropped in it
    assert o.cooled

    lights_for_units_1_to_20()
    assert attempt(Attempt(True, End.Failed, form_locked=True)).cooled

    lights_for_units_1_to_20()
    o = attempt(failed(End.Asked))
    assert not o.cooled
    assert choose().via.unit == 7

    lights_for_units_1_to_20()
    o = attempt(Attempt(True, End.Dropped, link_lost=True, form_locked=True))  # ready, under 30 s
    assert o.cooled
    lights_for_units_1_to_20()
    o = attempt(Attempt(True, End.Dropped, lasting=True, link_lost=True, form_locked=True))
    assert not o.cooled


def test_a_cool_down_ends_across_the_clock_rollover() -> None:
    lights_for_units_1_to_20()
    at = UINT32_MAX - 1000
    node(1, 7, -60).seen = at
    attempt(failed(End.Failed), at)
    assert nodes.cool_left_ms(7, at) == COOL_MS
    table[1].seen = (at + COOL_MS - 1) & U32
    assert nodes.cool_left_ms(7, (at + COOL_MS - 1) & U32) == 1
    assert not nodes.candidate(table[1], (at + COOL_MS - 1) & U32)
    table[1].seen = (at + COOL_MS) & U32
    assert nodes.candidate(table[1], (at + COOL_MS) & U32)


def test_a_full_cool_down_list_gives_up_the_one_ending_first() -> None:
    lights_for_units_1_to_20()
    for u in range(1, 10):
        node(1, u, -60).seen = K_NOW + u
        attempt(failed(End.Failed), K_NOW + u)
    assert nodes.cool_left_ms(1, K_NOW + 9) == 0
    assert nodes.cool_left_ms(2, K_NOW + 9) == COOL_MS - 7
    assert nodes.cool_left_ms(9, K_NOW + 9) == COOL_MS


def test_a_unit_answering_for_another_is_distrusted() -> None:
    lights_for_units_1_to_20()
    node(1, 7, -60)
    nodes.dial(choose())
    assert not nodes.on_node_info(7)
    assert not nodes.distrusted(7)
    assert nodes.on_node_info(12)
    assert nodes.distrusted(7)
    assert not nodes.distrusted(12)
    network(0, -80)
    nodes.dial(choose())
    assert not nodes.on_node_info(12)  # any unit may serve the network address


def test_the_reasons_read_as_the_log_says_them() -> None:
    c = Choice()
    c.why = Why.Network
    assert reason_text(c) == "network address heard"
    c.why = Why.NetworkFailing
    c.nodes = 5
    assert reason_text(c) == "network address failed 3 times in a row; strongest of 5 nodes"
    c.why = Why.NetworkUnheard
    c.nodes = 1
    assert reason_text(c) == "network address not heard; the only usable node"
    c.why = Why.NoNode
    assert reason_text(c) == "network address failed 3 times in a row; no usable node advertisement heard"
    c.why = Why.Asked
    assert reason_text(c) == "asked from the page"
    c.why = Why.Nothing
    assert reason_text(c) == "nothing usable heard"
