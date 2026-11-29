from datetime import datetime, timedelta

from hsveitur.const import OVERLAP
from hsveitur.statistics import fetch_start

NOW = datetime(2026, 11, 28, 12, 0)


def test_zero_months_still_fetches_the_overlap():
    assert fetch_start({"cursor": None}, NOW, 0) == NOW - OVERLAP


def test_first_poll_backfills_the_chosen_months():
    assert fetch_start({"cursor": None}, NOW, 12) == NOW - timedelta(days=360)


def test_cursor_wins():
    state = {"cursor": "2026-11-27T10:00:00"}
    assert fetch_start(state, NOW, 12) == datetime(2026, 11, 25, 10, 0)


def test_no_readings_yet_resumes_after_the_last_chunk():
    state = {"cursor": None, "backfilled_to": "2026-11-28T06:00:00"}
    assert fetch_start(state, NOW, 12) == datetime(2026, 11, 26, 6, 0)


def test_cursor_beats_backfilled_to():
    state = {"cursor": "2026-11-20T00:00:00", "backfilled_to": "2026-11-28T06:00:00"}
    assert fetch_start(state, NOW, 12) == datetime(2026, 11, 18, 0, 0)
