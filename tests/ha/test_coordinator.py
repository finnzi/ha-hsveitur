"""Coordinator tests against a real (in-memory) recorder. Container only."""

import pytest

pytest.importorskip("homeassistant")

from datetime import UTC, datetime, timedelta
from itertools import pairwise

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
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)

from custom_components.hsveitur import async_remove_entry
from custom_components.hsveitur.api import AUTOMATIC_SOURCE, Reading
from custom_components.hsveitur.const import (
    CONF_BACKFILL_MONTHS,
    CONF_CUSTOMER_ID,
    CONF_GRID_RATE,
    CONF_INCLUDE_VAT,
    CONF_PRIVATE_KEY,
    CONF_PUBLIC_KEY,
    DOMAIN,
)
from custom_components.hsveitur.coordinator import (
    ALIGNED_KEY,
    HsVeiturCoordinator,
    store_key,
)

METER = "7021613"
DAY = datetime(2026, 11, 20)
ENERGY = f"{DOMAIN}:energy_{METER}"
COST = f"{DOMAIN}:cost_{METER}"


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

    async def get_readings(self, start: datetime, end: datetime) -> list[Reading]:
        self.starts.append(start)
        return self.next


def make_entry(hass: HomeAssistant, rate: float | None) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_PUBLIC_KEY: "pub",
            CONF_PRIVATE_KEY: "priv",
            CONF_CUSTOMER_ID: "0000000000",
            CONF_BACKFILL_MONTHS: 0,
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
    assert client.starts[0] > DAY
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
    assert client.starts[0] <= DAY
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
    await poll(hass, coordinator, [])

    assert client.starts[0] == cursor - timedelta(days=2)  # no re-import
    energy = await hourly(hass, ENERGY)
    assert {h: r["sum"] for h, r in energy.items()} == sums | {2: 4.0}
    assert energy[2]["state"] == 1003.0
    assert hass_storage[store_key(entry.entry_id)]["data"]["repaired"] is True
