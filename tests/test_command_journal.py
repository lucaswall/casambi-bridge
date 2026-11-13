"""Each command's ticket followed to its end, for the agent API's GET /api/commands."""

from __future__ import annotations

from casambi_bridge.casambi_model import LightCommand
from casambi_bridge.command_journal import (
    JOURNAL_ENTRIES,
    CommandJournal,
    JournalEntry,
    Outcome,
    is_final,
    outcome_name,
)
from casambi_bridge.command_queue import Command


def light(ticket: int, id: int, on: bool) -> Command:
    c = Command(Command.Kind.Light, id, -1, LightCommand(on=on, brightness=-1), 0)
    c.ticket = ticket
    return c


def group(ticket: int, id: int) -> Command:
    c = Command(Command.Kind.Group, id, -1, LightCommand(on=True, brightness=128), 0)
    c.ticket = ticket
    return c


def entry(j: CommandJournal, ticket: int) -> JournalEntry:
    e = j.find(ticket)
    assert e is not None
    return e


def test_a_new_ticket_is_held_with_what_it_asked() -> None:
    j = CommandJournal()
    j.received(group(7, 3), 1000)
    e = j.find(7)
    assert e is not None
    assert e.outcome == Outcome.Held
    assert e.kind == Command.Kind.Group
    assert e.id == 3
    assert e.on
    assert e.brightness == 128
    assert e.at_ms == 1000
    assert e.done_ms == 0


def test_a_written_light_awaits_then_confirms_with_its_latency() -> None:
    j = CommandJournal()
    j.received(light(1, 4, True), 100)
    j.sent(1, 200, 1, 1)
    assert entry(j, 1).outcome == Outcome.Awaiting
    assert entry(j, 1).sent_ms == 200
    j.confirmed(1, 260, 60)
    e = entry(j, 1)
    assert e.outcome == Outcome.Confirmed
    assert e.latency_ms == 60
    assert e.reached == 1
    assert e.done_ms == 260


def test_nothing_to_track_is_final_as_sent() -> None:
    j = CommandJournal()
    c = Command(Command.Kind.Scene, 2, -1, LightCommand(on=True, brightness=-1), 0)
    c.ticket = 5
    j.received(c, 0)
    j.sent(5, 10, 0, 0)
    assert entry(j, 5).outcome == Outcome.Sent
    assert entry(j, 5).done_ms != 0


def test_every_unit_already_there_is_final_as_already() -> None:
    j = CommandJournal()
    j.received(light(2, 4, False), 0)
    j.sent(2, 10, 1, 0)
    assert entry(j, 2).outcome == Outcome.Already
    assert entry(j, 2).reached == 1


# A late event must not overwrite what an agent may already have read as the end.
def test_the_first_final_outcome_stands() -> None:
    j = CommandJournal()
    j.received(light(3, 4, True), 0)
    j.sent(3, 10, 1, 1)
    j.finish(3, Outcome.Unconfirmed, 2010)
    j.confirmed(3, 2050, 2040)
    j.finish(3, Outcome.Replaced, 2100)
    assert entry(j, 3).outcome == Outcome.Unconfirmed
    assert entry(j, 3).done_ms == 2010
    assert entry(j, 3).latency_ms == 0


def test_a_failed_write_stays_held_and_is_counted() -> None:
    j = CommandJournal()
    j.received(light(4, 4, True), 0)
    j.write_failed(4)
    assert entry(j, 4).outcome == Outcome.Held
    assert entry(j, 4).failed_writes == 1
    j.sent(4, 500, 1, 1)
    assert entry(j, 4).writes == 1
    assert entry(j, 4).sent_ms == 500


def test_a_group_with_misses_is_partial_with_its_children() -> None:
    j = CommandJournal()
    j.received(group(9, 1), 0)
    j.sent(9, 10, 5, 5)
    j.add_children(9, 2)
    j.group_done(9, 2010, 3, 0, False)
    e = entry(j, 9)
    assert e.outcome == Outcome.Partial
    assert e.tracked == 5
    assert e.reached == 3
    assert e.children == 2


def test_a_group_every_member_reached_is_confirmed() -> None:
    j = CommandJournal()
    j.received(group(9, 1), 0)
    j.sent(9, 10, 2, 2)
    j.group_done(9, 2010, 2, 0, False)
    assert entry(j, 9).outcome == Outcome.Confirmed


