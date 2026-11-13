"""Light commands checked against the target's next matching state report."""

from __future__ import annotations

from casambi_bridge.casambi_model import (
    MAX_UNITS,
    Control,
    ControlType,
    Expect,
    FixtureType,
    LightCommand,
    Unit,
)
from casambi_bridge.command_queue import Command
from casambi_bridge.confirm import (
    CONFIRM_SLOTS,
    Confirmations,
    Sent,
    Settled,
    Track,
    fallback_members,
    track,
)

ON = Expect(Expect.Kind.On)
OFF = Expect(Expect.Kind.Off)


def light(id: int, on: bool) -> Command:
    return Command(Command.Kind.Light, id, -1, LightCommand(on=on, brightness=-1), 0)


def group(id: int, seq: int) -> Command:
    return Command(Command.Kind.Group, id, -1, LightCommand(on=False, brightness=-1), 0, seq)


def bit(i: int) -> int:
    return 1 << i


def none(_: Sent) -> None:
    pass


def report(c: Confirmations, index: int, at: int, shows: Expect.Kind) -> int:
    """A report whose unit now shows `shows`."""
    return c.on_report(index, at, lambda e: e.kind == shows)


def test_a_matching_report_confirms_with_its_latency() -> None:
    c = Confirmations()
    c.on_sent(bit(3), 0, 1000, ON, light(4, True), none)
    assert report(c, 3, 1120, Expect.Kind.On) == 120
    assert c.count() == 0
    assert c.counts().confirmed == 1
    assert c.counts().last_latency_ms == 120
    assert c.counts().max_latency_ms == 120


def test_a_report_stamped_before_the_send_is_ignored() -> None:
    c = Confirmations()
    c.on_sent(bit(3), bit(5), 1000, ON, light(4, True), none)
    assert report(c, 3, 999, Expect.Kind.On) == -1
    assert report(c, 3, 1000, Expect.Kind.On) == -1
    report(c, 5, 1000, Expect.Kind.On)
    assert c.count() == 1
    assert c.counts().confirmed == 0
    assert c.counts().noop_reported == 0


def test_a_report_of_another_state_leaves_the_entry() -> None:
    c = Confirmations()
    c.on_sent(bit(3), 0, 1000, OFF, light(4, False), none)
    assert report(c, 3, 1050, Expect.Kind.On) == -1
    assert report(c, 4, 1060, Expect.Kind.Off) == -1  # another unit
    assert c.count() == 1
    assert c.awaited(3)
    assert not c.awaited(4)
    assert report(c, 3, 1300, Expect.Kind.Off) == 300


def test_a_noop_clears_on_any_report() -> None:
    c = Confirmations()
    c.on_sent(0, bit(7), 1000, ON, light(8, True), none)
    assert not c.awaited(7)
    assert report(c, 7, 1040, Expect.Kind.Off) == -1
    assert c.count() == 0
    assert c.counts().noop_reported == 1
    assert c.counts().confirmed == 0


def test_expiry_hands_over_what_is_left() -> None:
    c = Confirmations()
    c.on_sent(bit(3), 0, 1000, ON, light(4, True), none)
    c.on_sent(0, bit(5), 1100, ON, light(6, True), none)
    gone: list[Sent] = []
    c.expire(2999, gone.append)
    assert len(gone) == 0
    c.expire(3000, gone.append)
    assert len(gone) == 1
    assert gone[0].expect == bit(3)
    assert gone[0].cmd.id == 4
    assert c.count() == 1
    assert c.counts().unconfirmed == 1
    c.expire(3100, gone.append)
    assert len(gone) == 2
    assert gone[1].noop == bit(5)
    assert c.counts().noop_silent == 1
    assert c.count() == 0


def test_ages_survive_the_clock_rollover() -> None:
    c = Confirmations()
    sent = 0xFFFFFF00
    c.on_sent(bit(1), 0, sent, ON, light(2, True), none)
    expired: list[Sent] = []
    c.expire((sent + 1999) & 0xFFFFFFFF, expired.append)
    assert len(expired) == 0
    assert report(c, 1, (sent + 0x180) & 0xFFFFFFFF, Expect.Kind.On) == 0x180  # past zero
    c.on_sent(bit(1), 0, sent, ON, light(2, True), none)
    c.expire((sent + 2000) & 0xFFFFFFFF, expired.append)
    assert len(expired) == 1


