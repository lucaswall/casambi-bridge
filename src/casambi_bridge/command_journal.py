"""What became of each command. Every command taken gets a ticket, which an action's reply carries;
GET /api/commands follows it from arrival to its end: held, written, confirmed by the target's own
state report (confirm), or why not. An agent sends a command and reads its ticket until it is final,
rather than trusting "sent". Pure: the mesh thread feeds it events under its own lock."""

from __future__ import annotations

import enum
from dataclasses import dataclass

from .command_queue import Command


class Outcome(enum.IntEnum):
    Held = 0  # waiting for the link, the settle, or its turn
    Awaiting = 1  # written; waiting for the target's report of the commanded state
    # Final from here on: the first final outcome an entry gets is the one it keeps.
    Confirmed = 2  # every tracked unit reported the commanded state
    Partial = 3  # a group: some members did not show it in time, and got their own commands
    Unconfirmed = 4  # a light: no matching report within CONFIRM_MS
    Already = 5  # written, but every tracked unit already showed that state
    Sent = 6  # written, with nothing to check it against: a scene, or units offline by their last report
    Superseded = 7  # replaced before it was written, by a newer command for the same target
    Replaced = 8  # written, then a newer command for the same units took over before their report
    Expired = 9  # held past PENDING_MAX_AGE_MS
    Overflow = 10  # pushed out of a full queue or confirmation table
    SessionEnded = 11  # written; the session ended before the report
    Invalid = 12  # named nothing this network has
    Refused = 13  # never taken: no network yet, or the hand-off queue was full


def is_final(o: Outcome) -> bool:
    return o >= Outcome.Confirmed


_NAMES = {
    Outcome.Held: "held",
    Outcome.Awaiting: "awaiting",
    Outcome.Confirmed: "confirmed",
    Outcome.Partial: "partial",
    Outcome.Unconfirmed: "unconfirmed",
    Outcome.Already: "already",
    Outcome.Sent: "sent",
    Outcome.Superseded: "superseded",
    Outcome.Replaced: "replaced",
    Outcome.Expired: "expired",
    Outcome.Overflow: "overflow",
    Outcome.SessionEnded: "session_ended",
    Outcome.Invalid: "invalid",
    Outcome.Refused: "refused",
}


def outcome_name(o: Outcome) -> str:
    return _NAMES.get(o, "unknown")


@dataclass
class JournalEntry:
    ticket: int = 0
    parent: int = 0  # the group command a member's own command came from; 0 none
    kind: Command.Kind = Command.Kind.Light
    source: Command.Source = Command.Source.Web
    id: int = 0
    channel: int = 0
    on: bool = False
    brightness: int = 0  # -1: none asked
    outcome: Outcome = Outcome.Held
    writes: int = 0  # successful writes; a failed one is requeued and counted in failed_writes
    failed_writes: int = 0
    tracked: int = 0  # units checked against their reports
    reached: int = 0  # of those, units that showed the state
    children: int = 0  # members sent their own command after a group one
    at_ms: int = 0  # arrival
    sent_ms: int = 0  # first write; 0 none
    done_ms: int = 0  # when it became final; 0 not yet
    latency_ms: int = 0  # from the write to the report that completed it; 0 none


JOURNAL_ENTRIES = 64


class CommandJournal:
    def __init__(self) -> None:
        self._slots: list[JournalEntry] = []

    def received(self, c: Command, now: int) -> None:
        """A new ticket: held. A full journal makes room by dropping, oldest first, a finished entry
        nobody asked for over the API (Home Assistant's, a group member's), then one still running,
        then a finished one of the API's, then the oldest of all: what an agent is still reading
        stays longest, and a group's members can never push out the group."""
        if len(self._slots) == JOURNAL_ENTRIES:
            del self._slots[self._victim()]
        self._slots.append(
            JournalEntry(
                ticket=c.ticket,
                parent=c.parent,
                kind=c.kind,
                source=c.source,
                id=c.id,
                channel=c.channel,
                on=c.light.on,
                brightness=c.light.brightness,
                outcome=Outcome.Held,
                at_ms=now,
            )
        )

    def finish(self, ticket: int, o: Outcome, now: int) -> None:
        e = self._live(ticket)
        if e is None:
            return
        e.outcome = o
        e.done_ms = now if now else 1  # 0 means "not yet"

    def write_failed(self, ticket: int) -> None:
        e = self._live(ticket)
        if e is not None and e.failed_writes < 0xFF:
            e.failed_writes += 1

    def sent(self, ticket: int, now: int, tracked: int, expected: int) -> None:
        """Written. tracked: units checked against reports; expected: of those, units not already
        there."""
        e = self._live(ticket)
        if e is None:
            return
        if e.writes < 0xFF:
            e.writes += 1
        if not e.sent_ms:
            e.sent_ms = now if now else 1
        e.tracked = tracked
        if tracked == 0:
            self.finish(ticket, Outcome.Sent, now)
        elif expected == 0:
            e.reached = tracked
            self.finish(ticket, Outcome.Already, now)
        else:
            e.outcome = Outcome.Awaiting

    def confirmed(self, ticket: int, now: int, latency_ms: int) -> None:
        """Every unit it awaited reported the commanded state."""
        e = self._live(ticket)
        if e is None:
            return
        e.reached = e.tracked
        e.latency_ms = latency_ms
        self.finish(ticket, Outcome.Confirmed, now)

    def add_children(self, ticket: int, n: int) -> None:
        """Members of a group command sent their own command: on/off-only lights switched off one by
        one, or members that did not show the state. Counted after the outcome too."""
        e = self.find(ticket)
        if e is not None:
            e.children = min(e.children + n, 0xFF)

    def replaced(self, ticket: int, now: int, reached: int) -> None:
        """A command whose last awaited units went to a newer command; reached: the units that showed
        the state or were there already."""
        e = self._live(ticket)
        if e is None:
            return
        e.reached = reached
        self.finish(ticket, Outcome.Replaced, now)

    def group_done(self, ticket: int, now: int, reached: int, replaced: int, ended: bool) -> None:
        """A group command's end (confirm retires it): how many members showed the state, and how
        many a newer command took over. ended: the session ended first."""
        e = self._live(ticket)
        if e is None:
            return
        e.reached = reached
        if ended:
            self.finish(ticket, Outcome.SessionEnded, now)
        elif reached >= e.tracked:
            self.finish(ticket, Outcome.Confirmed, now)
        elif replaced and reached + replaced >= e.tracked:
            self.finish(ticket, Outcome.Replaced, now)
        else:
            self.finish(ticket, Outcome.Partial, now)

    def find(self, ticket: int) -> JournalEntry | None:
        """The entry for ticket, final or not; None when it was never taken or has been evicted."""
        if not ticket:
            return None
        for e in self._slots:
            if e.ticket == ticket:
                return e
        return None

    def count(self) -> int:
        return len(self._slots)

    def at(self, index: int) -> JournalEntry:
        """Index 0 is the oldest held."""
        return self._slots[index]

    def _live(self, ticket: int) -> JournalEntry | None:
        """Not final yet: the first final outcome stands. A later event for a final ticket, or for
        one evicted, is dropped."""
        e = self.find(ticket)
        return e if e is not None and not is_final(e.outcome) else None

    def _victim(self) -> int:
        for pass_ in range(3):
            for i, e in enumerate(self._slots):
                api = e.source == Command.Source.Web
                done = is_final(e.outcome)
                if (pass_ == 0 and not api and done) or (pass_ == 1 and not api) or (pass_ == 2 and done):
                    return i
        return 0
