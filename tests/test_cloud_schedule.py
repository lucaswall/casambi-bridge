from casambi_bridge.cloud_schedule import CloudSchedule

S = CloudSchedule
UINT32_MAX = 0xFFFFFFFF


def test_the_first_check_runs_at_once() -> None:
    s = S()
    assert s.due(0, False, False)
    assert s.due(0, False, True)


def test_after_a_success_the_next_check_is_a_day_later() -> None:
    s = S()
    s.succeeded(5000)
    assert not s.due(5000 + S.EVERY_MS - 1, False, True)
    assert s.due(5000 + S.EVERY_MS, False, True)


def test_a_failed_daily_check_backs_off_up_to_hours() -> None:
    s = S()
    s.succeeded(0)
    now = S.EVERY_MS
    for w in (60000, 120000, 240000, 480000, 960000):
        s.failed(now, True)
        assert s.wait_ms == w
        assert not s.due(now + w - 1, False, True)
        assert s.due(now + w, False, True)
        now += w
    for _ in range(20):
        s.failed(now, True)
    assert s.wait_ms == S.MAX_WAIT_MS


def test_without_a_network_the_wait_stops_growing_sooner() -> None:
    s = S()
    for _ in range(20):
        s.failed(0, False)
    assert s.wait_ms == S.MAX_WAIT_BARE_MS
    assert s.due(S.MAX_WAIT_BARE_MS, False, False)


def test_a_success_ends_the_backoff() -> None:
    s = S()
    for _ in range(5):
        s.failed(0, True)
    s.succeeded(1000)
    assert not s.failing
    assert s.wait_ms == S.RETRY_MS
    assert not s.due(1000 + S.RETRY_MS, False, True)
    s.failed(2000, True)
    assert s.wait_ms == S.RETRY_MS


def test_the_wait_counts_from_the_end_of_an_attempt() -> None:
    s = S()
    s.failed(45000, False)  # an attempt that started at 0 and took 45 s
    assert not s.due(60000, False, False)
    assert s.due(45000 + S.RETRY_MS, False, False)


def test_asking_skips_the_backoff_but_not_the_spacing() -> None:
    s = S()
    for _ in range(10):
        s.failed(0, True)
    assert not s.due(S.ASKED_MS - 1, True, True)
    assert s.due(S.ASKED_MS, True, True)
    s.succeeded(0)
    assert s.due(S.ASKED_MS, True, True)


def test_the_daily_check_survives_the_millis_rollover() -> None:
    s = S()
    s.succeeded(UINT32_MAX - 1000)
    assert not s.due(5000, False, True)
    assert s.due(S.EVERY_MS - 1001, False, True)


# Skipped by choice: not a failure, and the next try is a full period on.
def test_a_postponed_check_waits_a_full_period() -> None:
    s = CloudSchedule()
    s.succeeded(0)
    s.postpone(1000)
    assert not s.failing
    assert not s.due(1000 + CloudSchedule.EVERY_MS - 1, False, True)
    assert s.due(1000 + CloudSchedule.EVERY_MS, False, True)
    assert s.due(1000 + CloudSchedule.ASKED_MS, True, True)
