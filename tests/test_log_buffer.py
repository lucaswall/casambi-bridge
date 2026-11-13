"""The recent log lines the API serves: LogRing at the service's sizes."""

from casambi_bridge.log import ERROR_LINES, LOG_LINE_LEN, LOG_LINES, LogRing


def LogBuffer() -> LogRing:
    return LogRing(LOG_LINES)


def ErrorBuffer() -> LogRing:
    return LogRing(ERROR_LINES)


# Oldest first, so the start banner reads at the top.
def test_keeps_insertion_order() -> None:
    log = LogBuffer()
    log.push(0, "first")
    log.push(1, "second")
    assert log.count() == 2
    assert "first" in log.render(0)
    assert "second" in log.render(1)


def test_stamps_each_line_with_uptime() -> None:
    log = LogBuffer()
    log.push(0, "boot")
    log.push(3725, "later")  # 1 h 02 m 05 s
    assert log.render(0) == "[00:00:00] boot"
    assert log.render(1) == "[01:02:05] later"


# A reconnect loop repeats one line; without collapsing it evicts everything worth reading.
def test_collapses_consecutive_repeats() -> None:
    log = LogBuffer()
    for i in range(50):
        log.push(i * 5, "wifi: lost")
    assert log.count() == 1
    assert "(x50)" in log.render(0)


def test_only_collapses_when_adjacent() -> None:
    log = LogBuffer()
    log.push(0, "alpha")
    log.push(1, "beta")
    log.push(2, "alpha")
    assert log.count() == 3


# When it last happened beats when it started.
def test_repeat_shows_the_most_recent_time() -> None:
    log = LogBuffer()
    log.push(0, "retrying")
    log.push(61, "retrying")
    assert log.render(0) == "[00:01:01] retrying (x2)"


def test_drops_the_oldest_when_full() -> None:
    log = LogBuffer()
    for i in range(LOG_LINES + 5):
        log.push(i, f"line{i}")
    assert log.count() == LOG_LINES
    assert log.render(0) == "[00:00:05] line5"
    assert log.render(LOG_LINES - 1) == "[00:08:36] line516"  # at LOG_LINES = 512


# Pin the exact truncated text.
def test_truncates_long_messages() -> None:
    log = LogBuffer()
    log.push(0, "x" * (LOG_LINE_LEN * 2 - 1))
    assert log.render(0) == "[00:00:00] " + "x" * (LOG_LINE_LEN - 1)


def test_collapse_compares_the_whole_message() -> None:
    log = LogBuffer()
    log.push(0, "panel   refresh: idle after 28250 ms")
    log.push(1, "panel   refresh: idle after 46440 ms")
    assert log.count() == 2


def test_the_repeat_counter_saturates() -> None:
    log = LogBuffer()
    for i in range(70000):
        log.push(i, "same")
    assert "(x65535)" in log.render(0)


def test_out_of_range_is_empty() -> None:
    log = LogBuffer()
    log.push(0, "only")
    assert log.render(1) == ""
    assert log.render(200) == ""


# The error ring is the same ring at a smaller depth.
def test_error_ring_has_its_own_depth() -> None:
    errors = ErrorBuffer()
    for i in range(ERROR_LINES + 3):
        errors.push(i, f"fault{i}")
    assert errors.count() == ERROR_LINES


# The API's since= reads only what is new: every line, and every repeat, gets a larger seq.
def test_every_line_and_repeat_gets_a_larger_seq() -> None:
    log = LogBuffer()
    log.push(0, "a")
    log.push(0, "b")
    v = log.view(0)
    assert v is not None
    assert v.seq == 1
    assert v.message == "a"
    v = log.view(1)
    assert v is not None
    assert v.seq == 2
    log.push(5, "b")
    v = log.view(1)
    assert v is not None
    assert v.seq == 3
    assert v.repeats == 2
    assert v.seconds == 5
    assert log.last_seq() == 3
    assert log.view(2) is None


# A reader below evicted_seq() has missed lines; one at or above it has not.
def test_eviction_is_reported_by_seq() -> None:
    ring = ErrorBuffer()
    assert ring.evicted_seq() == 0
    for i in range(ERROR_LINES):
        ring.push(i, f"f{i}")
    assert ring.evicted_seq() == 0
    ring.push(99, "one more")
    assert ring.evicted_seq() == 1
    v = ring.view(0)
    assert v is not None
    assert v.seq == 2


# Stepping by seq: a repeat that moved its line forward is read again, with its new count.
def test_after_steps_through_by_seq() -> None:
    log = LogBuffer()
    log.push(0, "a")
    log.push(1, "b")
    v = log.after(0)
    assert v is not None
    assert v.message == "a"
    v = log.after(v.seq)
    assert v is not None
    assert v.message == "b"
    read = v.seq
    assert log.after(read) is None
    log.push(2, "b")
    v = log.after(read)
    assert v is not None
    assert v.message == "b"
    assert v.repeats == 2