# Handed over, not lost: its unit's local echo must not pass for a report once nothing awaits it.
def test_a_ninth_entry_hands_over_the_oldest() -> None:
    c = Confirmations()
    gone: list[Sent] = []
    for i in range(9):
        c.on_sent(bit(i), 0, 1000 + i, ON, light(i + 1, True), gone.append)
    assert c.count() == CONFIRM_SLOTS
    assert c.counts().dropped == 1
    assert len(gone) == 1
    assert gone[0].expect == bit(0)
    assert not c.awaited(0)
    assert c.awaited(8)


def test_a_newer_command_replaces_the_older_expectation() -> None:
    c = Confirmations()
    c.on_sent(bit(3), 0, 1000, ON, light(4, True), none)
    c.on_sent(bit(3), 0, 1030, OFF, light(4, False), none)
    assert c.count() == 1
    assert report(c, 3, 1100, Expect.Kind.Off) == 70
    assert c.counts().confirmed == 1
    expired: list[Sent] = []
    c.expire(5000, expired.append)
    assert len(expired) == 0
    assert c.counts().unconfirmed == 0


# A group entry carries the fallback for its members: never pushed out unseen.
def test_a_full_table_drops_a_single_unit_entry_before_any_group() -> None:
    c = Confirmations()
    c.on_sent(bit(0), 0, 1000, OFF, group(1, 1), none)
    for i in range(1, CONFIRM_SLOTS):
        c.on_sent(bit(i), 0, 1000 + i, ON, light(i, True), none)
    gone: list[Sent] = []
    c.on_sent(bit(9), 0, 1100, ON, light(9, True), gone.append)
    assert c.count() == CONFIRM_SLOTS
    assert c.counts().dropped == 1
    assert len(gone) == 1
    assert gone[0].cmd.kind == Command.Kind.Light
    assert gone[0].expect == bit(1)
    assert c.awaited(0)
    assert not c.awaited(1)
    assert c.awaited(9)


def test_a_table_of_groups_expires_its_oldest_at_once() -> None:
    c = Confirmations()
    for i in range(CONFIRM_SLOTS):
        c.on_sent(bit(i), 0, 1000 + i, OFF, group(i + 1, i + 1), none)
    early: list[Sent] = []
    c.on_sent(bit(9), 0, 1100, ON, light(9, True), early.append)
    assert len(early) == 1
    assert early[0].cmd.id == 1
    assert early[0].expect == bit(0)
    assert c.count() == CONFIRM_SLOTS
    assert c.counts().dropped == 0
    assert c.counts().unconfirmed == 1


# Group entries carry their members' fallback; a unit entry, an echo nothing confirmed.
def test_a_session_end_hands_over_every_entry() -> None:
    c = Confirmations()
    c.on_sent(bit(3), 0, 1000, ON, light(4, True), none)
    c.on_sent(bit(5), bit(6), 1000, OFF, group(2, 9), none)
    gone: list[Sent] = []
    c.end_session(gone.append)
    assert c.count() == 0
    assert len(gone) == 2
    assert gone[0].cmd.kind == Command.Kind.Light
    assert gone[0].expect == bit(3)
    assert gone[1].cmd.kind == Command.Kind.Group
    assert gone[1].expect == bit(5)
    assert gone[1].tracked == 2
    assert c.counts().unconfirmed == 1
    expired: list[Sent] = []
    c.expire(9000, expired.append)
    assert len(expired) == 0


# touch[i]: the seq of the last command taken that names units[i], alone or in a group.
def test_the_fallback_leaves_members_to_newer_commands_and_scenes() -> None:
    touch = [0] * MAX_UNITS
    touch[0] = 5
    touch[1] = 7  # a newer command for unit index 1
    touch[2] = 5
    left = bit(0) | bit(1) | bit(2)
    assert fallback_members(left, 5, touch, 3) == bit(0) | bit(2)
    assert fallback_members(left, 5, touch, 6) == 0  # a scene taken since
    assert fallback_members(bit(2), 5, touch, 5) == bit(2)


