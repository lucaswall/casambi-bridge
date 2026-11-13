"""Commands held across a link drop: short-lived, latest per light, never unbounded."""

from __future__ import annotations

from casambi_bridge.casambi_model import LightCommand
from casambi_bridge.command_queue import (
    PENDING_COMMANDS,
    PENDING_MAX_AGE_MS,
    Command,
    Gone,
    PendingCommands,
)

Kind = Command.Kind


def light(id: int, ch: int, on: bool, at: int) -> Command:
    return Command(Kind.Light, id, ch, LightCommand(on=on, brightness=-1), at)


def scene(id: int, at: int) -> Command:
    return Command(Kind.Scene, id, -1, LightCommand(on=True, brightness=-1), at)


def group(id: int, on: bool, at: int) -> Command:
    return Command(Kind.Group, id, -1, LightCommand(on=on, brightness=-1), at)


def all_(on: bool, at: int) -> Command:
    return Command(Kind.All, 0, -1, LightCommand(on=on, brightness=-1), at)


def push(q: PendingCommands, c: Command) -> int:
    """A command that covers no unit's waiting commands."""
    return q.push(c, lambda _: False)


def unit_1_or_2(id: int) -> bool:
    return id in (1, 2)


def pop(q: PendingCommands, now: int, back: int) -> Command:
    c = q.pop(now, back)
    assert c is not None
    return c


def test_arrival_order_is_kept() -> None:
    q = PendingCommands()
    push(q, light(1, -1, True, 100))
    push(q, scene(11, 110))
    push(q, light(2, -1, False, 120))
    assert pop(q, 200, 200).id == 1
    assert pop(q, 200, 200).kind == Kind.Scene
    assert pop(q, 200, 200).id == 2
    assert q.pop(200, 200) is None


def test_the_latest_command_per_light_replaces_the_earlier() -> None:
    q = PendingCommands()
    push(q, light(1, -1, True, 100))
    push(q, light(1, 0, True, 105))  # a channel is a different light
    push(q, light(1, -1, False, 110))
    assert q.count() == 2
    assert pop(q, 200, 200).channel == 0
    assert not pop(q, 200, 200).light.on


def test_repeated_scenes_are_all_kept() -> None:
    q = PendingCommands()
    push(q, scene(11, 100))
    push(q, scene(11, 101))
    assert q.count() == 2


# It would override them when it runs, after a wave of writes it makes needless.
def test_a_group_command_replaces_its_members_waiting_commands() -> None:
    q = PendingCommands()
    push(q, light(1, -1, True, 100))
    push(q, light(2, 0, True, 101))  # a member's channel
    push(q, light(3, -1, True, 102))
    push(q, scene(11, 103))
    push(q, group(6, True, 104))
    q.push(group(5, False, 110), unit_1_or_2)
    assert q.count() == 4
    assert pop(q, 200, 200).id == 3
    assert pop(q, 200, 200).kind == Kind.Scene
    assert pop(q, 200, 200).id == 6
    c = pop(q, 200, 200)
    assert c.kind == Kind.Group
    assert c.id == 5


def test_the_latest_command_per_group_and_for_all_replaces_the_earlier() -> None:
    q = PendingCommands()
    q.push(group(5, True, 100), unit_1_or_2)
    q.push(group(6, True, 101), unit_1_or_2)
    q.push(group(5, False, 102), unit_1_or_2)
    q.push(all_(True, 103), unit_1_or_2)
    q.push(all_(False, 104), unit_1_or_2)
    assert q.count() == 3
    assert pop(q, 200, 200).id == 6
    c = pop(q, 200, 200)
    assert c.id == 5
    assert not c.light.on
    c = pop(q, 200, 200)
    assert c.kind == Kind.All
    assert not c.light.on


def test_all_replaces_every_waiting_light_command() -> None:
    q = PendingCommands()
    push(q, light(1, -1, True, 100))
    push(q, light(9, 1, True, 101))
    push(q, scene(11, 102))
    push(q, group(5, True, 103))
    q.push(all_(False, 110), lambda _: True)
    assert q.count() == 3
    assert pop(q, 200, 200).kind == Kind.Scene


# The mesh compares them to tell a newer command for a unit from an older one.
def test_each_command_taken_gets_a_higher_seq() -> None:
    q = PendingCommands()
    first = push(q, light(1, -1, True, 100))
    second = push(q, scene(11, 101))
    assert second > first
    c = pop(q, 200, 200)
    assert c.seq == first
    q.requeue(c)
    c = pop(q, 200, 200)
    assert c.seq == first
    assert push(q, light(1, -1, False, 102)) > second


def test_stale_commands_are_dropped() -> None:
    q = PendingCommands()
    push(q, light(1, -1, True, 1000))
    push(q, light(2, -1, True, 9000))
    now = 1000 + PENDING_MAX_AGE_MS + 1
    assert pop(q, now, now).id == 2
    assert q.dropped() == 1


