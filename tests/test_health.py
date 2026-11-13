from pathlib import Path

from casambi_bridge.health import SAVE_EVERY_S, Record, down_s, healthy, note


def test_down_counts_from_the_record_start_until_a_first_session() -> None:
    r = Record(since=1000.0)
    assert down_s(r, False, 1600.0) == 600
    assert down_s(r, True, 1600.0) == 0


def test_down_counts_from_the_last_ready_moment() -> None:
    r = Record(since=1000.0, ready_at=5000.0)
    assert down_s(r, False, 5900.0) == 900


def test_a_crash_loop_keeps_counting() -> None:
    # Every restart loads the same record: no ready session, the count does not start over.
    r = Record(since=1000.0)
    for restart_at in (1100.0, 1200.0, 1300.0):
        assert down_s(Record(since=r.since, ready_at=r.ready_at), False, restart_at) == restart_at - 1000


def test_writes_on_the_up_edge_the_down_edge_and_every_save_period() -> None:
    r = Record(since=0.0)
    assert not note(r, False, 10.0)
    assert note(r, True, 20.0)
    assert not note(r, True, 20.5)
    assert not note(r, True, 20.0 + SAVE_EVERY_S - 1)
    assert note(r, True, 20.0 + SAVE_EVERY_S)
    assert note(r, False, 400.0)
    assert r.ready_at == 20.0 + SAVE_EVERY_S
    assert not note(r, False, 401.0)
    assert down_s(r, False, 20.0 + SAVE_EVERY_S + 60) == 60


def test_the_threshold_is_the_caller_s() -> None:
    assert healthy(10_000, None)
    assert healthy(600, 600)
    assert not healthy(601, 600)


def test_a_deliberate_stop_is_not_counted_as_down(tmp_path: Path) -> None:
    from casambi_bridge.store import Store

    st = Store(tmp_path)
    assert st.begin()
    r = Record(since=1000.0, ready_at=5000.0)
    st.save_health(r, stopped_at=5010.0)  # stopped 10 s after the session was last ready
    back = st.load_health(8000.0)  # started again almost an hour later
    assert down_s(back, False, 8000.0) == 10
    # A crash after that keeps counting from there, not from the stop.
    again = st.load_health(8100.0)
    assert down_s(again, False, 8100.0) == 110


def test_a_crash_keeps_the_outage(tmp_path: Path) -> None:
    from casambi_bridge.store import Store

    st = Store(tmp_path)
    assert st.begin()
    st.save_health(Record(since=1000.0, ready_at=5000.0))
    assert down_s(st.load_health(8000.0), False, 8000.0) == 3000


def test_a_stop_mark_is_used_once_even_with_the_clock_behind(tmp_path: Path) -> None:
    import json

    from casambi_bridge.store import Store

    st = Store(tmp_path)
    assert st.begin()
    st.save_health(Record(since=1000.0, ready_at=5000.0), stopped_at=9000.0)
    st.load_health(8000.0)  # booted with the clock behind the stop
    assert "stopped_at" not in json.loads((tmp_path / "health.json").read_text())
