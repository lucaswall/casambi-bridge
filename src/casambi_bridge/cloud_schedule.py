"""When the service asks the Casambi cloud again. Each attempt logs in to the cloud, so a failure backs
off rather than being retried on the next pass of the loop."""

from __future__ import annotations

from dataclasses import dataclass

from .timing import elapsed


@dataclass
class CloudSchedule:
    EVERY_MS = 24 * 60 * 60 * 1000
    RETRY_MS = 60000  # the first retry; each failure after it doubles the wait
    # Without a network nothing works until a fetch does; with one, the stored network keeps the
    # lights running and a check can wait.
    MAX_WAIT_BARE_MS = 10 * 60 * 1000
    MAX_WAIT_MS = 6 * 60 * 60 * 1000
    ASKED_MS = 10000  # "Fetch from cloud" pressed again and again

    tried: bool = False
    done: bool = False
    failing: bool = False
    last_try: int = 0
    ok_at: int = 0
    wait_ms: int = RETRY_MS

    def due(self, now: int, asked: bool, network_loaded: bool) -> bool:
        if not self.tried:
            return True
        if asked:
            return elapsed(now, self.last_try, self.ASKED_MS)
        if self.failing or not network_loaded:
            return elapsed(now, self.last_try, self.wait_ms)
        return elapsed(now, self.ok_at, self.EVERY_MS)

    def failed(self, now: int, network_loaded: bool) -> None:
        """`now` is when the attempt ended: a slow attempt does not use up its own wait."""
        cap = self.MAX_WAIT_MS if network_loaded else self.MAX_WAIT_BARE_MS
        if not self.failing:
            self.wait_ms = self.RETRY_MS
        else:
            self.wait_ms = cap if self.wait_ms > cap // 2 else self.wait_ms * 2
        self.tried = self.failing = True
        self.last_try = now

    def postpone(self, now: int) -> None:
        """Not checked, by choice: the next routine check waits a full period, and nothing reads as
        a failure or as a fetch."""
        self.tried = True
        self.failing = False
        self.last_try = self.ok_at = now
        self.wait_ms = self.RETRY_MS

    def succeeded(self, now: int) -> None:
        self.tried = self.done = True
        self.failing = False
        self.last_try = self.ok_at = now
        self.wait_ms = self.RETRY_MS
