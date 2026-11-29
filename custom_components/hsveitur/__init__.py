"""HS Veitur electricity usage."""

from __future__ import annotations

from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.storage import Store

from .api import HsVeiturClient
from .const import CONF_CUSTOMER_ID, CONF_PRIVATE_KEY, CONF_PUBLIC_KEY, DOMAIN
from .coordinator import HsVeiturConfigEntry, HsVeiturCoordinator, store_key
from .statistics import STATE_VERSION

PLATFORMS = [Platform.SENSOR]


async def async_setup_entry(hass: HomeAssistant, entry: HsVeiturConfigEntry) -> bool:
    client = HsVeiturClient(
        async_get_clientsession(hass),
        entry.data[CONF_PUBLIC_KEY],
        entry.data[CONF_PRIVATE_KEY],
        entry.data[CONF_CUSTOMER_ID],
    )
    coordinator = HsVeiturCoordinator(hass, entry, client)
    entry.runtime_data = coordinator
    # Rates are options: reload so the new rate is picked up on the next import.
    entry.async_on_unload(entry.add_update_listener(_async_reload))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    # API calls take minutes; do not block startup or the config flow on them.
    entry.async_create_background_task(
        hass, coordinator.async_refresh(), f"{DOMAIN} first refresh"
    )
    return True


async def async_unload_entry(hass: HomeAssistant, entry: HsVeiturConfigEntry) -> bool:
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: HsVeiturConfigEntry) -> None:
    """Delete the saved state. A re-add continues from the recorder instead.

    The shared record of aligned statistics (`AlignedStatistics`) stays: the
    statistics themselves stay in the recorder too.
    """
    await Store(hass, STATE_VERSION, store_key(entry.entry_id)).async_remove()


async def _async_reload(hass: HomeAssistant, entry: HsVeiturConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)
