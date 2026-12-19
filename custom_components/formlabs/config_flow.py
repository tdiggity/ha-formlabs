from __future__ import annotations

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import FormlabsApi
from .const import (
    CONF_CLIENT_ID,
    CONF_CLIENT_SECRET,
    CONF_LOCAL_URL,
    CONF_PRINTER_ADDRESSES,
    DOMAIN,
)
from .local_api import PreFormServerApi


class ConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        return OptionsFlow()

    async def async_step_user(self, user_input=None):
        errors = {}

        if user_input is not None:
            session = async_get_clientsession(self.hass)
            api = FormlabsApi(
                session=session,
                client_id=user_input[CONF_CLIENT_ID],
                client_secret=user_input[CONF_CLIENT_SECRET],
            )
            try:
                # validate token + printers list
                await api.async_get_token()
                await api.async_list_printers()
            except Exception:
                errors["base"] = "auth"

            if not errors:
                await self.async_set_unique_id("formlabs")
                self._abort_if_unique_id_configured()
                return self.async_create_entry(title="Formlabs", data=user_input)

        schema = vol.Schema(
            {
                vol.Required(CONF_CLIENT_ID): str,
                vol.Required(CONF_CLIENT_SECRET): str,
            }
        )

        return self.async_show_form(step_id="user", data_schema=schema, errors=errors)


class OptionsFlow(config_entries.OptionsFlow):
    """Optional PreForm Server (Local API) used for live printer status."""

    async def async_step_init(self, user_input=None):
        errors = {}
        current = self.config_entry.options

        if user_input is not None:
            url = str(user_input.get(CONF_LOCAL_URL) or "").strip().rstrip("/")
            addresses = ", ".join(
                a.strip()
                for a in str(user_input.get(CONF_PRINTER_ADDRESSES) or "").split(",")
                if a.strip()
            )
            if url:
                if not url.startswith(("http://", "https://")):
                    errors[CONF_LOCAL_URL] = "invalid_url"
                else:
                    try:
                        session = async_get_clientsession(self.hass)
                        await PreFormServerApi(session, url).async_get_info()
                    except Exception:
                        errors["base"] = "cannot_connect"

            if not errors:
                return self.async_create_entry(
                    title="",
                    data={CONF_LOCAL_URL: url, CONF_PRINTER_ADDRESSES: addresses},
                )
            current = user_input

        schema = vol.Schema(
            {
                vol.Optional(
                    CONF_LOCAL_URL,
                    description={"suggested_value": current.get(CONF_LOCAL_URL) or ""},
                ): str,
                vol.Optional(
                    CONF_PRINTER_ADDRESSES,
                    description={"suggested_value": current.get(CONF_PRINTER_ADDRESSES) or ""},
                ): str,
            }
        )
        return self.async_show_form(step_id="init", data_schema=schema, errors=errors)
