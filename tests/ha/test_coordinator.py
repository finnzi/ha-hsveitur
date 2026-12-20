"""Coordinator tests against a real (in-memory) recorder. Container only."""

import pytest

pytest.importorskip("homeassistant")

import asyncio
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from unittest.mock import patch

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    statistics_during_period,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import UpdateFailed
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)

from custom_components.hsveitur import async_remove_entry
from custom_components.hsveitur.api import (
    AUTOMATIC_SOURCE,
    ApiError,
    AuthError,
    Reading,
)
from custom_components.hsveitur.const import (
    CONF_BACKFILL_MONTHS,
    CONF_CUSTOMER_ID,
    CONF_ENERGY_RATE,
    CONF_GRID_RATE,
    CONF_INCLUDE_VAT,
    CONF_PRIVATE_KEY,
    CONF_PUBLIC_KEY,
    DOMAIN,
    RETRY_BACKOFF_INITIAL,
    UPDATE_INTERVAL,
)
from custom_components.hsveitur.coordinator import (
    ALIGNED_KEY,
    HsVeiturCoordinator,
    store_key,
)

METER = "1000001"
DAY = datetime(2026, 11, 20)
NOW = DAY + timedelta(days=5)
ENERGY = f"{DOMAIN}:energy_{METER}"
COST = f"{DOMAIN}:cost_{METER}"


@pytest.fixture(autouse=True)
def freeze_coordinator_clock(monkeypatch):
    """Freeze coordinator wall clock so tests never depend on real date."""
    monkeypatch.setattr("custom_components.hsveitur.coordinator._utcnow", lambda: NOW)
    monkeypatch.setattr(
        "custom_components.hsveitur.coordinator.CHUNK_DELAY_SECONDS", 0
    )


def readings(hours: range, kwh_per_hour: float = 1.0) -> list[Reading]:
    """Automatic readings dated DAY + h; the index rises by kwh_per_hour each hour."""
    return [
        Reading(
            time=DAY + timedelta(hours=h),
            meter_id=METER,
            delivery_point_id="1",
            delivery_point_name="Example 1",
            delta_value=kwh_per_hour,
            index_value=1000.0 + kwh_per_hour * h,
            data_source=AUTOMATIC_SOURCE,
        )
        for h in hours
    ]


class FakeClient:
    """Returns whatever the test put in `next`, regardless of the date range."""

    def __init__(self) -> None:
        self.next: list[Reading] = []
        self.starts: list[datetime] = []
        self.ends: list[datetime] = []

    async def get_readings(self, start: datetime, end: datetime) -> list[Reading]:
        self.starts.append(start)
        self.ends.append(end)
        return self.next


def make_entry(
    hass: HomeAssistant, rate: float | None, backfill_months: int = 0
) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        data={
            CONF_PUBLIC_KEY: "pub",
            CONF_PRIVATE_KEY: "priv",
            CONF_CUSTOMER_ID: "0000000000",
            CONF_BACKFILL_MONTHS: backfill_months,
        },
        options=options(rate),
    )
    entry.add_to_hass(hass)
    return entry


def options(rate: float | None) -> dict:
    if rate is None:
        return {CONF_INCLUDE_VAT: False}
    return {CONF_GRID_RATE: rate, CONF_INCLUDE_VAT: False}


async def poll(hass: HomeAssistant, coordinator, rows: list[Reading]) -> None:
    coordinator._client.next = rows
    coordinator.data = await coordinator._async_update_data()
    await async_wait_recording_done(hass)


