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
from custom_components.hsveitur.sensor import MeterIndexSensor

METER = "7021613"


async def test_meter_sensor_has_no_long_term_statistic(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    coordinator = HsVeiturCoordinator(hass, entry, client=None)
    coordinator.data = {
        METER: Reading(
            time=datetime(2026, 11, 20),
            meter_id=METER,
            delivery_point_id="1",
            delivery_point_name="Example 1",
            delta_value=1.0,
            index_value=1000.0,
            data_source=AUTOMATIC_SOURCE,
        )
    }
    sensor = MeterIndexSensor(coordinator, METER)

    # The index only changes when a day of readings arrives, so a state class would
    # make HA build a statistic with each day's kWh in one hour. The hourly history
    # is the imported hsveitur:energy_<meter> statistic instead.
    assert sensor.state_class is None
    assert sensor.device_class == SensorDeviceClass.ENERGY
    assert sensor.native_value == 1000.0
