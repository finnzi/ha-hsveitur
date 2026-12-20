"""Config flow, reauth, and options flow tests. Container only."""

import pytest

pytest.importorskip("homeassistant")

import asyncio
from unittest.mock import AsyncMock, patch

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType, InvalidData
from homeassistant.helpers.selector import TextSelector, TextSelectorType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.hsveitur.api import AuthError, HsVeiturError
from custom_components.hsveitur.config_flow import (
    STEP_REAUTH,
    STEP_USER,
    hash_customer_id,
)
from custom_components.hsveitur.const import (
    CONF_BACKFILL_MONTHS,
    CONF_CUSTOMER_ID,
    CONF_ENERGY_RATE,
    CONF_GRID_RATE,
    CONF_INCLUDE_VAT,
    CONF_PRIVATE_KEY,
    CONF_PUBLIC_KEY,
    DOMAIN,
)


async def _finish_progress(hass: HomeAssistant, result: dict) -> dict:
    if result["type"] == FlowResultType.SHOW_PROGRESS:
        await hass.async_block_till_done()
        result = await hass.config_entries.flow.async_configure(result["flow_id"])
    return result


async def test_user_flow_shows_progress_while_validating(
    recorder_mock, hass: HomeAssistant, enable_custom_integrations
) -> None:
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_validate(self, start, end):
        started.set()
        await release.wait()

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    with patch(
        "custom_components.hsveitur.config_flow.HsVeiturClient.validate",
        new=slow_validate,
    ), patch(
        "custom_components.hsveitur.async_setup_entry",
        return_value=True,
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                CONF_PUBLIC_KEY: "pub",
                CONF_PRIVATE_KEY: "priv",
                CONF_CUSTOMER_ID: "1234567890",
            },
        )
        assert result["type"] == FlowResultType.SHOW_PROGRESS
        assert result["step_id"] == "validate"
        assert result["progress_action"] == "validating"
        await started.wait()
        release.set()
        await hass.async_block_till_done()
        result = await hass.config_entries.flow.async_configure(result["flow_id"])

    assert result["type"] == FlowResultType.CREATE_ENTRY


def test_private_key_uses_password_selector() -> None:
    for schema in (STEP_USER.schema, STEP_REAUTH.schema):
        key = next(k for k in schema if k == CONF_PRIVATE_KEY)
        selector = schema[key]
        assert isinstance(selector, TextSelector)
        assert selector.config["type"] == TextSelectorType.PASSWORD


async def test_user_flow_creates_v2_entry_and_normalizes_customer_id(
    recorder_mock, hass: HomeAssistant, enable_custom_integrations
) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "user"

    with patch(
        "custom_components.hsveitur.config_flow.HsVeiturClient.validate",
        new=AsyncMock(return_value=None),
    ) as validate_mock, patch(
        "custom_components.hsveitur.async_setup_entry",
        return_value=True,
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                CONF_PUBLIC_KEY: " pub_key ",
                CONF_PRIVATE_KEY: " priv_key ",
                CONF_CUSTOMER_ID: " 123456-7890 ",
                CONF_BACKFILL_MONTHS: 6,
            },
        )
        result = await _finish_progress(hass, result)

    assert validate_mock.await_count == 1
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["version"] == 2
    assert result["title"] == "HS Veitur"
    assert result["data"] == {
        CONF_PUBLIC_KEY: "pub_key",
        CONF_PRIVATE_KEY: "priv_key",
        CONF_CUSTOMER_ID: "1234567890",
        CONF_BACKFILL_MONTHS: 6,
    }
    assert result["result"].unique_id == hash_customer_id("1234567890")
    assert "1234567890" not in result["result"].unique_id


async def test_user_flow_aborts_on_normalized_duplicate(
    recorder_mock, hass: HomeAssistant, enable_custom_integrations
) -> None:
    existing = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        unique_id=hash_customer_id("1234567890"),
        data={
            CONF_PUBLIC_KEY: "pub",
            CONF_PRIVATE_KEY: "priv",
            CONF_CUSTOMER_ID: "1234567890",
        },
    )
    existing.add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_PUBLIC_KEY: "pub2",
            CONF_PRIVATE_KEY: "priv2",
            CONF_CUSTOMER_ID: "123456-7890",
        },
    )
    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "already_configured"