async def hourly(hass: HomeAssistant, statistic_id: str) -> dict[int, dict]:
    """Rows keyed by hour offset from DAY (UTC)."""
    rows = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        DAY.replace(tzinfo=UTC) - timedelta(days=1),
        None,
        {statistic_id},
        "hour",
        None,
        {"state", "sum"},
    )
    day = DAY.replace(tzinfo=UTC).timestamp()
    return {int((r["start"] - day) // 3600): r for r in rows.get(statistic_id, [])}


def per_hour(rows: dict[int, dict]) -> dict[int, float]:
    hours = sorted(rows)
    return {h: round(rows[h]["sum"] - rows[p]["sum"], 4) for p, h in pairwise(hours)}


async def test_cost_off_then_on_prices_the_gap_hour_by_hour(
    recorder_mock, hass: HomeAssistant
) -> None:
    entry = make_entry(hass, rate=10.0)
    coordinator = HsVeiturCoordinator(hass, entry, FakeClient())

    await poll(hass, coordinator, readings(range(4)))
    hass.config_entries.async_update_entry(entry, options=options(None))
    await poll(hass, coordinator, readings(range(2, 10)))  # cost off: energy only
    hass.config_entries.async_update_entry(entry, options=options(20.0))
    await poll(hass, coordinator, readings(range(8, 12)))  # only the recent overlap

    cost = per_hour(await hourly(hass, COST))
    # Stat hours are 2 h before the row dates. Up to row 3 (hour 1) at 10 ISK/kWh,
    # every later hour at 20, including the gap rows 4-7 that came from the recorder.
    assert cost == {h: 10.0 for h in range(-1, 2)} | {h: 20.0 for h in range(2, 10)}
    energy = per_hour(await hourly(hass, ENERGY))
    assert energy == {h: 1.0 for h in range(-1, 10)}


async def test_readd_continues_existing_statistics(
    recorder_mock, hass: HomeAssistant, hass_storage
) -> None:
    old_entry = make_entry(hass, rate=10.0)
    old = HsVeiturCoordinator(hass, old_entry, FakeClient())
    await poll(hass, old, readings(range(6)))
    energy_before = await hourly(hass, ENERGY)
    cost_before = await hourly(hass, COST)

    # Remove and re-add: the Store is deleted, the recorder keeps the statistics.
    assert store_key(old_entry.entry_id) in hass_storage
    await async_remove_entry(hass, old_entry)
    assert store_key(old_entry.entry_id) not in hass_storage
    entry = make_entry(hass, rate=20.0)
    new = HsVeiturCoordinator(hass, entry, FakeClient())
    # The new backfill overlaps the old hours but doesn't reach the first reading,
    # so the baseline can't be re-derived from the data and must come from the recorder.
    await poll(hass, new, readings(range(3, 9)))

    energy = await hourly(hass, ENERGY)
    for hour, row in energy_before.items():
        assert energy[hour]["sum"] == row["sum"]  # same baseline, same sums
    assert per_hour(energy) == {h: 1.0 for h in range(-1, 7)}

    cost = await hourly(hass, COST)
    for hour, row in cost_before.items():
        assert cost[hour]["sum"] == row["sum"]  # priced history is kept
    # Old hours at 10 ISK/kWh, the new ones continue on top at 20.
    assert per_hour(cost) == {h: 10.0 for h in range(-1, 4)} | {
        h: 20.0 for h in range(4, 7)
    }


async def test_readd_over_aligned_statistics_fetches_only_the_window(
    recorder_mock, hass: HomeAssistant
) -> None:
    old_entry = make_entry(hass, rate=None)
    await poll(
        hass, HsVeiturCoordinator(hass, old_entry, FakeClient()), readings(range(6))
    )
    await async_remove_entry(hass, old_entry)

    client = FakeClient()
    new = HsVeiturCoordinator(hass, make_entry(hass, rate=None), client)
    await poll(hass, new, readings(range(3, 9)))

    # This version wrote them, so they are already at the right hours: no going
    # back to the oldest hour, just the configured window (0 months = 2 days).
    assert client.starts[0] == NOW - timedelta(days=2)
    energy = await hourly(hass, ENERGY)
    assert per_hour(energy) == {h: 1.0 for h in range(-1, 7)}


async def add_v1_energy(hass: HomeAssistant, hours=range(6)) -> None:
    """What version 0.2.0 left behind: each row dated T filed under hour T."""
    async_add_external_statistics(
        hass,
        StatisticMetaData(
            has_sum=True,
            mean_type=StatisticMeanType.NONE,
            name="HS Veitur Example 1",
            source=DOMAIN,
            statistic_id=ENERGY,
            unit_class="energy",
            unit_of_measurement="kWh",
        ),
        [
            StatisticData(
                start=(DAY + timedelta(hours=h)).replace(tzinfo=UTC),
                state=1000.0 + h,
                sum=1.0 + h,
            )
            for h in hours
        ],
    )
    await async_wait_recording_done(hass)


async def test_v1_store_reimports_history_two_hours_earlier(
    recorder_mock, hass: HomeAssistant, hass_storage
) -> None:
    await add_v1_energy(hass)
    entry = make_entry(hass, rate=None)
    hass_storage[store_key(entry.entry_id)] = {
        "version": 1,
        "minor_version": 1,
        "key": store_key(entry.entry_id),
        "data": {
            "cursor": (DAY + timedelta(hours=5)).isoformat(),
            "baselines": {METER: 999.0},
        },
    }
    client = FakeClient()
    coordinator = HsVeiturCoordinator(hass, entry, client)
    await poll(hass, coordinator, readings(range(6)))

    # The fetch went back to the oldest imported hour, not just the last 2 days.
    assert client.starts[0] == DAY
    energy = await hourly(hass, ENERGY)
    # Row h now closes hour h - 2, with the same sums as before.
    for h in range(6):
        assert energy[h - 2]["sum"] == 1.0 + h
    # The 2 newest old hours are flattened rather than left with higher, older sums.
    assert energy[4]["sum"] == energy[5]["sum"] == 6.0
    assert all(kwh >= 0 for kwh in per_hour(energy).values())
    saved = hass_storage[store_key(entry.entry_id)]
    assert saved["version"] == 2
    assert "realign" not in saved["data"] and saved["data"]["cursor"]
    assert saved["data"]["baselines"] == {METER: 999.0}
    # Marked as aligned only now, so a later re-add won't shift them again.
    assert hass_storage[ALIGNED_KEY]["data"]["ids"] == [ENERGY]


async def test_readd_over_v1_statistics_realigns_them(
    recorder_mock, hass: HomeAssistant
) -> None:
    # Removed on 0.2.0, re-added on this version: no Store, old 2 h late rows.
    await add_v1_energy(hass)
    client = FakeClient()
    coordinator = HsVeiturCoordinator(hass, make_entry(hass, rate=None), client)
    await poll(hass, coordinator, readings(range(6)))

    assert client.starts[0] == DAY  # the exact oldest hour, not the month start
    energy = await hourly(hass, ENERGY)
    for h in range(6):
        assert energy[h - 2]["sum"] == 1.0 + h
    assert all(kwh >= 0 for kwh in per_hour(energy).values())


async def add_v1_cost(hass: HomeAssistant, hours=range(6)) -> None:
    """0.2.0's cost rows next to add_v1_energy: 10 ISK/kWh, also filed 2 h late."""
    async_add_external_statistics(
        hass,
        StatisticMetaData(
            has_sum=True,
            mean_type=StatisticMeanType.NONE,
            name="HS Veitur Example 1 cost",
            source=DOMAIN,
            statistic_id=COST,
            unit_class=None,
            unit_of_measurement="ISK",
        ),
        [
            StatisticData(
                start=(DAY + timedelta(hours=h)).replace(tzinfo=UTC),
                state=10.0 * (1 + h),
                sum=10.0 * (1 + h),
            )
            for h in hours
        ],
    )
    await async_wait_recording_done(hass)


async def test_readd_over_v1_statistics_realigns_cost(
    recorder_mock, hass: HomeAssistant
) -> None:
    await add_v1_energy(hass)
    await add_v1_cost(hass)
    coordinator = HsVeiturCoordinator(hass, make_entry(hass, rate=20.0), FakeClient())
    await poll(hass, coordinator, readings(range(9)))

    cost = await hourly(hass, COST)
    # The old cost rows moved 2 h earlier with the energy, sums unchanged...
    for h in range(4):
        assert cost[h - 2]["sum"] == 10.0 * (1 + h)
    # ...and every hour after the last old one (row 5, now hour 3) is priced at the
    # new rate on top: no hour lost or doubled at the seam.
    assert per_hour(cost) == {h: 10.0 for h in range(-1, 4)} | {
        h: 20.0 for h in range(4, 7)
    }
    assert per_hour(await hourly(hass, ENERGY)) == {h: 1.0 for h in range(-1, 7)}


async def test_readd_over_v1_statistics_with_cost_off_then_on(
    recorder_mock, hass: HomeAssistant
) -> None:
    await add_v1_energy(hass)
    await add_v1_cost(hass)
    entry = make_entry(hass, rate=None)
    coordinator = HsVeiturCoordinator(hass, entry, FakeClient())
    await poll(hass, coordinator, readings(range(9)))
    cost = await hourly(hass, COST)
    assert all(kwh >= 0 for kwh in per_hour(cost).values())

    hass.config_entries.async_update_entry(entry, options=options(20.0))
    await poll(hass, coordinator, readings(range(8, 10)))  # only the recent overlap

    # Realigned while cost was off; once on, the hours since the last old one are
    # priced from the recorder's (realigned) energy rows.
    assert per_hour(await hourly(hass, COST)) == {h: 10.0 for h in range(-1, 4)} | {
        h: 20.0 for h in range(4, 8)
    }


async def test_realign_leaves_other_meters_cost_alone(
    recorder_mock, hass: HomeAssistant
) -> None:
    # 0.2.0 rows for this meter and for another account's meter, not re-added.
    await add_v1_energy(hass)
    await add_v1_cost(hass)
    other = "9999999"
    async_add_external_statistics(
        hass,
        StatisticMetaData(
            has_sum=True,
            mean_type=StatisticMeanType.NONE,
            name="HS Veitur Example 2 cost",
            source=DOMAIN,
            statistic_id=f"{DOMAIN}:cost_{other}",
            unit_class=None,
            unit_of_measurement="ISK",
        ),
        [
            StatisticData(
                start=(DAY + timedelta(hours=h)).replace(tzinfo=UTC),
                state=5.0 * h,
                sum=5.0 * h,
            )
            for h in range(3)
        ],
    )
    async_add_external_statistics(
        hass,
        StatisticMetaData(
            has_sum=True,
            mean_type=StatisticMeanType.NONE,
            name="HS Veitur Example 2",
            source=DOMAIN,
            statistic_id=f"{DOMAIN}:energy_{other}",
            unit_class="energy",
            unit_of_measurement="kWh",
        ),
        [
            StatisticData(
                start=(DAY + timedelta(hours=h)).replace(tzinfo=UTC),
                state=50.0 + h,
                sum=float(h),
            )
            for h in range(3)
        ],
    )
    await async_wait_recording_done(hass)
    coordinator = HsVeiturCoordinator(hass, make_entry(hass, rate=20.0), FakeClient())
    await poll(hass, coordinator, readings(range(9)))

    # Only this entry's meter is realigned; the other one keeps its hours.
    assert {
        h: r["sum"] for h, r in (await hourly(hass, f"{DOMAIN}:cost_{other}")).items()
    } == {
        0: 0.0,
        1: 5.0,
        2: 10.0,
    }
    assert cost_hours_ok(await hourly(hass, COST))


def cost_hours_ok(cost: dict[int, dict]) -> bool:
    return per_hour(cost) == {h: 10.0 for h in range(-1, 4)} | {
        h: 20.0 for h in range(4, 7)
    }


async def test_readd_prices_first_new_hour_without_energy_row(
    recorder_mock, hass: HomeAssistant
) -> None:
    # A cost statistic ends at hour 1 (500 ISK), but there is no energy row then.
    async_add_external_statistics(
        hass,
        StatisticMetaData(
            has_sum=True,
            mean_type=StatisticMeanType.NONE,
            name="HS Veitur Example 1 cost",
            source=DOMAIN,
            statistic_id=COST,
            unit_class=None,
            unit_of_measurement="ISK",
        ),
        [
            StatisticData(
                start=(DAY + timedelta(hours=1)).replace(tzinfo=UTC),
                state=500.0,
                sum=500.0,
            )
        ],
    )
    await async_wait_recording_done(hass)
    coordinator = HsVeiturCoordinator(hass, make_entry(hass, rate=10.0), FakeClient())
    await poll(hass, coordinator, readings(range(4, 7)))  # stat hours 2-4 only

    cost = await hourly(hass, COST)
    assert cost[1]["sum"] == 500.0  # kept
    # Every new hour, the first one included, is priced: 1 kWh x 10 ISK.
    assert per_hour(cost) == {2: 10.0, 3: 10.0, 4: 10.0}


# Readings with a hole: nothing for hours 4-6. Re-filing each row 2 h earlier leaves
# old rows at hours 2-3 (and 8-9) with no new row to overwrite them.
GAPPY = [0, 1, 2, 3, 7, 8, 9]


def assert_repaired(rows: dict[int, dict], last_sum: float) -> None:
    assert all(kwh >= 0 for kwh in per_hour(rows).values()), per_hour(rows)
    assert rows[max(rows)]["sum"] == last_sum


async def test_readd_over_v1_statistics_with_gaps_has_no_negative_hours(
    recorder_mock, hass: HomeAssistant
) -> None:
    await add_v1_energy(hass, GAPPY)
    await add_v1_cost(hass, GAPPY)
    coordinator = HsVeiturCoordinator(hass, make_entry(hass, rate=10.0), FakeClient())
    await poll(hass, coordinator, readings(GAPPY))

    energy = await hourly(hass, ENERGY)
    assert_repaired(energy, 10.0)
    # The leftover at hour 2 shows the newest value before it (the row at hour 1).
    assert energy[2]["sum"] == energy[2 - 1]["sum"] == 4.0
    assert energy[2]["state"] == energy[1]["state"]
    assert_repaired(await hourly(hass, COST), 100.0)


async def test_v1_store_with_gaps_has_no_negative_hours(
    recorder_mock, hass: HomeAssistant, hass_storage
) -> None:
    await add_v1_energy(hass, GAPPY)
    await add_v1_cost(hass, GAPPY)
    entry = make_entry(hass, rate=10.0)
    hass_storage[store_key(entry.entry_id)] = {
        "version": 1,
        "minor_version": 1,
        "key": store_key(entry.entry_id),
        "data": {
            "cursor": (DAY + timedelta(hours=9)).isoformat(),
            "baselines": {METER: 999.0},
            "cost": {METER: {"segments": [[999.0, 10.0]], "last_index": 1009.0}},
        },
    }
    coordinator = HsVeiturCoordinator(hass, entry, FakeClient())
    await poll(hass, coordinator, readings(GAPPY))

    assert_repaired(await hourly(hass, ENERGY), 10.0)
    assert_repaired(await hourly(hass, COST), 100.0)


async def test_dips_left_by_0_3_0_are_repaired_once_without_refetching(
    recorder_mock, hass: HomeAssistant, hass_storage
) -> None:
    # What 0.3.0 left behind: aligned statistics with a leftover row at hour 2.
    sums = {0: 1.0, 1: 4.0, 2: 3.0, 3: 4.0, 5: 6.0}
    async_add_external_statistics(
        hass,
        StatisticMetaData(
            has_sum=True,
            mean_type=StatisticMeanType.NONE,
            name="HS Veitur Example 1",
            source=DOMAIN,
            statistic_id=ENERGY,
            unit_class="energy",
            unit_of_measurement="kWh",
        ),
        [
            StatisticData(
                start=(DAY + timedelta(hours=h)).replace(tzinfo=UTC),
                state=999.0 + total,
                sum=total,
            )
            for h, total in sums.items()
        ],
    )
    await async_wait_recording_done(hass)
    hass_storage[ALIGNED_KEY] = {
        "version": 1,
        "minor_version": 1,
        "key": ALIGNED_KEY,
        "data": {"ids": [ENERGY]},
    }
    entry = make_entry(hass, rate=None)
    cursor = DAY + timedelta(hours=7)
    hass_storage[store_key(entry.entry_id)] = {
        "version": 2,
        "minor_version": 1,
        "key": store_key(entry.entry_id),
        "data": {"cursor": cursor.isoformat(), "baselines": {METER: 999.0}},
    }
    client = FakeClient()
    coordinator = HsVeiturCoordinator(hass, entry, client)
    repair_calls = 0
    orig_repair = coordinator._repair_dips

    async def spy_repair(*args, **kwargs):
        nonlocal repair_calls
        repair_calls += 1
        return await orig_repair(*args, **kwargs)

    coordinator._repair_dips = spy_repair
    await poll(hass, coordinator, [])

    assert client.starts[0] == cursor - timedelta(days=2)  # no re-import
    energy = await hourly(hass, ENERGY)
    assert {h: r["sum"] for h, r in energy.items()} == sums | {2: 4.0}
    assert energy[2]["state"] == 1003.0
    assert hass_storage[store_key(entry.entry_id)]["data"]["repaired"] is True
    assert repair_calls == 1

    # Second poll must NOT re-scan or repair dips again.
    await poll(hass, coordinator, [])
    assert repair_calls == 1


async def test_non_automatic_readings_do_not_advance_cursor_or_latest(
    recorder_mock, hass: HomeAssistant, hass_storage
) -> None:
    entry = make_entry(hass, rate=None)
    coordinator = HsVeiturCoordinator(hass, entry, FakeClient())
    auto_row = readings(range(1))[0]
    manual_future = Reading(
        time=DAY + timedelta(days=4),
        meter_id=METER,
        delivery_point_id="1",
        delivery_point_name="Example 1",
        delta_value=10.0,
        index_value=1010.0,
        data_source="Handvirk aflestur",
    )
    await poll(hass, coordinator, [auto_row, manual_future])

    assert coordinator.data[METER] == auto_row
    saved = hass_storage[store_key(entry.entry_id)]["data"]
    assert saved["cursor"] == auto_row.time.isoformat()


async def test_auth_error_and_api_error_backoff_via_async_refresh(
    recorder_mock, hass: HomeAssistant, enable_custom_integrations
) -> None:
    class FailingClient:
        def __init__(self) -> None:
            self.exc: Exception | None = None

        async def get_readings(self, start: datetime, end: datetime) -> list[Reading]:
            if self.exc:
                raise self.exc
            return readings(range(2))

    client = FailingClient()
    entry = make_entry(hass, rate=None)
    coordinator = HsVeiturCoordinator(hass, entry, client)

    client.exc = ApiError("boom")
    await coordinator.async_refresh()
    assert coordinator.last_update_success is False
    assert isinstance(coordinator.last_exception, UpdateFailed)
    assert coordinator.update_interval == RETRY_BACKOFF_INITIAL

    await coordinator.async_refresh()
    assert coordinator.update_interval == RETRY_BACKOFF_INITIAL * 3

    # Many consecutive failures stay capped at UPDATE_INTERVAL without OverflowError.
    coordinator._consecutive_failures = 29
    await coordinator.async_refresh()
    assert coordinator.update_interval == UPDATE_INTERVAL

    client.exc = None
    await coordinator.async_refresh()
    await async_wait_recording_done(hass)
    assert coordinator.last_update_success is True
    assert coordinator.update_interval == UPDATE_INTERVAL

    client.exc = AuthError("bad keys")
    await coordinator.async_refresh()
    assert coordinator.last_update_success is False
    assert isinstance(coordinator.last_exception, ConfigEntryAuthFailed)


async def test_concurrent_refresh_lock_serializes_polls(
    recorder_mock, hass: HomeAssistant
) -> None:
    in_flight = 0
    max_in_flight = 0
    entered = asyncio.Event()
    release = asyncio.Event()

    class SlowClient:
        async def get_readings(self, start: datetime, end: datetime) -> list[Reading]:
            nonlocal in_flight, max_in_flight
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
            entered.set()
            await release.wait()
            in_flight -= 1
            return readings(range(2))

    coordinator = HsVeiturCoordinator(hass, make_entry(hass, rate=None), SlowClient())
    t1 = asyncio.create_task(coordinator._async_update_data())
    await entered.wait()
    t2 = asyncio.create_task(coordinator._async_update_data())
    await asyncio.sleep(0)
    assert in_flight == 1
    release.set()
    await asyncio.gather(t1, t2)
    await async_wait_recording_done(hass)
    assert max_in_flight == 1


async def test_multi_chunk_backfill_and_interrupted_resume(
    recorder_mock, hass: HomeAssistant, hass_storage
) -> None:
    class ChunkedClient:
        def __init__(self) -> None:
            self.ranges: list[tuple[datetime, datetime]] = []
            self.fail_call: int | None = 2

        async def get_readings(self, start: datetime, end: datetime) -> list[Reading]:
            self.ranges.append((start, end))
            if len(self.ranges) == self.fail_call:
                raise ApiError("chunk 2 timeout")
            return []

    client = ChunkedClient()
    entry = make_entry(hass, rate=None, backfill_months=18)
    coordinator = HsVeiturCoordinator(hass, entry, client)

    with pytest.raises(UpdateFailed):
        await coordinator._async_update_data()

    first_end = client.ranges[0][1]
    assert len(client.ranges) == 2
    saved = hass_storage[store_key(entry.entry_id)]["data"]
    assert saved["backfilled_to"] == first_end.isoformat()

    # Next poll resumes from first_end - OVERLAP rather than restarting 18 months back.
    client.fail_call = None
    await coordinator._async_update_data()
    assert client.ranges[2][0] == first_end - timedelta(days=2)


async def test_interrupted_multi_chunk_realign_resumes_without_restarting(
    recorder_mock, hass: HomeAssistant, hass_storage
) -> None:
    old_start = NOW - timedelta(days=450)
    async_add_external_statistics(
        hass,
        StatisticMetaData(
            has_sum=True,
            mean_type=StatisticMeanType.NONE,
            name="HS Veitur Example 1",
            source=DOMAIN,
            statistic_id=ENERGY,
            unit_class="energy",
            unit_of_measurement="kWh",
        ),
        [
            StatisticData(
                start=old_start.replace(tzinfo=UTC),
                state=100.0,
                sum=1.0,
            )
        ],
    )
    await async_wait_recording_done(hass)

    class RealignClient:
        def __init__(self) -> None:
            self.starts: list[datetime] = []
            self.fail_on: int | None = 2

        async def get_readings(self, start: datetime, end: datetime) -> list[Reading]:
            self.starts.append(start)
            if len(self.starts) == self.fail_on:
                raise ApiError("chunk 2 failed")
            return []

    client = RealignClient()
    entry = make_entry(hass, rate=None)
    coordinator = HsVeiturCoordinator(hass, entry, client)

    with pytest.raises(UpdateFailed):
        await coordinator._async_update_data()

    assert client.starts[0] == old_start
    saved = hass_storage[store_key(entry.entry_id)]["data"]
    assert saved["realign"] is True
    assert saved["realign_from"] == (old_start + timedelta(days=365)).isoformat()

    client.fail_on = None
    await coordinator._async_update_data()
    # Resumes near chunk 2, NOT back at old_start (450 days ago).
    assert client.starts[2] == old_start + timedelta(days=363)
    saved_after = hass_storage[store_key(entry.entry_id)]["data"]
    assert "realign" not in saved_after and "realign_from" not in saved_after


async def test_cached_latest_restored_on_restart(
    recorder_mock, hass: HomeAssistant
) -> None:
    entry = make_entry(hass, rate=None)
    first = HsVeiturCoordinator(hass, entry, FakeClient())
    await poll(hass, first, readings(range(3)))

    restarted = HsVeiturCoordinator(hass, entry, FakeClient())
    assert restarted.data is None
    await restarted.async_load_cached_data()
    assert restarted.data is not None
    assert restarted.data[METER].index_value == 1002.0


async def test_cost_energy_rate_vat_legacy_gap_and_empty_write_skipped(
    recorder_mock, hass: HomeAssistant, hass_storage
) -> None:
    entry = make_entry(hass, rate=None)
    # 1) Cost off for hours 2-3 while energy keeps importing
    await poll(hass, HsVeiturCoordinator(hass, entry, FakeClient()), readings(range(4)))

    hass.config_entries.async_update_entry(
        entry,
        options={CONF_GRID_RATE: 5.0, CONF_ENERGY_RATE: 5.0, CONF_INCLUDE_VAT: True},
    )
    coordinator = HsVeiturCoordinator(hass, entry, FakeClient())
    await poll(hass, coordinator, readings(range(2)))  # priced up to stat hour -1 (1001)

    # Turn cost off for hours 2-3 (stat hours 0-1), then turn back on and remove last_hour
    hass.config_entries.async_update_entry(entry, options=options(None))
    await poll(hass, coordinator, readings(range(4)))
    hass.config_entries.async_update_entry(
        entry,
        options={CONF_GRID_RATE: 5.0, CONF_ENERGY_RATE: 5.0, CONF_INCLUDE_VAT: True},
    )
    stored = hass_storage[store_key(entry.entry_id)]["data"]
    stored["cost"][METER].pop("last_hour", None)
    coordinator._state = None

    # Fetch readings starting above last_index (1001) so has_gap is True with last_hour=None.
    await poll(hass, coordinator, readings(range(4, 6)))
    cost = per_hour(await hourly(hass, COST))
    # Every hour 0..3 is priced at 10 * 1.24 = 12.4 ISK/kWh via _gap_stats fallback.
    assert cost == {-1: 12.4, 0: 12.4, 1: 12.4, 2: 12.4, 3: 12.4}

    # Pre-floor readings must not write cost or corrupt cost["last_index"].
    stored = hass_storage[store_key(entry.entry_id)]["data"]
    last_index_before = stored["cost"][METER]["last_index"]
    stored["cost"][METER]["floor"] = (
        (DAY + timedelta(hours=10)).replace(tzinfo=UTC).isoformat()
    )
    coordinator._state = None

    with patch(
        "custom_components.hsveitur.coordinator.async_add_external_statistics"
    ) as add_stats:
        await poll(hass, coordinator, readings(range(4)))
        assert add_stats.call_count == 1
        assert add_stats.call_args.args[1]["statistic_id"] == ENERGY
    assert (
        hass_storage[store_key(entry.entry_id)]["data"]["cost"][METER]["last_index"]
        == last_index_before
    )


async def test_sanitized_non_numeric_meter_id_and_rollover(
    recorder_mock, hass: HomeAssistant
) -> None:
    slug_meter = "AB-12 3"
    slug_energy = f"{DOMAIN}:energy_ab_12_3"
    slug_cost = f"{DOMAIN}:cost_ab_12_3"

    def custom_readings(hours: range, base_idx: float) -> list[Reading]:
        return [
            Reading(
                time=DAY + timedelta(hours=h),
                meter_id=slug_meter,
                delivery_point_id="1",
                delivery_point_name="",
                delta_value=1.0,
                index_value=base_idx + (h - hours.start + 1),
                data_source=AUTOMATIC_SOURCE,
            )
            for h in hours
        ]

    entry = make_entry(hass, rate=10.0)
    coordinator = HsVeiturCoordinator(hass, entry, FakeClient())
    await poll(hass, coordinator, custom_readings(range(3), 1000.0))

    # Meter replaced/reset to 0 at hour 3, rising to 1.0, 2.0.
    reset_batch = [
        Reading(
            time=DAY + timedelta(hours=3),
            meter_id=slug_meter,
            delivery_point_id="1",
            delivery_point_name="",
            delta_value=1.0,
            index_value=1.0,
            data_source=AUTOMATIC_SOURCE,
        ),
        Reading(
            time=DAY + timedelta(hours=4),
            meter_id=slug_meter,
            delivery_point_id="1",
            delivery_point_name="",
            delta_value=1.0,
            index_value=2.0,
            data_source=AUTOMATIC_SOURCE,
        ),
    ]
    await poll(hass, coordinator, reset_batch)

    energy = await hourly(hass, slug_energy)
    assert per_hour(energy) == {-1: 1.0, 0: 1.0, 1: 1.0, 2: 1.0}
    cost = await hourly(hass, slug_cost)
    assert per_hour(cost) == {-1: 10.0, 0: 10.0, 1: 10.0, 2: 10.0}

    # Pre-floor overlap after rollover must not raise cost["last_index"] back to 1003.0.
    await poll(hass, coordinator, custom_readings(range(3), 1000.0))
    assert coordinator._state["cost"][slug_meter]["last_index"] == 2.0
