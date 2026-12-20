from datetime import datetime, timedelta

from hsveitur.const import FULL_BACKFILL_RETRY, OVERLAP
from hsveitur.statistics import fetch_start

NOW = datetime(2026, 11, 28, 12, 0)


def test_zero_months_still_fetches_the_overlap():
    assert fetch_start({"cursor": None}, NOW, 0) == (NOW - OVERLAP, True)


def test_first_poll_backfills_the_chosen_months():
    assert fetch_start({"cursor": None}, NOW, 12) == (NOW - timedelta(days=360), True)


def test_cursor_wins():
    state = {"cursor": "2026-11-27T10:00:00"}
    assert fetch_start(state, NOW, 12) == (datetime(2026, 11, 25, 10, 0), False)


def test_no_readings_yet_resumes_after_the_last_chunk():
    state = {
        "cursor": None,
        "backfilled_to": "2026-11-28T06:00:00",
        "full_backfill_at": "2026-11-28T06:00:00",
    }
    assert fetch_start(state, NOW, 12) == (datetime(2026, 11, 26, 6, 0), False)


def test_no_readings_yet_retries_the_full_window_daily():
    # An empty answer may be temporary: the whole history is asked again once a day.
    tried = NOW - FULL_BACKFILL_RETRY
    state = {
        "cursor": None,
        "backfilled_to": tried.isoformat(),
        "full_backfill_at": tried.isoformat(),
    }
    assert fetch_start(state, NOW, 12) == (NOW - timedelta(days=360), True)


def test_cursor_beats_backfilled_to():
    state = {"cursor": "2026-11-20T00:00:00", "backfilled_to": "2026-11-28T06:00:00"}
    assert fetch_start(state, NOW, 12) == (datetime(2026, 11, 18, 0, 0), False)


def test_backfilled_to_without_full_backfill_at_falls_back_to_full_window():
    state = {"cursor": None, "backfilled_to": "2026-11-28T06:00:00"}
    assert fetch_start(state, NOW, 12) == (NOW - timedelta(days=360), True)


def test_fetch_start_clamps_future_cursor_and_backward_clock_step():
    future = (NOW + timedelta(days=5)).isoformat()
    assert fetch_start({"cursor": future}, NOW, 12) == (NOW - OVERLAP, False)
    assert fetch_start(
        {"cursor": None, "backfilled_to": future, "full_backfill_at": future}, NOW, 12
    ) == (NOW - timedelta(days=360), True)


def test_empty_full_backfill_backs_off_exponentially():
    # After 1 empty full backfill, retry interval doubles to 2 * FULL_BACKFILL_RETRY.
    tried = NOW - FULL_BACKFILL_RETRY - timedelta(hours=1)
    state = {
        "cursor": None,
        "backfilled_to": NOW.isoformat(),
        "full_backfill_at": tried.isoformat(),
        "empty_full_backfills": 1,
    }
    assert fetch_start(state, NOW, 12) == (NOW - OVERLAP, False)
    assert fetch_start(state, NOW + FULL_BACKFILL_RETRY, 12) == (
        NOW + FULL_BACKFILL_RETRY - timedelta(days=360),
        True,
    )