# The mesh passes the authentication answer as `back`: the wait for the state burst (up to 4 s) and
# the commands ahead of it must not eat into a held command's 15 s.
def test_a_held_command_is_judged_when_the_link_came_back() -> None:
    q = PendingCommands()
    push(q, light(1, -1, True, 1000))
    back = 1000 + 14000
    assert pop(q, back + 4500, back).id == 1

    push(q, light(2, -1, True, 1000))
    late = 1000 + PENDING_MAX_AGE_MS + 1
    assert q.pop(late, late) is None
    assert q.dropped() == 1


def test_a_command_that_arrived_after_the_link_came_back_is_judged_now() -> None:
    q = PendingCommands()
    push(q, light(1, -1, True, 5000))
    assert q.pop(5000 + PENDING_MAX_AGE_MS + 1, 1000) is None
    month = 30 * 24 * 3600 * 1000  # a session past half the 32-bit ms range
    push(q, light(2, -1, True, 1000 + month))
    assert q.pop(1000 + month + 10, 1000) is not None


# A scene then a light command for one of its lights: a failed write must not swap them.
def test_a_failed_command_goes_back_ahead_of_newer_ones() -> None:
    q = PendingCommands()
    push(q, scene(11, 100))
    push(q, light(5, -1, False, 110))
    q.requeue(pop(q, 200, 200))
    assert pop(q, 200, 200).kind == Kind.Scene
    c = pop(q, 200, 200)
    assert c.id == 5
    assert not c.light.on


def test_requeue_into_a_full_queue_drops_the_oldest() -> None:
    q = PendingCommands()
    for i in range(PENDING_COMMANDS):
        push(q, light(i, -1, True, 100))
    q.requeue(light(99, -1, True, 90))
    assert q.count() == PENDING_COMMANDS
    assert q.dropped() == 1
    assert pop(q, 200, 200).id == 0


def test_ages_survive_the_millis_rollover() -> None:
    q = PendingCommands()
    push(q, light(1, -1, True, 0xFFFFF000))
    assert q.pop(0x00000100, 0x00000100) is not None


def test_full_queue_drops_the_oldest_and_counts_it() -> None:
    q = PendingCommands()
    for i in range(PENDING_COMMANDS + 3):
        push(q, light(i, -1, True, 100))
    assert q.count() == PENDING_COMMANDS
    assert q.dropped() == 3
    assert pop(q, 200, 200).id == 3


# Home Assistant sends an area or "all lights" call as one command per light, back to back.
def test_a_whole_house_burst_fits() -> None:
    q = PendingCommands()
    for i in range(29):
        push(q, light(i, -1, False, 100 + i))
    for i in range(29):
        assert pop(q, 200, 200).id == i
    assert q.pop(200, 200) is None
    assert q.dropped() == 0


# What the agent API's command journal is told when a command leaves unsent.
g_why: list[Gone] = []
g_ticket: list[int] = []


def note_gone(c: Command, why: Gone) -> None:
    g_why.append(why)
    g_ticket.append(c.ticket)


def reset_gone() -> None:
    g_why.clear()
    g_ticket.clear()


def ticketed(c: Command, ticket: int) -> Command:
    c.ticket = ticket
    return c


def test_the_observer_hears_a_superseded_command() -> None:
    reset_gone()
    q = PendingCommands()
    q.observe(note_gone)
    push(q, ticketed(light(1, -1, True, 0), 11))
    push(q, ticketed(light(1, -1, False, 10), 12))
    assert len(g_why) == 1
    assert g_why[0] == Gone.Superseded
    assert g_ticket[0] == 11


def test_the_observer_hears_a_member_a_group_command_covers() -> None:
    reset_gone()
    q = PendingCommands()
    q.observe(note_gone)
    push(q, ticketed(light(2, -1, True, 0), 21))
    q.push(ticketed(group(1, False, 5), 22), unit_1_or_2)
    assert len(g_why) == 1
    assert g_why[0] == Gone.Superseded
    assert g_ticket[0] == 21


def test_the_observer_hears_an_expired_and_an_overflowed_command() -> None:
    reset_gone()
    q = PendingCommands()
    q.observe(note_gone)
    push(q, ticketed(scene(1, 0), 31))
    assert q.pop(PENDING_MAX_AGE_MS + 1, PENDING_MAX_AGE_MS + 1) is None
    assert len(g_why) == 1
    assert g_why[0] == Gone.Expired
    assert g_ticket[0] == 31
    reset_gone()
    for i in range(PENDING_COMMANDS + 1):
        push(q, ticketed(scene(1, 100), 100 + i))
    assert len(g_why) == 1
    assert g_why[0] == Gone.Overflow
    assert g_ticket[0] == 100


# With the link down, a held command expires on time, and the observer hears it.
def test_prune_drops_what_has_waited_past_its_time() -> None:
    reset_gone()
    q = PendingCommands()
    q.observe(note_gone)
    push(q, ticketed(light(1, -1, True, 0), 41))
    push(q, ticketed(light(2, -1, True, 10000), 42))
    q.prune(PENDING_MAX_AGE_MS - 1)
    assert q.count() == 2
    q.prune(PENDING_MAX_AGE_MS)  # the same edge pop() uses
    assert q.count() == 1
    assert len(g_why) == 1
    assert g_why[0] == Gone.Expired
    assert g_ticket[0] == 41
    assert q.dropped() == 1
