import asyncio
import json
import traceback
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import aiohttp
import pytest
from hsveitur import api as api_mod
from hsveitur.api import ApiError, AuthError, HsVeiturClient, Reading, parse_response
from hsveitur.const import API_TIMEOUT_SECONDS, API_URL
from hsveitur.statistics import (
    HourlyStat,
    MeterEpoch,
    build_hourly_stats,
    detect_meter_reset,
    initial_baseline,
    migrate_state,
    stale_dips,
    stat_hour,
)

from tests.fake_http import FakeResponse, FakeSession

PAGE = json.loads((Path(__file__).parent / "fixtures" / "usage_page.json").read_text())


def test_parse_real_shape():
    total, on_page, readings = parse_response(PAGE)
    assert (total, on_page, len(readings)) == (3, 3, 3)
    assert readings[0].meter_id == "1000001"
    assert readings[0].delivery_point_name == "Example 1"


def test_parse_documented_wrapped_shape():
    total, _, readings = parse_response({"success": True, "values": PAGE})
    assert total == 3 and len(readings) == 3


def test_parse_skips_non_import_rows():
    page = json.loads(json.dumps(PAGE))
    page["UsageData"][0]["type"] = "A-"
    page["UsageData"][1]["type_data"] = "Kalt vatn"
    _, on_page, readings = parse_response(page)
    assert on_page == 3 and len(readings) == 1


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


def test_stats_out_of_order_same_hour_and_automatic_only_false():
    r1 = Reading(datetime(2026, 11, 20, 10, 10), "m1", "1", "A", 0.5, 10.5, "Sjálfvirkar mælingar")
    r2 = Reading(datetime(2026, 11, 20, 10, 50), "m1", "1", "A", 0.5, 11.0, "Sjálfvirkar mælingar")
    r3 = Reading(datetime(2026, 11, 20, 11, 0), "m1", "1", "A", 1.0, 12.0, "Handvirk")
    stats = build_hourly_stats([r2, r1, r3], 10.0)
    assert len(stats) == 1
    assert stats[0].state == 11.0
    all_stats = build_hourly_stats([r2, r1, r3], 10.0, automatic_only=False)
    assert [s.state for s in all_stats] == [11.0, 12.0]


def test_reading_lands_two_hours_earlier():
    # Seen in prod: an EV charger running from 17:00 shows up on the 19:00 row.
    assert stat_hour(datetime(2026, 11, 26, 19, 0)) == datetime(
        2026, 11, 26, 17, tzinfo=UTC
    )
    assert stat_hour(datetime(2026, 7, 7, 1, 30)) == datetime(
        2026, 7, 6, 23, tzinfo=UTC
    )
    # Non-UTC aware datetime is converted to UTC before subtracting the offset.
    plus_two = timezone(timedelta(hours=2))
    assert stat_hour(datetime(2026, 11, 26, 21, 0, tzinfo=plus_two)) == datetime(
        2026, 11, 26, 17, tzinfo=UTC
    )


def test_migrate_v1_forces_full_realigned_reimport():
    old = {
        "cursor": "2026-11-27T10:00:00",
        "backfilled_to": "2026-11-27T12:00:00",
        "baselines": {"1000001": 50048.4},
        "cost": {"1000001": {"segments": [[50048.4, 21.29]], "last_index": 50100.0}},
    }
    new = migrate_state(old, 1)
    assert new["cursor"] is None and "backfilled_to" not in new
    assert new["realign"] is True
    assert new["baselines"] == old["baselines"] and new["cost"] == old["cost"]
    assert old["cursor"] == "2026-11-27T10:00:00"  # input not mutated
    assert migrate_state(old, 2) == old


def _client(status: int, body: str) -> HsVeiturClient:
    return HsVeiturClient(FakeSession(status, body), "pub", "priv", "0000000000")


@pytest.mark.parametrize(
    "payload",
    [
        [],
        {"Info": {}, "UsageData": "oops"},
        {"Info": {}, "UsageData": ""},
        {"Info": {}, "UsageData": False},
        {"Info": {}, "UsageData": 0},
        {"Info": {}},  # missing UsageData
        {"Info": "bad", "UsageData": []},
        {"success": False, "values": None},
        {"success": False, "UsageData": []},
        {"success": True, "values": None},
    ],
)
def test_invalid_payload_is_an_api_error(payload):
    with pytest.raises(ApiError):
        parse_response(payload)


