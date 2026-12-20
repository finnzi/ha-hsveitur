"""Config flow with reauth."""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .api import AuthError, HsVeiturClient, HsVeiturError
from .const import (
    CONF_BACKFILL_MONTHS,
    CONF_CUSTOMER_ID,
    CONF_ENERGY_RATE,
    CONF_GRID_RATE,
    CONF_INCLUDE_VAT,
    CONF_PRIVATE_KEY,
    CONF_PUBLIC_KEY,
    DEFAULT_BACKFILL_MONTHS,
    DOMAIN,
)

_PASSWORD_SELECTOR = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))


def normalize_customer_id(raw: str) -> str:
    """Normalize a kennitala by stripping whitespace and hyphens."""
    return raw.strip().replace("-", "").replace(" ", "")


def hash_customer_id(customer_id: str) -> str:
    """Hash the normalized customer ID so raw PII is not stored in unique_id."""
    return hashlib.sha256(normalize_customer_id(customer_id).encode()).hexdigest()


STEP_USER = vol.Schema(
    {
        vol.Required(CONF_PUBLIC_KEY): str,
        vol.Required(CONF_PRIVATE_KEY): _PASSWORD_SELECTOR,
        vol.Required(CONF_CUSTOMER_ID): str,
        vol.Optional(CONF_BACKFILL_MONTHS, default=DEFAULT_BACKFILL_MONTHS): vol.All(
            int, vol.Range(min=0, max=30)
        ),
    }
)
STEP_REAUTH = vol.Schema(
    {
        vol.Required(CONF_PUBLIC_KEY): str,
        vol.Required(CONF_PRIVATE_KEY): _PASSWORD_SELECTOR,
    }
)
STEP_OPTIONS = vol.Schema(
    {
        vol.Optional(CONF_GRID_RATE): vol.All(vol.Coerce(float), vol.Range(min=0)),
        vol.Optional(CONF_ENERGY_RATE): vol.All(vol.Coerce(float), vol.Range(min=0)),
        vol.Required(CONF_INCLUDE_VAT, default=True): bool,
    }
)


class HsVeiturOptionsFlow(OptionsFlow):
    """Custom pricing. Leave both rates empty to turn cost tracking off."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(data=user_input)
        return self.async_show_form(
            step_id="init",
            data_schema=self.add_suggested_values_to_schema(
                STEP_OPTIONS, self.config_entry.options
            ),
        )


class HsVeiturConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 2

    def __init__(self) -> None:
        self._user_input: dict[str, Any] = {}
        self._reauth_data: dict[str, Any] = {}
        self._validate_task: asyncio.Task[str | None] | None = None
        self._validation_error: str | None = None

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> HsVeiturOptionsFlow:
        return HsVeiturOptionsFlow()

    async def _validate(self, data: Mapping[str, Any]) -> str | None:
        """Make one narrow call (slow: up to a few minutes). Return an error key."""
        client = HsVeiturClient(
            async_get_clientsession(self.hass),
            data[CONF_PUBLIC_KEY],
            data[CONF_PRIVATE_KEY],
            data[CONF_CUSTOMER_ID],
        )
        end = datetime.now(UTC).replace(tzinfo=None)
        try:
            await client.validate(end - timedelta(days=2), end)
        except AuthError:
            return "invalid_auth"
        except HsVeiturError:
            return "cannot_connect"
        return None

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            cleaned = {
                **user_input,
                CONF_PUBLIC_KEY: user_input[CONF_PUBLIC_KEY].strip(),
                CONF_PRIVATE_KEY: user_input[CONF_PRIVATE_KEY].strip(),
                CONF_CUSTOMER_ID: normalize_customer_id(user_input[CONF_CUSTOMER_ID]),
            }
            await self.async_set_unique_id(hash_customer_id(cleaned[CONF_CUSTOMER_ID]))
            self._abort_if_unique_id_configured()
            self._user_input = cleaned
            self._validation_error = None
            self._validate_task = None
            return await self.async_step_validate()
        return self.async_show_form(step_id="user", data_schema=STEP_USER)

    async def async_step_validate(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if self._validate_task is None:
            self._validate_task = self.hass.async_create_task(
                self._validate(self._user_input)
            )
        if not self._validate_task.done():
            return self.async_show_progress(
                step_id="validate",
                progress_action="validating",
                progress_task=self._validate_task,
            )
        try:
            self._validation_error = await self._validate_task
        finally:
            self._validate_task = None
        return self.async_show_progress_done(next_step_id="validate_done")

    async def async_step_validate_done(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if self._validation_error:
            suggested = {
                k: v for k, v in self._user_input.items() if k != CONF_PRIVATE_KEY
            }
            return self.async_show_form(
                step_id="user",
                data_schema=self.add_suggested_values_to_schema(STEP_USER, suggested),
                errors={"base": self._validation_error},
            )
        return self.async_create_entry(title="HS Veitur", data=self._user_input)

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            entry = self._get_reauth_entry()
            self._reauth_data = {
                **entry.data,
                CONF_PUBLIC_KEY: user_input[CONF_PUBLIC_KEY].strip(),
                CONF_PRIVATE_KEY: user_input[CONF_PRIVATE_KEY].strip(),
            }
            self._validation_error = None
            self._validate_task = None
            return await self.async_step_reauth_validate()
        return self.async_show_form(step_id="reauth_confirm", data_schema=STEP_REAUTH)

    async def async_step_reauth_validate(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if self._validate_task is None:
            self._validate_task = self.hass.async_create_task(
                self._validate(self._reauth_data)
            )
        if not self._validate_task.done():
            return self.async_show_progress(
                step_id="reauth_validate",
                progress_action="validating",
                progress_task=self._validate_task,
            )
        try:
            self._validation_error = await self._validate_task
        finally:
            self._validate_task = None
        return self.async_show_progress_done(next_step_id="reauth_done")

    async def async_step_reauth_done(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if self._validation_error:
            return self.async_show_form(
                step_id="reauth_confirm",
                data_schema=STEP_REAUTH,
                errors={"base": self._validation_error},
            )
        return self.async_update_reload_and_abort(
            self._get_reauth_entry(), data=self._reauth_data
        )