@pytest.mark.parametrize(
    ("exc", "expected_error"),
    [(AuthError("bad"), "invalid_auth"), (HsVeiturError("down"), "cannot_connect")],
)
async def test_user_flow_errors_do_not_echo_private_key(
    recorder_mock,
    hass: HomeAssistant,
    enable_custom_integrations,
    exc: Exception,
    expected_error: str,
) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    with patch(
        "custom_components.hsveitur.config_flow.HsVeiturClient.validate",
        new=AsyncMock(side_effect=exc),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                CONF_PUBLIC_KEY: "pub",
                CONF_PRIVATE_KEY: "top_secret_priv",
                CONF_CUSTOMER_ID: "1234567890",
            },
        )
        result = await _finish_progress(hass, result)

    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "user"
    assert result["errors"] == {"base": expected_error}
    for key in result["data_schema"].schema:
        if key == CONF_PRIVATE_KEY:
            assert (key.description or {}).get("suggested_value") is None
        elif key == CONF_PUBLIC_KEY:
            assert (key.description or {}).get("suggested_value") == "pub"


@pytest.mark.parametrize("months", [-1, 31])
async def test_user_flow_rejects_out_of_range_backfill_months(
    recorder_mock, hass: HomeAssistant, enable_custom_integrations, months: int
) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    with pytest.raises((InvalidData, vol.Invalid)):
        await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                CONF_PUBLIC_KEY: "pub",
                CONF_PRIVATE_KEY: "priv",
                CONF_CUSTOMER_ID: "1234567890",
                CONF_BACKFILL_MONTHS: months,
            },
        )


async def test_reauth_flow_updates_credentials_and_handles_errors(
    recorder_mock, hass: HomeAssistant, enable_custom_integrations
) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        unique_id=hash_customer_id("1234567890"),
        data={
            CONF_PUBLIC_KEY: "old_pub",
            CONF_PRIVATE_KEY: "old_priv",
            CONF_CUSTOMER_ID: "1234567890",
            CONF_BACKFILL_MONTHS: 12,
        },
    )
    entry.add_to_hass(hass)

    result = await entry.start_reauth_flow(hass)
    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "reauth_confirm"

    with patch(
        "custom_components.hsveitur.config_flow.HsVeiturClient.validate",
        new=AsyncMock(side_effect=AuthError("bad")),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_PUBLIC_KEY: "bad_pub", CONF_PRIVATE_KEY: "bad_priv"},
        )
        result = await _finish_progress(hass, result)

    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "reauth_confirm"
    assert result["errors"] == {"base": "invalid_auth"}

    with patch(
        "custom_components.hsveitur.config_flow.HsVeiturClient.validate",
        new=AsyncMock(return_value=None),
    ), patch(
        "custom_components.hsveitur.async_setup_entry",
        return_value=True,
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_PUBLIC_KEY: " new_pub ", CONF_PRIVATE_KEY: " new_priv "},
        )
        result = await _finish_progress(hass, result)

    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert entry.data[CONF_PUBLIC_KEY] == "new_pub"
    assert entry.data[CONF_PRIVATE_KEY] == "new_priv"
    assert entry.data[CONF_CUSTOMER_ID] == "1234567890"


async def test_options_flow_sets_and_clears_rates(
    recorder_mock, hass: HomeAssistant, enable_custom_integrations
) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        data={
            CONF_PUBLIC_KEY: "pub",
            CONF_PRIVATE_KEY: "priv",
            CONF_CUSTOMER_ID: "1234567890",
        },
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] == FlowResultType.FORM
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {CONF_GRID_RATE: 9.25, CONF_ENERGY_RATE: 7.92, CONF_INCLUDE_VAT: False},
    )
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert entry.options == {
        CONF_GRID_RATE: 9.25,
        CONF_ENERGY_RATE: 7.92,
        CONF_INCLUDE_VAT: False,
    }

    # Leaving both rates empty turns cost tracking off.
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {CONF_INCLUDE_VAT: True},
    )
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert entry.options == {CONF_INCLUDE_VAT: True}
