"""How long the service has gone without a ready session, across restarts: a service that keeps
crashing before its first session must not look new each time it comes back. The host's health
monitor reads it from /api/health and decides, with a threshold it passes, whether that is a fault.
"""

from __future__ import annotations

from dataclasses import dataclass

# While ready, the last-ready moment is written this often: after a crash or a kill, down_s
# overstates the outage by at most this much (docs/api.md).
SAVE_EVERY_S = 60


@dataclass
class Record:
    since: float  # when this record started: the first start with no record, wall clock
    ready_at: float | None = None  # the last moment a session was known ready
    saved_at: float = 0.0  # when the record was last written
    up: bool = False  # a session is ready now; this run only, never stored


def down_s(r: Record, ready: bool, now: float) -> int:
    """0 while ready; otherwise since the session was last ready, or since the record started."""
    if ready:
        return 0
    start = r.ready_at if r.ready_at is not None else r.since
    return max(0, int(now - start))


def note(r: Record, ready: bool, now: float) -> bool:
    """Called often from one thread. True when the record should be written now: as a session
    becomes ready, as it ends, and every SAVE_EVERY_S while it lasts."""
    if ready:
        r.ready_at = now
        if not r.up or now - r.saved_at >= SAVE_EVERY_S:
            r.up = True
            r.saved_at = now
            return True
        return False
    if r.up:
        r.up = False
        r.saved_at = now
        return True
    return False


def healthy(down: int, max_down_s: int | None) -> bool:
    return max_down_s is None or down <= max_down_s
