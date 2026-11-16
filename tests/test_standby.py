"""The standby session: which unit it goes to, how it is retried, and the main session taking it
over. A fake adapter stands in for the radio; the real two-session behaviour was measured on the
host (docs/radio.md)."""

from __future__ import annotations

from typing import Any

import pytest

from casambi_bridge import mesh
from casambi_bridge.advert_table import AdvSlot
from casambi_bridge.casambi_model import Control, ControlType, FixtureType, Network, Unit
from casambi_bridge.casambi_protocol import MIN_PROTOCOL
from casambi_bridge.connect_policy import NODE_ADVERT_LEN, End, Via
from casambi_bridge.hci import HciError, Link

DIMMER = FixtureType(id=1, model="Dim", state_len=1, control=[Control(ControlType.Dimmer, 0, 8, 255, False)])


class FakeHci:
    """What the standby asks of the adapter, with no radio behind it."""

    def __init__(self, dev: int = 0, opened: bool = True) -> None:
        self.dev = dev
        self.sock: object | None = object() if opened else None
        self.address = f"00:00:5e:00:53:a{dev}"
        self.hci_version, self.manufacturer, self.acl_mtu, self.acl_buffers = 10, 2, 251, 3
        self.opens = 0
        self.fail_open = False
        self.pumps = 0
        self.scanning = False
        self.scans = 0
        self.on_wait: Any = None
        self.on_adv: Any = None
        self.connect_result: tuple[Link | None, int] | None = None  # pending until set
        self.dialled: list[str] = []
        self.cancelled = 0
        self.disconnected: list[int] = []

    def scan_start(self, active: bool, interval: int = 96, window: int = 96) -> None:
        self.scanning = True
        self.scans += 1

    def scan_stop(self) -> None:
        self.scanning = False

    def connect_start(self, address: str, address_type: int, p: Any) -> int:
        self.scanning = False  # as the controller: it stops the scan to initiate
        self.dialled.append(address)
        return 0

    def connect_poll(self) -> tuple[Link | None, int] | None:
        got, self.connect_result = self.connect_result, None
        return got

    def connect_cancel(self) -> None:
        self.cancelled += 1

    def disconnect(self, link: Link, reason: int = 0x13) -> None:
        link.lost = True
        self.disconnected.append(link.handle)

    def read_rssi(self, link: Link) -> int:
        return -70

    def open(self) -> None:
        self.opens += 1
        if self.fail_open:
            raise HciError(f"hci{self.dev}: No such device")
        self.sock = object()

    def close(self) -> None:
        self.sock, self.scanning = None, False

    def pump(self, timeout: float) -> bool:
        self.pumps += 1
        return False


def network() -> Network:
    units = [
        Unit(device_id=i, name=f"L{i}", type=0, reported=True, heard=True, online=True) for i in (20, 43, 39)
    ]
    return Network(id="n", name="t", revision=1, protocol=10, key=b"\x01" * 16, types=[DIMMER], units=units)


def engine() -> mesh._Engine:
    e = mesh._Engine(network(), "00:00:5e:00:53:01")
    e.hci = FakeHci()  # type: ignore[assignment]
    return e


def heard(e: mesh._Engine, unit: int, rssi: int, network: bool = False) -> AdvSlot:
    """A unit's own advertisement (or the network address's), heard twice just now."""
    s = next(s for s in e.adv if not s.used)
    s.used, s.unit, s.rssi, s.samples, s.network, s.connectable = True, unit, rssi, 2, network, True
    s.len, s.protocol, s.seen = NODE_ADVERT_LEN, MIN_PROTOCOL, mesh.millis()
    s.text = f"00:00:5e:00:53:{unit & 0xFF:02x}"
    s.addr = bytes(reversed(bytes.fromhex(s.text.replace(":", ""))))
    return s


def test_the_standby_is_the_strongest_other_unit_never_the_serving_one() -> None:
    e = engine()
    sb = e.standby
    assert sb is not None
    e.s.gateway_unit = 43
    sb.search_from = mesh.millis()
    stale = heard(e, 25, -50)  # heard before this search: it may have stopped advertising since
    stale.seen = (sb.search_from - 1000) & 0xFFFFFFFF
    heard(e, 43, -60)  # serving the main session: one link per unit
    heard(e, -1, -55, network=True)  # its own identity
    heard(e, 39, -82)
    heard(e, 20, -76)
    slot = sb.pick(mesh.millis())
    assert slot is not None and slot.unit == 20
    sb.avoid[20] = mesh.millis()  # its dial failed just now
    slot = sb.pick(mesh.millis())
    assert slot is not None and slot.unit == 39


