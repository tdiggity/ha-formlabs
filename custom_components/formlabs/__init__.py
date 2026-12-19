from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import FormlabsApi
from .const import (
    CONF_CLIENT_ID,
    CONF_CLIENT_SECRET,
    CONF_LOCAL_URL,
    CONF_PRINTER_ADDRESSES,
    DATA_API,
    DATA_COORDINATOR,
    DOMAIN,
    PLATFORMS,
)
from .coordinator import FormlabsCoordinator
from .local_api import PreFormServerApi


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN].setdefault(entry.entry_id, {})

    session = async_get_clientsession(hass)
    api = FormlabsApi(
        session=session,
        client_id=entry.data[CONF_CLIENT_ID],
        client_secret=entry.data[CONF_CLIENT_SECRET],
    )

    local_url = str(entry.options.get(CONF_LOCAL_URL) or "").strip()
    local = PreFormServerApi(session, local_url) if local_url else None
    addresses = [
        a.strip()
        for a in str(entry.options.get(CONF_PRINTER_ADDRESSES) or "").split(",")
        if a.strip()
    ]

    coordinator = FormlabsCoordinator(hass, api, local, addresses)
    await coordinator.async_config_entry_first_refresh()

    hass.data[DOMAIN][entry.entry_id][DATA_API] = api
    hass.data[DOMAIN][entry.entry_id][DATA_COORDINATOR] = coordinator

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_reload_entry))
    return True


async def _async_reload_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        hass.data[DOMAIN].pop(entry.entry_id, None)
        if not hass.data[DOMAIN]:
            hass.data.pop(DOMAIN, None)
    return unload_ok
