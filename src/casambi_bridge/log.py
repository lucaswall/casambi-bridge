"""One line per event: to stdout, to a bounded file in the state directory, and into rings the API
serves (`/api/log?since=N`). Faults also go to a second ring that routine lines cannot evict.
Safe from any thread."""

from __future__ import annotations

import logging
import logging.handlers
import threading
import time
from dataclasses import dataclass
from pathlib import Path

LOG_LINES = 512
ERROR_LINES = 64
# Every line has to fit, the link status line included; longer ones are cut from the right.
LOG_LINE_LEN = 512


@dataclass
class LogView:
    seq: int  # grows with every new line, and moves a collapsed line forward when it repeats
    seconds: int  # uptime when it last happened
    repeats: int
    message: str


class LogRing:
    def __init__(self, lines: int) -> None:
        self._cap = lines
        self._slots: list[LogView] = []
        self._seq = 0
        self._evicted = 0

    def push(self, uptime_s: int, message: str) -> None:
        message = message[: LOG_LINE_LEN - 1]
        # A retry loop repeats one line; collapsing repeats stops a persistent fault from
        # evicting everything worth reading.
        if self._slots and self._slots[-1].message == message:
            last = self._slots[-1]
            last.seconds = uptime_s
            last.repeats = min(last.repeats + 1, 0xFFFF)
            self._seq += 1
            last.seq = self._seq  # news to a reader following the log with since=
            return
        if len(self._slots) == self._cap:
            gone = self._slots.pop(0)
            self._evicted = max(self._evicted, gone.seq)
        self._seq += 1
        self._slots.append(LogView(self._seq, uptime_s, 1, message))

    def count(self) -> int:
        return len(self._slots)

    def last_seq(self) -> int:
        return self._seq

    def evicted_seq(self) -> int:
        """The newest seq that has left the ring: a reader whose since= is below it missed lines."""
        return self._evicted

    def after(self, since: int) -> LogView | None:
        """The oldest line held with a seq above since."""
        for slot in self._slots:
            if slot.seq > since:
                return LogView(slot.seq, slot.seconds, slot.repeats, slot.message)
        return None

    def view(self, index: int) -> LogView | None:
        if index >= len(self._slots):
            return None
        s = self._slots[index]
        return LogView(s.seq, s.seconds, s.repeats, s.message)

    def render(self, index: int) -> str:
        """ "[hh:mm:ss] message", plus " (xN)" for repeats; index 0 is the oldest line held."""
        if index >= len(self._slots):
            return ""
        s = self._slots[index]
        h, m, sec = s.seconds // 3600, (s.seconds // 60) % 60, s.seconds % 60
        tail = f" (x{s.repeats})" if s.repeats > 1 else ""
        return f"[{h:02d}:{m:02d}:{sec:02d}] {s.message}{tail}"


_lock = threading.Lock()
_lines = LogRing(LOG_LINES)
_faults = LogRing(ERROR_LINES)
_errors = 0
_started = time.monotonic()
_file: logging.Logger | None = None


def uptime_s() -> int:
    return int(time.monotonic() - _started)


def uptime_ms() -> int:
    return int((time.monotonic() - _started) * 1000)


def open_file(path: Path) -> None:
    """Also append every line to path, rotated at 2 MB, 3 files kept. Timestamps are UTC."""
    global _file
    handler = logging.handlers.RotatingFileHandler(path, maxBytes=2 * 1024 * 1024, backupCount=3)
    fmt = logging.Formatter("%(asctime)s.%(msecs)03dZ %(message)s", "%Y-%m-%dT%H:%M:%S")
    fmt.converter = time.gmtime
    handler.setFormatter(fmt)
    logger = logging.getLogger("casambi_bridge.file")
    logger.propagate = False
    logger.setLevel(logging.INFO)
    logger.addHandler(handler)
    _file = logger


def _emit(fault: bool, tag: str, message: str) -> None:
    global _errors
    text = f"{tag:<7} {message}"[: LOG_LINE_LEN - 1]
    ms = uptime_ms()
    with _lock:
        print(f"[{ms // 1000:6d}.{ms % 1000:03d}] {text}", flush=True)
        if _file is not None:
            _file.info(("ERROR " if fault else "") + text)
        _lines.push(ms // 1000, text)
        if fault:
            _faults.push(ms // 1000, text)
            _errors += 1


def logline(tag: str, message: str) -> None:
    _emit(False, tag, message)


def logerror(tag: str, message: str) -> None:
    _emit(True, tag, message)


def errors_logged() -> int:
    with _lock:
        return _errors


def log_after(errors: bool, since: int) -> LogView | None:
    with _lock:
        return (_faults if errors else _lines).after(since)


def log_last_seq(errors: bool) -> int:
    with _lock:
        return (_faults if errors else _lines).last_seq()


def log_evicted_seq(errors: bool) -> int:
    with _lock:
        return (_faults if errors else _lines).evicted_seq()


def log_render_all(errors: bool) -> list[str]:
    with _lock:
        ring = _faults if errors else _lines
        return [ring.render(i) for i in range(ring.count())]