def dimmer() -> FixtureType:
    return FixtureType(state_len=1, control=[Control(ControlType.Dimmer, 0, 8, 255, False)])


def heard_unit(level: int, online: bool = True) -> Unit:
    u = Unit()
    u.reported = u.heard = True
    u.online = online
    u.on = level != 0
    u.raw[0] = level
    return u


def test_what_is_tracked_and_how() -> None:
    t = dimmer()
    assert track(heard_unit(0x80, False), t, ON, False) == Track.None_
    assert track(heard_unit(0x80), t, ON, False) == Track.Noop
    assert track(heard_unit(0x00), t, ON, False) == Track.Expect
    assert track(heard_unit(0x80), t, ON, True) == Track.Expect  # its state may be an echo
    u = heard_unit(0x80)
    u.unconfirmed = True
    assert track(u, t, ON, False) == Track.Expect
    echoed = Unit()  # a sent state applied locally, never reported: offline or not is unknown
    echoed.reported = True
    echoed.on = True
    echoed.raw[0] = 0x80
    assert track(echoed, t, ON, False) == Track.Expect


# What the agent API's command journal is told: a command whose units all reported, and one a newer
# command took over.
g_settled: list[tuple[Settled, int]] = []


def note_settled(_: Sent, how: Settled, latency: int) -> None:
    g_settled.append((how, latency))


def test_the_observer_hears_a_confirmation_with_its_latency() -> None:
    g_settled.clear()
    c = Confirmations()
    c.observe(note_settled)
    c.on_sent(bit(3), 0, 1000, ON, light(4, True), none)
    report(c, 3, 1075, Expect.Kind.On)
    assert len(g_settled) == 1
    assert g_settled[0][0] == Settled.Confirmed
    assert g_settled[0][1] == 75


def test_the_observer_hears_an_entry_a_newer_command_took_over() -> None:
    g_settled.clear()
    c = Confirmations()
    c.observe(note_settled)
    c.on_sent(bit(3), 0, 1000, ON, light(4, True), none)
    c.on_sent(bit(3), 0, 1100, OFF, light(4, False), none)
    assert len(g_settled) == 1
    assert g_settled[0][0] == Settled.Replaced
    assert c.count() == 1


# A group with an already-on member; a newer command takes the one it awaited. The entry still
# watches the already-on member, but nothing left can confirm it.
def test_a_group_whose_awaited_member_is_taken_over_is_replaced_at_once() -> None:
    g_settled.clear()
    c = Confirmations()
    c.observe(note_settled)
    c.on_sent(bit(1), bit(2), 1000, ON, group(1, 5), none)
    c.on_sent(bit(1), 0, 1100, OFF, light(1, False), none)
    assert len(g_settled) == 1
    assert g_settled[0][0] == Settled.Replaced
    report(c, 2, 1200, Expect.Kind.On)  # the already-on member reports: no second word
    assert len(g_settled) == 1


# Some members taken over, the rest reporting: replaced, and not counted as confirmed.
def test_a_group_partly_taken_over_then_reported_is_replaced() -> None:
    g_settled.clear()
    c = Confirmations()
    c.observe(note_settled)
    c.on_sent(bit(1) | bit(2), 0, 1000, ON, group(1, 5), none)
    c.on_sent(bit(1), 0, 1100, OFF, light(1, False), none)
    assert len(g_settled) == 0
    report(c, 2, 1150, Expect.Kind.On)
    assert len(g_settled) == 1
    assert g_settled[0][0] == Settled.Replaced
    assert c.counts().confirmed == 0


def test_a_partial_report_tells_the_observer_nothing() -> None:
    g_settled.clear()
    c = Confirmations()
    c.observe(note_settled)
    c.on_sent(bit(1) | bit(2), 0, 1000, ON, group(1, 5), none)
    report(c, 1, 1050, Expect.Kind.On)
    assert len(g_settled) == 0
    report(c, 2, 1090, Expect.Kind.On)
    assert len(g_settled) == 1
    assert g_settled[0][1] == 90
