"""Sensor tests. Container only."""

import pytest

pytest.importorskip("homeassistant")

from datetime import datetime

from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.hsveitur.api import AUTOMATIC_SOURCE, Reading
from custom_components.hsveitur.const import DOMAIN
from custom_components.hsveitur.coordinator import HsVeiturCoordinator
from custom_components.hsveitur.sensor import MeterIndexSensor, async_setup_entry

METER = "1000001"


def _reading(meter_id: str, name: str = "Example 1", index: float = 1000.0) -> Reading:
    return Reading(
        time=datetime(2026, 11, 20),
        meter_id=meter_id,
        delivery_point_id="1",
        delivery_point_name=name,
        delta_value=1.0,
        index_value=index,
        data_source=AUTOMATIC_SOURCE,
    )


async def test_meter_sensor_has_no_long_term_statistic(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    coordinator = HsVeiturCoordinator(hass, entry, client=None)
    coordinator.data = {METER: _reading(METER)}
    sensor = MeterIndexSensor(coordinator, METER)

    # The index only changes when a day of readings arrives, so a state class would
    # make HA build a statistic with each day's kWh in one hour. The hourly history
    # is the imported hsveitur:energy_<meter> statistic instead.
    assert sensor.state_class is None
    assert sensor.device_class == SensorDeviceClass.ENERGY
    assert sensor.translation_key == "energy"
    assert sensor.native_value == 1000.0

    coordinator.data = {}
    assert sensor.native_value is None


async def test_sensor_async_setup_entry_discovers_and_deduplicates_meters(
    hass: HomeAssistant,
) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    coordinator = HsVeiturCoordinator(hass, entry, client=None)
    entry.runtime_data = coordinator

    added: list[MeterIndexSensor] = []
    await async_setup_entry(hass, entry, lambda ents: added.extend(ents))
    assert added == []

    # First data arrives (with empty delivery_point_name -> falls back to meter_id).
    coordinator.async_set_updated_data({METER: _reading(METER, name="", index=500.0)})
    assert len(added) == 1
    assert added[0].unique_id == f"{DOMAIN}_{METER}_energy"
    assert added[0].device_info["name"] == f"HS Veitur {METER}"

    # Subsequent update with same meter + one new meter adds only the new meter.
    coordinator.async_set_updated_data(
        {
            METER: _reading(METER, name="", index=505.0),
            "1000002": _reading("1000002", name="Garage", index=200.0),
        }
    )
    assert len(added) == 2
    assert added[1].device_info["name"] == "HS Veitur Garage"
