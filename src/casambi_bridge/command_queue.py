"""Commands waiting for the mesh link. A switch flicked during a reconnect should still take effect when
the link comes back seconds later; one flicked minutes ago should not turn a light on long after whoever
asked has given up. So: held for a short while, the latest command per light replacing earlier ones,
oldest dropped first when full."""

from __future__ import annotations

import copy
import enum
from collections.abc import Callable
from dataclasses import dataclass, field

from .casambi_model import LightCommand
from .timing import elapsed

_U32 = 0xFFFFFFFF


def _no_light() -> LightCommand:
    return LightCommand(on=False, brightness=0)


@dataclass
class Command:
    class Kind(enum.IntEnum):
        Light = 0
        Scene = 1
        Group = 2
        All = 3

    # Who asked: the web API or page, Home Assistant, or a group command for a member that did not
    # show its state.
    class Source(enum.IntEnum):
        Web = 0
        Mqtt = 1
        Fallback = 2

    kind: Kind = Kind.Light
    id: int = 0  # unit, scene or group id; 0 for All
    channel: int = 0  # -1 for the whole unit, and for everything but a light
    light: LightCommand = field(default_factory=_no_light)
    at_ms: int = 0  # when it arrived
    seq: int = 0  # the order the mesh thread took it in, from push()
    ticket: int = 0  # what the API's reply names it by (command_journal); 0 none
    parent: int = 0  # a member's own command: its group command's ticket
    source: Source = Source.Web


class Gone(enum.IntEnum):
    """Why a command left the queue unsent."""

    Superseded = 0
    Overflow = 1
    Expired = 2


GoneFn = Callable[[Command, Gone], None]

# Home Assistant sends an area or "all lights" call as one command per light, all at once.
PENDING_COMMANDS = 64
PENDING_MAX_AGE_MS = 15000


class PendingCommands:
    def __init__(self) -> None:
        self._slots: list[Command] = []
        self._dropped = 0
        self._seq = 0
        self._gone: GoneFn | None = None

    def push(self, c: Command, member: Callable[[int], bool]) -> int:
        """The latest command per light, group or All replaces one still waiting, and a group or All
        command also replaces its members' (member(unit id)): it would override them when it ran.
        Every scene is kept. Holds a copy; returns its seq."""
        Kind = Command.Kind
        covers = c.kind in (Kind.Group, Kind.All)
        i = 0
        while i < len(self._slots):
            held = self._slots[i]
            same = (
                c.kind != Kind.Scene and held.kind == c.kind and held.id == c.id and held.channel == c.channel
            )
            if same or (covers and held.kind == Kind.Light and member(held.id)):
                self._tell(held, Gone.Superseded)
                del self._slots[i]
            else:
                i += 1
        if len(self._slots) == PENDING_COMMANDS:
            self._tell(self._slots.pop(0), Gone.Overflow)
            self._dropped += 1
        c = copy.copy(c)
        self._seq += 1
        c.seq = self._seq
        self._slots.append(c)
        return c.seq

    def pop(self, now: int, back: int) -> Command | None:
        """The oldest fresh command, in arrival order; stale ones are discarded. One that was waiting
        when the link came back (`back`) is judged at that moment, not after the settle and the
        commands ahead of it; one that arrived since is judged at `now`."""
        while self._slots:
            c = self._slots.pop(0)
            # As ages: a signed difference of the two stamps flips in a session past 24.8 days.
            waited = ((now - c.at_ms) & _U32) > ((now - back) & _U32)
            if not elapsed(back if waited else now, c.at_ms, PENDING_MAX_AGE_MS):
                return c
            self._tell(c, Gone.Expired)
            self._dropped += 1
        return None

    def prune(self, now: int) -> None:
        """With no session: drops what has waited past its time, judged now. When the link comes
        back, pop() judges a command by when it did; one already too old now is too old then."""
        i = 0
        while i < len(self._slots):
            if elapsed(now, self._slots[i].at_ms, PENDING_MAX_AGE_MS):
                self._tell(self._slots.pop(i), Gone.Expired)
                self._dropped += 1
            else:
                i += 1

    def requeue(self, c: Command) -> None:
        """A command whose write failed goes back where it came from, ahead of everything that
        arrived after it: a scene and then a light command for one of its lights must not run
        swapped."""
        if len(self._slots) == PENDING_COMMANDS:  # it is the oldest
            self._tell(c, Gone.Overflow)
            self._dropped += 1
            return
        self._slots.insert(0, c)

    def count(self) -> int:
        return len(self._slots)

    def dropped(self) -> int:
        """Expired or pushed out."""
        return self._dropped

    def observe(self, fn: GoneFn | None) -> None:
        """fn sees every command that leaves unsent, and why."""
        self._gone = fn

    def _tell(self, c: Command, why: Gone) -> None:
        if self._gone is not None:
            self._gone(c, why)
