import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fake_http import FakeSession
from hsveitur.api import ApiError, AuthError, HsVeiturClient, parse_response
from hsveitur.statistics import (
    HourlyStat,
    build_hourly_stats,
    initial_baseline,
    migrate_state,
    stale_dips,
    stat_hour,
)

PAGE = json.loads((Path(__file__).parent / "fixtures" / "usage_page.json").read_text())


def test_parse_real_shape():
    total, on_page, readings = parse_response(PAGE)
    assert (total, on_page, len(readings)) == (3, 3, 3)
    assert readings[0].meter_id == "7021613"
    assert readings[0].delivery_point_name == "Example 1"


def test_parse_documented_wrapped_shape():
    total, _, readings = parse_response({"success": True, "values": PAGE})
    assert total == 3 and len(readings) == 3


def test_parse_skips_non_import_rows():
    page = json.loads(json.dumps(PAGE))
    page["UsageData"][0]["type"] = "A-"
    _, on_page, readings = parse_response(page)
    assert on_page == 3 and len(readings) == 2


def test_stats_use_index_and_skip_manual():
    _, _, readings = parse_response(PAGE)
    base = initial_baseline(readings[0])
    assert base == 50048.4
    stats = build_hourly_stats(readings, base)
    assert [s.start.hour for s in stats] == [22, 23]  # manual row skipped
    assert stats[0].sum == 0.77 and stats[1].sum == 1.39
    # The row dated 00:00 closes the hour that started at 22:00 the day before.
    assert stats[0].start == datetime(2026, 11, 19, 22, tzinfo=UTC)


def test_stats_idempotent_on_overlap():
    _, _, readings = parse_response(PAGE)
    base = initial_baseline(readings[0])
    once = build_hourly_stats(readings, base)
    twice = build_hourly_stats(readings + readings[:2], base)
    assert once == twice


def test_reading_lands_two_hours_earlier():
    # Seen in prod: an EV charger running from 17:00 shows up on the 19:00 row.
    assert stat_hour(datetime(2026, 11, 26, 19, 0)) == datetime(
        2026, 11, 26, 17, tzinfo=UTC
    )
    assert stat_hour(datetime(2026, 7, 7, 1, 30)) == datetime(
        2026, 7, 6, 23, tzinfo=UTC
    )


def test_migrate_v1_forces_full_realigned_reimport():
    old = {
        "cursor": "2026-11-27T10:00:00",
        "backfilled_to": "2026-11-27T12:00:00",
        "baselines": {"7021613": 50048.4},
        "cost": {"7021613": {"segments": [[50048.4, 21.29]], "last_index": 50100.0}},
    }
    new = migrate_state(old, 1)
    assert new["cursor"] is None and "backfilled_to" not in new
    assert new["realign"] is True
    assert new["baselines"] == old["baselines"] and new["cost"] == old["cost"]
    assert old["cursor"] == "2026-11-27T10:00:00"  # input not mutated


def _client(status: int, body: str) -> HsVeiturClient:
    return HsVeiturClient(FakeSession(status, body), "pub", "priv", "0000000000")


def test_non_dict_payload_is_an_api_error():
    with pytest.raises(ApiError):
        parse_response([])
    with pytest.raises(ApiError):
        parse_response({"Info": {}, "UsageData": "oops"})


def test_malformed_row_is_skipped():
    page = json.loads(json.dumps(PAGE))
    page["UsageData"][0]["date"] = "not a date"
    page["UsageData"][1].pop("meter_id")
    page["UsageData"].append("garbage")
    total, on_page, readings = parse_response(page)
    assert (total, on_page) == (3, 4)
    assert [r.time.hour for r in readings] == [2]


def _get(status: int, body: str):
    client = _client(status, body)
    return asyncio.run(
        client.get_readings(datetime(2026, 11, 20), datetime(2026, 11, 21))
    )


def test_html_body_is_an_api_error():
    with pytest.raises(ApiError, match="Invalid response"):
        _get(200, "<html>Server error</html>")


@pytest.mark.parametrize("status", [400, 401, 403])
def test_rejected_keys_are_an_auth_error(status):
    with pytest.raises(AuthError):
        _get(status, "")


def test_server_error_is_an_api_error_not_auth():
    with pytest.raises(ApiError, match="HTTP 500"):
        _get(500, "")


def test_reversed_range_answer_is_just_empty():
    # What the live API returns for dateto before datefrom with valid keys.
    body = '{"Info":{"TotalNoRows":0,"NextPage":"None"},"UsageData":[]}'
    assert _get(200, body) == []


def _rows(*sums: float) -> list[HourlyStat]:
    start = datetime(2026, 11, 20, tzinfo=UTC)
    return [
        HourlyStat(start + timedelta(hours=h), 1000.0 + total, total)
        for h, total in enumerate(sums)
    ]


def test_stale_dips_get_the_previous_row():
    rows = _rows(1.0, 4.0, 3.0, 4.0, 6.0, 5.0, 6.0)
    assert stale_dips(rows) == [
        HourlyStat(rows[2].start, 1004.0, 4.0),
        HourlyStat(rows[5].start, 1006.0, 6.0),
    ]


def test_stale_dips_leaves_real_data_alone():
    assert stale_dips(_rows(1.0, 2.0, 2.0, 3.0)) == []
    assert stale_dips(_rows(5.0, 6.0, 0.0, 1.0, 2.0)) == []  # reset: stays low
    assert stale_dips(_rows(5.0, 6.0, 4.0)) == []  # can't tell yet
    assert stale_dips([]) == []
