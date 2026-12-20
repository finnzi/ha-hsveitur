"""Integration lifecycle, migration, options refresh, and unload tests. Container only."""

import pytest

pytest.importorskip("homeassistant")

from datetime import datetime
from unittest.mock import AsyncMock, patch

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.hsveitur.api import AUTOMATIC_SOURCE, Reading
from custom_components.hsveitur.config_flow import hash_customer_id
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
    _serialize_reading,
    store_key,
)
from custom_components.hsveitur.statistics import STATE_VERSION

METER = "1000001"


async def test_migrate_v1_entry_hashes_unique_id_and_normalizes_customer_id(
    recorder_mock, hass: HomeAssistant, enable_custom_integrations
) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=1,
        unique_id="123456-7890",
        data={
            CONF_PUBLIC_KEY: "pub",
            CONF_PRIVATE_KEY: "priv",
            CONF_CUSTOMER_ID: " 123456-7890 ",
            CONF_BACKFILL_MONTHS: 0,
        },
    )
    entry.add_to_hass(hass)

    with patch(
        "custom_components.hsveitur.coordinator.HsVeiturClient.get_readings",
        new=AsyncMock(return_value=[]),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.version == 2
    assert entry.unique_id == hash_customer_id("1234567890")
    assert entry.data[CONF_CUSTOMER_ID] == "1234567890"
    assert entry.state == ConfigEntryState.LOADED


async def test_setup_hydrates_cached_sensor_options_refresh_without_reload_and_unload(
    recorder_mock, hass: HomeAssistant, enable_custom_integrations, hass_storage
) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        unique_id=hash_customer_id("0000000000"),
        data={
            CONF_PUBLIC_KEY: "pub",
            CONF_PRIVATE_KEY: "priv",
            CONF_CUSTOMER_ID: "0000000000",
            CONF_BACKFILL_MONTHS: 0,
        },
    )
    entry.add_to_hass(hass)

    cached = Reading(
        time=datetime(2026, 11, 20, 12, 0),
        meter_id=METER,
        delivery_point_id="1",
        delivery_point_name="Home",
        delta_value=1.0,
        index_value=1234.5,
        data_source=AUTOMATIC_SOURCE,
    )
    hass_storage[store_key(entry.entry_id)] = {
        "version": STATE_VERSION,
        "minor_version": 1,
        "key": store_key(entry.entry_id),
        "data": {
            "cursor": cached.time.isoformat(),
            "baselines": {METER: 1000.0},
            "latest": {METER: _serialize_reading(cached)},
        },
    }
    hass_storage[ALIGNED_KEY] = {
        "version": 1,
        "minor_version": 1,
        "key": ALIGNED_KEY,
        "data": {"ids": [f"{DOMAIN}:energy_{METER}"]},
    }

    with patch(
        "custom_components.hsveitur.coordinator.HsVeiturClient.get_readings",
        new=AsyncMock(return_value=[]),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        # Sensor state is available right away from cached Store data.
        state = hass.states.get("sensor.hs_veitur_home_energy")
        assert state is not None
        assert float(state.state) == 1234.5
        coordinator = entry.runtime_data

        await hass.async_block_till_done()

        # Renaming the entry (non-options update) must NOT trigger a live refresh.
        with patch.object(
            coordinator, "async_request_refresh", wraps=coordinator.async_request_refresh
        ) as refresh_spy:
            hass.config_entries.async_update_entry(entry, title="Renamed")
            await hass.async_block_till_done()
            assert refresh_spy.await_count == 0

            # Updating options refreshes the existing coordinator rather than reloading.
            hass.config_entries.async_update_entry(
                entry, options={CONF_GRID_RATE: 15.0, CONF_INCLUDE_VAT: True}
            )
            await hass.async_block_till_done()
            assert refresh_spy.await_count == 1
            assert entry.runtime_data is coordinator

        assert await hass.config_entries.async_unload(entry.entry_id)
        assert entry.state == ConfigEntryState.NOT_LOADED

    await hass.config_entries.async_remove(entry.entry_id)
    assert store_key(entry.entry_id) not in hass_storage
    assert ALIGNED_KEY in hass_storage