def test_it_waits_for_the_main_session_then_searches_then_dials(monkeypatch: pytest.MonkeyPatch) -> None:
    e = engine()
    sb = e.standby
    assert sb is not None
    dialled: list[int] = []
    monkeypatch.setattr(sb, "dial", lambda slot: dialled.append(slot.unit))
    e.ready_since = mesh.millis()
    sb.tick()
    assert sb.state == "waiting"  # the main session settles first
    e.ready_since = (mesh.millis() - mesh.STANDBY_AFTER_MS - 1) & 0xFFFFFFFF
    sb.tick()
    assert sb.state == "searching" and e.hci.scanning  # type: ignore[attr-defined]
    sb.tick()
    assert dialled == []  # nothing heard yet
    heard(e, 20, -76)
    sb.tick()
    assert dialled == [20] and not e.hci.scanning  # type: ignore[attr-defined]


def test_a_search_that_hears_nothing_is_tried_again_later() -> None:
    e = engine()
    sb = e.standby
    assert sb is not None
    e.ready_since = (mesh.millis() - mesh.STANDBY_AFTER_MS - 1) & 0xFFFFFFFF
    sb.tick()
    sb.tick()
    sb.search_from = (mesh.millis() - mesh.STANDBY_SEARCH_MS - 1) & 0xFFFFFFFF
    sb.tick()
    assert sb.state == "waiting" and sb.retry_ms == mesh.STANDBY_RETRY_MS[0]
    assert "no other unit heard" in e.stats_copy().standby_last


def test_the_dial_does_not_block_and_gives_up_after_its_window() -> None:
    e = engine()
    sb = e.standby
    assert sb is not None
    e.ready_since = (mesh.millis() - mesh.STANDBY_AFTER_MS - 1) & 0xFFFFFFFF
    sb.tick()  # searching
    heard(e, 20, -76)
    sb.tick()  # dial asked of the controller, and back to the main session
    assert sb.state == "dialling" and e.hci.dialled == ["00:00:5e:00:53:14"]  # type: ignore[attr-defined]
    sb.tick()
    assert sb.state == "dialling"  # still waiting for the unit's next advertisement
    sb.dial_from = (mesh.millis() - mesh.STANDBY_CONNECT_WINDOW_MS - 1) & 0xFFFFFFFF
    sb.tick()
    assert e.hci.cancelled == 1 and sb.state == "waiting" and 20 in sb.avoid  # type: ignore[attr-defined]
    assert "no answer in 45 s" in e.stats_copy().standby_last


def test_a_unit_is_avoided_after_two_failures_or_one_silence() -> None:
    e = engine()
    sb = e.standby
    assert sb is not None
    slot = heard(e, 20, -76)
    sb.dial(slot)
    e.hci.connect_result = (None, 0x3E)  # type: ignore[attr-defined]  # never established: by chance
    sb.tick()
    assert sb.state == "waiting" and 20 not in sb.avoid and sb.e is None
    s = e.stats_copy()
    assert s.standby_dials == 1 and s.standby_failures == 1 and "unit 20" in s.standby_last
    assert s.failures == 0  # the main session's count and fault ring are not the standby's
    sb.dial(slot)
    e.hci.connect_result = (None, 0x3E)  # type: ignore[attr-defined]
    sb.tick()
    assert 20 in sb.avoid  # twice in a row


def test_the_main_session_takes_over_the_standby_s_link() -> None:
    e = engine()
    sb = e.standby
    assert sb is not None
    old = Link(0x40, "00:00:5e:00:53:2b", 30, 0, 400)
    old.lost, old.reason = True, 0x08
    e.link = old
    e.key, e.out_counter, e.ready_since, e.ready_flag = b"old", 9, mesh.millis(), True
    e.s.gateway_unit = 43
    c = mesh._Engine(e.net, e.address, role="standby ")
    c.link = Link(0x41, "00:00:5e:00:53:14", 30, 0, 400, mtu=158)
    c.key, c.nonce, c.vh, c.cccd, c.out_counter, c.in_counter = b"new", b"n" * 16, 9, 10, 2, 77
    c.ready_since = mesh.millis()
    c.s.gateway_unit, c.s.mtu, c.s.auth_proof = 20, 158, 1
    sb.e, sb.via, sb.state = c, Via(bytes(6), 1, 20), "up"
    e.s.standby_rssi = -71
    e.promote(End.Dropped)
    assert e.link is c.link and e.key == b"new" and e.in_counter == 77 and e.cccd == 10
    s = e.stats_copy()
    assert s.gateway_unit == 20 and s.mtu == 158 and s.auth_proof == 1 and s.link_rssi == -71
    assert s.via_unit == 20 and s.via_reason == "the standby took over"
    assert s.promotions == 1 and s.drops == 1 and s.drops_timeout == 1
    assert e.ready_flag and e.nodes.target().unit == 20
    assert sb.e is None and sb.state == "waiting" and sb.retry_ms == 0  # the next standby, soon


