"""Diagnostics tests for the Dyson Lightcycle integration."""

from __future__ import annotations

import json

from homeassistant.const import CONF_ADDRESS
from homeassistant.core import HomeAssistant

from custom_components.dyson_lightcycle.const import (
    CONF_ACCOUNT_ID,
    CONF_LTK,
    CONF_NAME,
)
from custom_components.dyson_lightcycle.diagnostics import (
    async_get_config_entry_diagnostics,
)
from tests.mock_lamp import DEMO_ACCOUNT_ID, DEMO_LTK, MockLamp

from .conftest import (
    ADDRESS,
    LAMP_NAME,
    LIGHT_ENTITY,
    LampSwitch,
    make_entry,
    setup_entry,
    wait_for_state,
    wait_until,
)


async def test_diagnostics_redacts_keys_and_reports_state(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    lamp_switch: LampSwitch,
) -> None:
    """Diagnostics include state and product info but never identifiers or keys."""
    lamp = lamp_switch.replace(
        fail_connects=75, initial={"on": True, "lumens": 550, "kelvin": 4000}
    )
    entry = await setup_entry(hass)

    # While unreachable: not connected, error type only, no product info.
    await wait_until(lambda: entry.runtime_data.session.last_error is not None)
    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert diag["connected"] is False
    assert diag["product_info"] is None
    assert diag["last_error"] == "LampConnectionError"

    # Title, unique id, name, address and keys are all redacted.
    assert diag["entry"]["title"] == "**REDACTED**"
    assert diag["entry"]["unique_id"] == "**REDACTED**"
    assert diag["entry"]["data"][CONF_NAME] == "**REDACTED**"
    assert diag["entry"]["data"][CONF_ADDRESS] == "**REDACTED**"
    assert diag["entry"]["data"][CONF_LTK] == "**REDACTED**"
    assert diag["entry"]["data"][CONF_ACCOUNT_ID] == "**REDACTED**"
    serialized = json.dumps(diag)
    for secret in (DEMO_LTK, DEMO_ACCOUNT_ID, ADDRESS, LAMP_NAME):
        assert secret not in serialized
    # Only the error's type name is reported.
    assert "connection attempt failed" not in serialized

    # Once the lamp answers, state and product info are reported.
    await wait_for_state(hass, LIGHT_ENTITY, "on", timeout=10.0)
    await wait_until(lambda: entry.runtime_data.session.product_info is not None)
    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert diag["connected"] is True
    assert diag["last_error"] is None
    assert diag["state"] == {
        "on": True,
        "brightness": 50,
        "kelvin": 4000,
        "daylight": False,
        "auto_brightness": False,
        "movement": False,
        "preset": "none",
    }
    product_info = entry.runtime_data.session.product_info
    assert diag["product_info"] == {
        "product_type": product_info.product_type,
        "firmware": product_info.firmware,
    }
    assert product_info.firmware in json.dumps(diag)
    assert lamp.is_connected


async def test_diagnostics_redacts_other_stored_keys(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    lamp_switch: LampSwitch,
) -> None:
    """Any stored key value and the advertised name are redacted."""
    custom_ltk = "102132435465768798a9bacbdcedfe0f"
    custom_account = "11111111-2222-4333-8444-555555555555"
    custom_name = "Study Lamp"
    lamp_switch.lamp = MockLamp(
        name=custom_name, latency_ms=0.0, ltk=custom_ltk, account_id=custom_account
    )
    entry = await setup_entry(
        hass,
        make_entry(
            title=custom_name,
            **{
                CONF_LTK: custom_ltk,
                CONF_ACCOUNT_ID: custom_account,
                CONF_NAME: custom_name,
            },
        ),
    )
    await wait_for_state(hass, "light.study_lamp", "off")
    diag = await async_get_config_entry_diagnostics(hass, entry)
    serialized = json.dumps(diag)
    for secret in (custom_ltk, custom_account, custom_name, ADDRESS):
        assert secret not in serialized
    assert diag["entry"]["title"] == "**REDACTED**"
    assert diag["entry"]["unique_id"] == "**REDACTED**"
    assert diag["entry"]["data"][CONF_LTK] == "**REDACTED**"
    assert diag["entry"]["data"][CONF_ACCOUNT_ID] == "**REDACTED**"
    assert diag["entry"]["data"][CONF_NAME] == "**REDACTED**"
    assert diag["entry"]["data"][CONF_ADDRESS] == "**REDACTED**"
    assert diag["connected"] is True
    assert diag["last_error"] is None