def test_malformed_row_and_null_fields_handled_safely():
    page = json.loads(json.dumps(PAGE))
    page["UsageData"][0]["date"] = "not a date"
    page["UsageData"][1].pop("meter_id")
    page["UsageData"][2]["delivery_point_name"] = None
    page["UsageData"][2]["delta_value"] = None
    page["UsageData"].extend(
        [
            "garbage",
            {**page["UsageData"][2], "meter_id": None},
            {**page["UsageData"][2], "meter_id": "   "},
            {**page["UsageData"][2], "index_value": float("nan")},
            {**page["UsageData"][2], "index_value": float("inf")},
            {**page["UsageData"][2], "index_value": True},
        ]
    )
    total, on_page, readings = parse_response(page)
    assert (total, on_page) == (3, 9)
    assert len(readings) == 1
    assert readings[0].time.hour == 2
    assert readings[0].delivery_point_name == ""
    assert readings[0].delta_value == 0.0


def _get(status: int, body: str):
    client = _client(status, body)
    return asyncio.run(
        client.get_readings(datetime(2026, 11, 20), datetime(2026, 11, 21))
    )


def test_html_body_is_an_api_error_without_leaking_body():
    secret = "SECRET_NEXTPAGE_TOKEN"
    with pytest.raises(ApiError, match="Invalid response") as exc_info:
        _get(200, f"<html>{secret}</html>")
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__suppress_context__ is True
    tb = "".join(traceback.format_exception(exc_info.value))
    assert secret not in tb


def test_client_error_does_not_leak_url_or_tokens_in_traceback():
    pub, priv, cid = "SECRET_PUB_KEY", "SECRET_PRIV_KEY", "9988776655"
    session = FakeSession(
        [
            aiohttp.ClientError(
                f"{API_URL}?public_token={pub}&private_token={priv}&customer_id={cid}"
            )
        ]
    )
    client = HsVeiturClient(session, pub, priv, cid)
    with pytest.raises(ApiError, match="Connection error \\(ClientError\\)") as exc_info:
        asyncio.run(client.get_readings(datetime(2026, 11, 20), datetime(2026, 11, 21)))
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__suppress_context__ is True
    tb = "".join(traceback.format_exception(exc_info.value))
    for secret in (pub, priv, cid, API_URL):
        assert secret not in tb


def test_timeout_error_suppresses_cause():
    client = HsVeiturClient(FakeSession([TimeoutError("timed out")]), "pub", "priv", "1")
    with pytest.raises(ApiError, match="Timed out") as exc_info:
        asyncio.run(client.validate(datetime(2026, 11, 20), datetime(2026, 11, 21)))
    assert exc_info.value.__cause__ is None


@pytest.mark.parametrize("status", [400, 401, 403])
def test_rejected_keys_are_an_auth_error(status):
    with pytest.raises(AuthError):
        _get(status, "")


def test_server_and_redirect_errors_are_api_errors():
    with pytest.raises(ApiError, match="HTTP 500"):
        _get(500, "")
    with pytest.raises(ApiError, match="HTTP 302"):
        _get(302, "")


def test_reversed_range_answer_is_just_empty():
    # What the live API returns for dateto before datefrom with valid keys.
    body = '{"Info":{"TotalNoRows":0,"NextPage":"None"},"UsageData":[]}'
    assert _get(200, body) == []


def test_request_params_no_redirects_and_validate():
    session = FakeSession(200, json.dumps(PAGE))
    client = HsVeiturClient(session, "pub", "priv", "0000000000")
    plus_one = timezone(timedelta(hours=1))
    asyncio.run(
        client.validate(
            datetime(2026, 11, 20, 1, 0, tzinfo=plus_one),
            datetime(2026, 11, 21, 1, 0, tzinfo=plus_one),
        )
    )
    assert len(session.calls) == 1
    call = session.calls[0]
    assert call["url"] == API_URL
    assert call["allow_redirects"] is False
    assert call["timeout"].total == API_TIMEOUT_SECONDS
    assert call["params"]["datefrom"] == "2026-11-20T00:00:00"
    assert call["params"]["dateto"] == "2026-11-21T00:00:00"
    assert call["params"]["page"] == "1"
    assert call["params"]["page_size"] == "1"