def test_an_asked_failover_hangs_up_the_main_link_and_counts_no_drop() -> None:
    e = engine()
    sb = e.standby
    assert sb is not None
    e.link = Link(0x40, "00:00:5e:00:53:2b", 30, 0, 400)
    c = mesh._Engine(e.net, e.address, role="standby ")
    c.link = Link(0x41, "00:00:5e:00:53:14", 30, 0, 400)
    c.ready_since = mesh.millis()
    sb.e, sb.state = c, "up"
    e.promote(End.Asked)
    assert e.hci.disconnected == [0x40]  # type: ignore[attr-defined]
    s = e.stats_copy()
    assert s.promotions == 1 and s.drops == 0


def test_ending_the_main_session_cancels_a_pending_dial() -> None:
    e = engine()
    sb = e.standby
    assert sb is not None
    sb.dial(heard(e, 20, -76))
    e.hang_up()
    assert e.hci.cancelled == 1 and sb.state == "off"  # type: ignore[attr-defined]


def test_turning_it_off_ends_it() -> None:
    e = engine()
    sb = e.standby
    assert sb is not None
    c = mesh._Engine(e.net, e.address, role="standby ")
    c.hci = e.hci
    c.link = Link(0x41, "00:00:5e:00:53:14", 30, 0, 400)
    sb.e, sb.state = c, "up"
    e.standby_on = False
    sb.tick()
    assert sb.state == "off" and sb.e is None and e.hci.disconnected == [0x41]  # type: ignore[attr-defined]


def test_failover_needs_a_standby(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mesh, "_e", None)
    assert mesh.failover() == "no network loaded yet"
    e = engine()
    monkeypatch.setattr(mesh, "_e", e)
    assert mesh.failover() == "no standby session is up"
    assert not e.failover_flag.is_set()


def test_a_survey_takes_the_scan_from_a_search() -> None:
    e = engine()
    sb = e.standby
    assert sb is not None
    e.ready_since = (mesh.millis() - mesh.STANDBY_AFTER_MS - 1) & 0xFFFFFFFF
    sb.tick()
    assert sb.state == "searching"
    sb.yield_scan()
    assert sb.state == "waiting" and not e.hci.scanning  # type: ignore[attr-defined]
    e.surveying = True
    sb.tick()
    assert sb.state == "waiting"  # not while the survey runs
    e.surveying = False
    sb.tick()
    assert sb.state == "searching"


def test_close_ends_off_even_when_the_adapter_fails() -> None:
    e = engine()
    sb = e.standby
    assert sb is not None
    sb.dial(heard(e, 20, -76))

    def broken() -> None:
        raise HciError("gone")

    e.hci.connect_cancel = broken  # type: ignore[attr-defined]
    with pytest.raises(HciError):
        sb.close("the main session ended")
    assert sb.state == "off"


def standby_setup(monkeypatch: pytest.MonkeyPatch, gateway: int, refresh: bool = False) -> mesh._Engine:
    """The setup's protocol steps stubbed: what linked() does around them is under test."""

    def linked(self: mesh._Engine, link: Link) -> None:
        self.link = link

    def handshake(self: mesh._Engine) -> End:
        self.s.gateway_unit = gateway
        self.refresh = refresh
        return End.Failed  # handshake's "no verdict yet": it went on

    monkeypatch.setattr(mesh._Engine, "linked", linked)
    monkeypatch.setattr(mesh._Engine, "handshake", handshake)
    monkeypatch.setattr(mesh._Engine, "settle", lambda self: None)
    e = engine()
    e.s.gateway_unit = 43
    e.link = Link(0x40, "00:00:5e:00:53:2b", 30, 0, 400)
    return e


