"""Coordinator tests against a real (in-memory) recorder. Container only."""

import pytest

pytest.importorskip("homeassistant")

from datetime import UTC, datetime, timedelta
from itertools import pairwise

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import (
    statistics_during_period,
)
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)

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
from custom_components.hsveitur.coordinator import HsVeiturCoordinator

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

    async def get_readings(self, start: datetime, end: datetime) -> list[Reading]:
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