def test_pagination_handles_server_capped_pages_and_max_pages(monkeypatch):
    monkeypatch.setattr(api_mod, "CHUNK_DELAY_SECONDS", 0)
    monkeypatch.setattr(api_mod, "MAX_PAGES", 3)
    row = PAGE["UsageData"][0]
    row2 = PAGE["UsageData"][1]
    session = FakeSession(
        [
            FakeResponse(200, json.dumps({"Info": {"TotalNoRows": 3}, "UsageData": [row]})),
            FakeResponse(200, json.dumps({"Info": {"TotalNoRows": 3}, "UsageData": [row2]})),
            FakeResponse(200, json.dumps({"Info": {"TotalNoRows": 3}, "UsageData": []})),
        ]
    )
    client = HsVeiturClient(session, "pub", "priv", "0000000000")
    # Server returned 1 row per page even though page_size=100; must fetch page 2+.
    got = asyncio.run(
        client.get_readings(datetime(2026, 11, 20), datetime(2026, 11, 21), page_size=100)
    )
    assert len(got) == 2
    assert [c["params"]["page"] for c in session.calls] == ["1", "2", "3"]

    # Infinite loop protection via MAX_PAGES
    loop_session = FakeSession(
        [FakeResponse(200, json.dumps({"Info": {"TotalNoRows": 999}, "UsageData": [row]}))] * 5
    )
    loop_client = HsVeiturClient(loop_session, "pub", "priv", "0000000000")
    with pytest.raises(ApiError, match="pagination limit"):
        asyncio.run(
            loop_client.get_readings(datetime(2026, 11, 20), datetime(2026, 11, 21), page_size=10)
        )

    with pytest.raises(ValueError, match="page_size"):
        asyncio.run(
            loop_client.get_readings(datetime(2026, 11, 20), datetime(2026, 11, 21), page_size=0)
        )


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
    # Multi-row consecutive dip
    multi = _rows(1.0, 5.0, 2.0, 3.0, 6.0)
    assert stale_dips(multi) == [
        HourlyStat(multi[2].start, 1005.0, 5.0),
        HourlyStat(multi[3].start, 1005.0, 5.0),
    ]


def test_stale_dips_leaves_real_data_alone_unless_fix_trailing():
    assert stale_dips(_rows(1.0, 2.0, 2.0, 3.0)) == []
    assert stale_dips(_rows(5.0, 6.0, 0.0, 1.0, 2.0)) == []  # reset: stays low
    tail = _rows(5.0, 6.0, 4.0)
    assert stale_dips(tail) == []  # can't tell yet
    assert stale_dips(tail, fix_trailing=True) == [HourlyStat(tail[2].start, 1006.0, 6.0)]
    assert stale_dips([]) == []


def test_meter_reset_detection_and_idempotent_epochs():
    base_time = datetime(2026, 11, 20, 10, 0)
    batch = [
        Reading(base_time, "m1", "1", "A", 1.0, 1000.0, "Sjálfvirkar mælingar"),
        Reading(base_time + timedelta(hours=1), "m1", "1", "A", 2.0, 1002.0, "Sjálfvirkar mælingar"),
        Reading(base_time + timedelta(hours=2), "m1", "1", "A", 1.5, 1.5, "Sjálfvirkar mælingar"),
        Reading(base_time + timedelta(hours=3), "m1", "1", "A", 2.5, 4.0, "Sjálfvirkar mælingar"),
    ]
    baseline = initial_baseline(batch[0])  # 999.0
    epochs = detect_meter_reset(None, None, None, batch, baseline)
    assert epochs == [
        MeterEpoch(
            from_hour=stat_hour(batch[2].time),
            baseline=0.0,
            offset=3.0,
        )
    ]
    stats = build_hourly_stats(batch, baseline, epochs=epochs)
    assert [s.sum for s in stats] == [1.0, 3.0, 4.5, 7.0]
    # Overlapping re-import with the persisted epoch is idempotent and detects no new reset
    assert (
        detect_meter_reset(
            stat_hour(batch[3].time), batch[3].index_value, 7.0, batch, baseline, epochs
        )
        == []
    )
    assert build_hourly_stats(batch, baseline, epochs=epochs) == stats

    # Single-hour dip that immediately recovers is NOT treated as a reset
    glitch = [
        Reading(base_time, "m1", "1", "A", 1.0, 1000.0, "Sjálfvirkar mælingar"),
        Reading(base_time + timedelta(hours=1), "m1", "1", "A", 0.0, 995.0, "Sjálfvirkar mælingar"),
        Reading(base_time + timedelta(hours=2), "m1", "1", "A", 1.0, 1001.0, "Sjálfvirkar mælingar"),
    ]
    assert detect_meter_reset(None, None, None, glitch, 999.0) == []