def test_a_linked_standby_shares_the_main_session_s_state(monkeypatch: pytest.MonkeyPatch) -> None:
    e = standby_setup(monkeypatch, 20, refresh=True)
    sb = e.standby
    assert sb is not None
    sb.dial(heard(e, 20, -76))
    e.hci.connect_result = (Link(0x41, "00:00:5e:00:53:14", 30, 0, 400), 0)  # type: ignore[attr-defined]
    sb.tick()
    assert sb.state == "up" and sb.e is not None
    c = sb.e
    assert c.copies is e.copies and c.confirm is e.confirm and c.policy is e.policy
    assert c.pause_flag is e.pause_flag and c.reconnect_flag is e.reconnect_flag
    assert e.hci.on_wait == e.beat  # type: ignore[attr-defined]  # restored after the setup
    assert e.refresh  # its refusal asks the cloud, as the main's would
    assert e.stats_copy().standby_unit == 20


def test_a_link_answering_for_the_serving_unit_is_no_standby(monkeypatch: pytest.MonkeyPatch) -> None:
    e = standby_setup(monkeypatch, 43)
    sb = e.standby
    assert sb is not None
    sb.dial(heard(e, 20, -76))
    e.hci.connect_result = (Link(0x41, "00:00:5e:00:53:14", 30, 0, 400), 0)  # type: ignore[attr-defined]
    sb.tick()
    assert sb.state == "waiting" and sb.e is None
    assert "serving the main session" in e.stats_copy().standby_last


def test_the_setup_gives_way_when_the_main_link_drops(monkeypatch: pytest.MonkeyPatch) -> None:
    e = standby_setup(monkeypatch, 20)
    sb = e.standby
    assert sb is not None

    def settle(self: mesh._Engine) -> None:
        assert e.link is not None
        e.link.lost = True
        sb.keep_main()  # as the setup's waits call it

    monkeypatch.setattr(mesh._Engine, "settle", settle)
    sb.dial(heard(e, 20, -76))
    e.hci.connect_result = (Link(0x41, "00:00:5e:00:53:14", 30, 0, 400), 0)  # type: ignore[attr-defined]
    sb.tick()
    assert sb.state == "waiting" and 20 not in sb.avoid and 20 not in sb.fails  # not the unit's fault
    assert "the main link dropped" in e.stats_copy().standby_last
    assert e.stats_copy().standby_failures == 0


# --- a second adapter --------------------------------------------------------------------------


def with_second_adapter() -> tuple[mesh._Engine, FakeHci]:
    e = engine()
    assert e.standby is not None
    second = FakeHci(dev=1, opened=False)
    e.standby.spare = second  # type: ignore[assignment]
    e.ready_since = (mesh.millis() - mesh.STANDBY_AFTER_MS - 1) & 0xFFFFFFFF
    return e, second


def test_with_a_second_adapter_the_standby_searches_and_dials_on_it() -> None:
    e, second = with_second_adapter()
    sb = e.standby
    assert sb is not None
    sb.tick()
    assert sb.state == "searching" and second.opens == 1 and second.scanning
    assert not e.hci.scanning  # type: ignore[attr-defined]  # the main adapter carries the session alone
    heard(e, 20, -76)  # heard on either adapter, into the one table
    sb.tick()
    assert second.dialled == ["00:00:5e:00:53:14"] and e.hci.dialled == []  # type: ignore[attr-defined]
    assert second.pumps > 0  # read between the main session's passes
    assert e.stats_copy().standby_dev == 1
    assert mesh.Adapter(1, second.address, 10, 2, 251, 3, 0) == e.adapter_of(1)


def test_a_second_adapter_that_will_not_open_leaves_the_standby_on_the_main_one() -> None:
    e, second = with_second_adapter()
    sb = e.standby
    assert sb is not None
    second.fail_open = True
    sb.tick()
    assert sb.state == "searching" and e.hci.scanning and second.sock is None  # type: ignore[attr-defined]
    assert e.stats_copy().standby_dev == 0 and e.adapter_of(1).hci_errors == 1


def test_a_failing_second_adapter_ends_the_standby_never_the_main_session() -> None:
    e, second = with_second_adapter()
    sb = e.standby
    assert sb is not None
    sb.tick()
    heard(e, 20, -76)
    sb.tick()
    assert sb.state == "dialling"

    def gone() -> None:
        raise HciError("read from hci1: No such device")

    second.connect_poll = gone  # type: ignore[assignment,method-assign]
    sb.tick()  # does not raise: the main session carries on
    assert sb.state == "waiting" and second.sock is None and e.adapter_of(1).hci_errors == 1
    assert "second adapter" in e.stats_copy().standby_last
    sb.retry_from = (mesh.millis() - mesh.STANDBY_RETRY_MS[-1] - 1) & 0xFFFFFFFF
    sb.tick()  # too soon to reopen it: the next standby shares the main adapter
    assert sb.state == "searching" and e.hci.scanning and second.opens == 1  # type: ignore[attr-defined]


