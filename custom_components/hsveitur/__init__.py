"""HS Veitur electricity usage."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.storage import Store

from .api import HsVeiturClient
from .config_flow import hash_customer_id, normalize_customer_id
from .const import CONF_CUSTOMER_ID, CONF_PRIVATE_KEY, CONF_PUBLIC_KEY, DOMAIN
from .coordinator import HsVeiturConfigEntry, HsVeiturCoordinator, store_key
from .statistics import STATE_VERSION

PLATFORMS = [Platform.SENSOR]


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Migrate v1 config entries (raw kennitala unique_id) to v2 (SHA-256 unique_id)."""
    if entry.version == 1:
        customer_id = normalize_customer_id(entry.data[CONF_CUSTOMER_ID])
        hass.config_entries.async_update_entry(
            entry,
            unique_id=hash_customer_id(customer_id),
            data={**entry.data, CONF_CUSTOMER_ID: customer_id},
            version=2,
        )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: HsVeiturConfigEntry) -> bool:
    client = HsVeiturClient(
        async_get_clientsession(hass),
        entry.data[CONF_PUBLIC_KEY],
        entry.data[CONF_PRIVATE_KEY],
        entry.data[CONF_CUSTOMER_ID],
    )
    coordinator = HsVeiturCoordinator(hass, entry, client)
    await coordinator.async_load_cached_data()
    entry.runtime_data = coordinator
    # Rates are options: request a coordinator refresh instead of reloading the
    # entry so an in-flight backfill is never aborted.
    entry.async_on_unload(entry.add_update_listener(_async_options_updated))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    # API calls take minutes; do not block startup or the config flow on them.
    entry.async_create_background_task(
        hass, coordinator.async_request_refresh(), f"{DOMAIN} first refresh"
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


async def _async_options_updated(
    hass: HomeAssistant, entry: HsVeiturConfigEntry
) -> None:
    if entry.runtime_data.options_changed():
        await entry.runtime_data.async_request_refresh()