def test_meter_reset_cross_poll_and_unconfirmed_dip_handling():
    base_time = datetime(2026, 11, 20, 10, 0)
    # Cross-poll: Poll 2 saw a single refurbished replacement reading (200 >= 0.1*1000),
    # advancing prev_hour to h11 / prev_index to 200; Poll 3 overlaps [h9..h12] and confirms.
    overlap_batch = [
        Reading(base_time - timedelta(hours=1), "m1", "1", "A", 1.0, 999.0, "Sjálfvirkar mælingar"),
        Reading(base_time, "m1", "1", "A", 1.0, 1000.0, "Sjálfvirkar mælingar"),
        Reading(base_time + timedelta(hours=1), "m1", "1", "A", 1.0, 200.0, "Sjálfvirkar mælingar"),
        Reading(base_time + timedelta(hours=2), "m1", "1", "A", 1.0, 201.0, "Sjálfvirkar mælingar"),
    ]
    epochs = detect_meter_reset(
        stat_hour(overlap_batch[2].time), 200.0, -798.0, overlap_batch, 998.0
    )
    assert epochs == [
        MeterEpoch(
            from_hour=stat_hour(overlap_batch[2].time),
            baseline=199.0,
            offset=2.0,
        )
    ]
    # Re-scanning the same batch once epoch is persisted finds no new reset
    assert (
        detect_meter_reset(
            stat_hour(overlap_batch[3].time), 201.0, 4.0, overlap_batch, 998.0, epochs
        )
        == []
    )

    # Unconfirmed dip before real reset does not drop cur_index / cur_sum
    dipped_then_reset = [
        Reading(base_time, "m1", "1", "A", 1.0, 1000.0, "Sjálfvirkar mælingar"),
        Reading(base_time + timedelta(hours=1), "m1", "1", "A", 0.0, 500.0, "Sjálfvirkar mælingar"),
        Reading(base_time + timedelta(hours=2), "m1", "1", "A", 2.0, 2.0, "Sjálfvirkar mælingar"),
        Reading(base_time + timedelta(hours=3), "m1", "1", "A", 1.0, 3.0, "Sjálfvirkar mælingar"),
    ]
    dipped_epochs = detect_meter_reset(None, None, None, dipped_then_reset, 999.0)
    assert dipped_epochs == [
        MeterEpoch(
            from_hour=stat_hour(dipped_then_reset[2].time),
            baseline=0.0,
            offset=1.0,  # kept 1000 - 999 = 1.0, NOT lowered by unconfirmed 500!
        )
    ]

    # Two resets in the same batch accumulate both offsets accurately
    two_resets = [
        Reading(base_time, "m1", "1", "A", 1.0, 1000.0, "Sjálfvirkar mælingar"),
        Reading(base_time + timedelta(hours=1), "m1", "1", "A", 2.0, 1002.0, "Sjálfvirkar mælingar"),
        Reading(base_time + timedelta(hours=2), "m1", "1", "A", 1.0, 1.0, "Sjálfvirkar mælingar"),
        Reading(base_time + timedelta(hours=3), "m1", "1", "A", 3.0, 4.0, "Sjálfvirkar mælingar"),
        Reading(base_time + timedelta(hours=4), "m1", "1", "A", 0.5, 0.5, "Sjálfvirkar mælingar"),
        Reading(base_time + timedelta(hours=5), "m1", "1", "A", 1.5, 2.0, "Sjálfvirkar mælingar"),
    ]
    two_epochs = detect_meter_reset(None, None, None, two_resets, 999.0)
    assert two_epochs == [
        MeterEpoch(from_hour=stat_hour(two_resets[2].time), baseline=0.0, offset=3.0),
        MeterEpoch(from_hour=stat_hour(two_resets[4].time), baseline=0.0, offset=7.0),
    ]
    assert [s.sum for s in build_hourly_stats(two_resets, 999.0, epochs=two_epochs)] == [
        1.0,
        3.0,
        4.0,
        7.0,
        7.5,
        9.0,
    ]