def test_a_takeover_from_the_second_adapter_swaps_the_adapters() -> None:
    e, second = with_second_adapter()
    sb = e.standby
    assert sb is not None
    first = e.hci
    sb.tick()  # searching on the second adapter, now open
    heard(e, 20, -76)
    sb.tick()
    e.link = Link(0x40, "00:00:5e:00:53:2b", 30, 0, 400)
    e.link.lost, e.link.reason = True, 0x08
    c = mesh._Engine(e.net, e.address, role="standby ")
    c.hci = second  # type: ignore[assignment]
    c.link = Link(0x41, "00:00:5e:00:53:14", 30, 0, 400)
    c.ready_since = mesh.millis()
    sb.e, sb.via, sb.state = c, Via(bytes(6), 1, 20), "up"
    e.promote(End.Dropped)
    assert e.hci is second and sb.spare is first and e.link is c.link
    e.ready_since = (mesh.millis() - mesh.STANDBY_AFTER_MS - 1) & 0xFFFFFFFF
    sb.tick()  # the next standby goes on the adapter the main session left
    assert sb.state == "searching" and first.scanning and not second.scanning  # type: ignore[attr-defined]
    assert e.stats_copy().standby_dev == 0


def test_a_main_adapter_that_will_not_open_hands_the_session_the_second_one() -> None:
    e, second = with_second_adapter()
    sb = e.standby
    assert sb is not None
    first = e.hci
    first.close()
    first.fail_open = True  # type: ignore[attr-defined]
    assert not e.open_adapter() and e.take_spare()
    assert e.hci is second and second.sock is not None and sb.spare is first
    assert e.adapter_of(0).hci_errors == 1
    sb.tick()  # too soon to try the failed one again: the next standby shares the session's adapter
    assert sb.state == "searching" and second.scanning and first.opens == 1  # type: ignore[attr-defined]


def test_with_both_adapters_gone_the_main_session_backs_off() -> None:
    e, second = with_second_adapter()
    e.hci.close()
    e.hci.fail_open = True  # type: ignore[attr-defined]
    second.fail_open = True
    assert not e.open_adapter() and not e.take_spare()
    assert second.opens == 1


def test_with_one_adapter_there_is_none_to_take() -> None:
    assert not engine().take_spare()


def test_a_setup_on_the_second_adapter_keeps_reading_the_main_one(monkeypatch: pytest.MonkeyPatch) -> None:
    e = standby_setup(monkeypatch, 20)
    sb = e.standby
    assert sb is not None
    second = FakeHci(dev=1, opened=False)
    sb.spare = second  # type: ignore[assignment]
    monkeypatch.setattr(mesh._Engine, "settle", lambda self: sb.keep_main())  # as the setup's waits do
    e.ready_since = (mesh.millis() - mesh.STANDBY_AFTER_MS - 1) & 0xFFFFFFFF
    sb.tick()
    heard(e, 20, -76)
    sb.tick()
    second.connect_result = (Link(0x41, "00:00:5e:00:53:14", 30, 0, 400), 0)
    sb.tick()
    assert sb.state == "up" and sb.e is not None and sb.e.hci is second
    assert e.hci.pumps > 0  # type: ignore[attr-defined]
    assert second.on_wait == e.beat  # restored after the setup
    assert e.hci.on_wait is None  # type: ignore[attr-defined]  # the main adapter's left alone


def test_the_main_adapter_failing_during_a_setup_on_the_second_ends_the_main_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    e = standby_setup(monkeypatch, 20)
    sb = e.standby
    assert sb is not None
    second = FakeHci(dev=1, opened=False)
    sb.spare = second  # type: ignore[assignment]
    monkeypatch.setattr(mesh._Engine, "settle", lambda self: sb.keep_main())
    e.ready_since = (mesh.millis() - mesh.STANDBY_AFTER_MS - 1) & 0xFFFFFFFF
    sb.tick()
    heard(e, 20, -76)
    sb.tick()

    def gone(timeout: float) -> bool:
        raise HciError("read from hci0: No such device")

    e.hci.pump = gone  # type: ignore[method-assign]
    second.connect_result = (Link(0x41, "00:00:5e:00:53:14", 30, 0, 400), 0)
    with pytest.raises(HciError, match="hci0"):
        sb.tick()  # raised for the main session's own handling
    assert sb.state == "waiting" and sb.e is None and e.adapter_of(1).hci_errors == 0