def test_a_group_cut_by_the_session_end_says_so() -> None:
    j = CommandJournal()
    j.received(group(9, 1), 0)
    j.sent(9, 10, 4, 4)
    j.group_done(9, 900, 1, 0, True)
    j.add_children(9, 3)  # its members are held for the next session after it ended
    assert entry(j, 9).outcome == Outcome.SessionEnded
    assert entry(j, 9).children == 3


def test_a_member_command_names_its_group() -> None:
    j = CommandJournal()
    c = light(12, 4, True)
    c.parent = 9
    c.source = Command.Source.Fallback
    j.received(c, 0)
    assert entry(j, 12).parent == 9
    assert entry(j, 12).source == Command.Source.Fallback


# Members a newer command took over are not counted as reached, and a group they account for is
# replaced, not confirmed.
def test_a_group_whose_misses_went_to_newer_commands_is_replaced() -> None:
    j = CommandJournal()
    j.received(group(9, 1), 0)
    j.sent(9, 10, 3, 3)
    j.group_done(9, 2010, 1, 2, False)
    assert entry(j, 9).outcome == Outcome.Replaced
    assert entry(j, 9).reached == 1
    j.received(group(10, 1), 0)
    j.sent(10, 10, 3, 3)
    j.group_done(10, 2010, 1, 1, False)  # one replaced, one missed
    assert entry(j, 10).outcome == Outcome.Partial


def test_replaced_records_what_was_reached() -> None:
    j = CommandJournal()
    j.received(group(9, 1), 0)
    j.sent(9, 10, 2, 1)
    j.replaced(9, 300, 1)
    assert entry(j, 9).outcome == Outcome.Replaced
    assert entry(j, 9).reached == 1


def from_(ticket: int, source: Command.Source) -> Command:
    c = light(ticket, 1, True)
    c.source = source
    return c


# Home Assistant's finished commands go first: an agent's ticket outlives them.
def test_an_api_ticket_outlives_finished_commands_from_elsewhere() -> None:
    j = CommandJournal()
    j.received(from_(1, Command.Source.Web), 0)
    for t in range(2, JOURNAL_ENTRIES + 1):
        j.received(from_(t, Command.Source.Mqtt), t)
        j.finish(t, Outcome.Sent, t)
    j.received(from_(JOURNAL_ENTRIES + 1, Command.Source.Mqtt), 99)
    assert j.find(1) is not None
    assert j.find(2) is None
    assert j.find(3) is not None


# An All command's members, one per light, cannot push the All command out.
def test_a_groups_members_never_push_out_the_group() -> None:
    j = CommandJournal()
    j.received(group(1, 0), 0)
    j.finish(1, Outcome.Partial, 10)
    for t in range(2, JOURNAL_ENTRIES + 11):
        c = from_(t, Command.Source.Fallback)
        c.parent = 1
        j.received(c, t)
    assert j.find(1) is not None
    assert j.count() == JOURNAL_ENTRIES


def test_the_oldest_entry_makes_room_and_is_forgotten() -> None:
    j = CommandJournal()
    for t in range(1, JOURNAL_ENTRIES + 4):
        j.received(light(t, 1, True), t)
    assert j.count() == JOURNAL_ENTRIES
    assert j.find(1) is None
    assert j.find(3) is None
    assert j.find(4) is not None
    assert j.at(0).ticket == 4
    assert j.at(JOURNAL_ENTRIES - 1).ticket == JOURNAL_ENTRIES + 3
    j.sent(1, 99, 1, 1)  # an event for an evicted ticket changes nothing
    assert j.find(1) is None


def test_ticket_zero_is_never_found() -> None:
    j = CommandJournal()
    j.received(light(0, 1, True), 0)
    assert j.find(0) is None


def test_every_outcome_has_a_name() -> None:
    for o in range(Outcome.Refused + 1):
        assert outcome_name(Outcome(o)) != "unknown"
    assert not is_final(Outcome.Held)
    assert not is_final(Outcome.Awaiting)
    assert is_final(Outcome.Confirmed)
    assert is_final(Outcome.Refused)
