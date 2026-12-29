"""Dyson sign-in flow tests (fake cloud, real flow manager and HTTP view)."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import timedelta
from typing import Any

import aiohttp
import pytest
from homeassistant.config_entries import (
    SOURCE_REAUTH,
    SOURCE_RECONFIGURE,
    SOURCE_USER,
    ConfigEntryState,
)
from homeassistant.const import CONF_ADDRESS
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import async_fire_time_changed

from custom_components.dyson_lightcycle import config_flow
from custom_components.dyson_lightcycle.config_flow import (
    CACHED_KEYS,
    STEP_DYSON_SIGN_IN,
    STEP_KEY_REJECTED,
    peek_cached_key,
    store_cached_key,
)
from custom_components.dyson_lightcycle.const import (
    CACHED_KEY_TTL,
    CONF_ACCOUNT_ID,
    CONF_CODE,
    CONF_COUNTRY,
    CONF_EMAIL,
    CONF_GO_BACK,
    CONF_LTK,
    CONF_NAME,
    CONF_PASSWORD,
    DOMAIN,
    SIGN_IN_SECRET_TIMEOUT,
)
from custom_components.dyson_lightcycle.lib import LampConnectionError
from custom_components.dyson_lightcycle.lib.cloud import CloudDevice
from custom_components.dyson_lightcycle.lib.errors import (
    CloudDeviceNotFoundError,
    CloudError,
    CloudRateLimitError,
)
from tests.mock_lamp import DEMO_ACCOUNT_ID, DEMO_LTK

from .cloud_fake import FakeCloudController
from .conftest import (
    ADDRESS,
    LAMP_NAME,
    LIGHT_ENTITY,
    FlowLamps,
    HangingLamp,
    choose_manual_key,
    make_entry,
    setup_entry,
    wait_for_state,
    wait_until,
)
from .test_config_flow import _init_bluetooth_flow, _submit_and_wait, make_service_info

EMAIL = "dyson-user@example.invalid"
PASSWORD = "hunter2-secret-pw"
CODE = "918273"
SERIAL = "ABC-DE-123456"
OTHER_SERIAL = "ABC-DE-654321"
WIFI_SERIAL = "XYZ-AB-000001"
OTHER_ADDRESS = "11:22:33:44:55:66"
ACCOUNT_ID = DEMO_ACCOUNT_ID
OTHER_ACCOUNT_ID = "11111111-2222-4333-8444-555555555555"
OTHER_EMAIL = "second-user@example.invalid"
OTHER_PASSWORD = "second-secret-pw"
OTHER_LTK = "ffeeddccbbaa99887766554433221100"
WIFI_LTK = "11112222333344445555666677778888"


@pytest.fixture
def cloud(fake_cloud: FakeCloudController, flow_lamps: FlowLamps) -> FakeCloudController:
    """A Dyson account with the lamp and one other Bluetooth lamp."""
    fake_cloud.expected_code = CODE
    fake_cloud.add_account(
        EMAIL,
        PASSWORD,
        ACCOUNT_ID,
        lamps={SERIAL: DEMO_LTK, OTHER_SERIAL: OTHER_LTK},
        other_devices=[CloudDevice(serial=WIFI_SERIAL, name="Fan", is_bluetooth_light=False)],
        extra_ltks={WIFI_SERIAL: WIFI_LTK},
    )
    return fake_cloud


def _flow_obj(hass: HomeAssistant, flow_id: str) -> Any:
    """Return the flow instance behind a flow id (test inspection only)."""
    return hass.config_entries.flow._progress[flow_id]


async def _start_flow(hass: HomeAssistant, *, name: str = SERIAL) -> dict[str, Any]:
    return await _init_bluetooth_flow(hass, make_service_info(address=ADDRESS, name=name))


async def _choose_sign_in(hass: HomeAssistant, flow_id: str) -> dict[str, Any]:
    result = await hass.config_entries.flow.async_configure(
        flow_id, {"next_step_id": "dyson_sign_in"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "dyson_sign_in"
    return result


async def _submit_sign_in(
    hass: HomeAssistant,
    flow_id: str,
    *,
    email: str = EMAIL,
    password: str = PASSWORD,
    country: str = "GB",
) -> dict[str, Any]:
    return await hass.config_entries.flow.async_configure(
        flow_id,
        {CONF_EMAIL: email, CONF_PASSWORD: password, CONF_COUNTRY: country},
    )


async def _sign_in(
    hass: HomeAssistant,
    flow_id: str,
    *,
    email: str = EMAIL,
    password: str = PASSWORD,
    code: str = CODE,
) -> dict[str, Any]:
    """Menu -> sign in -> code -> wait for the lamp validation result."""
    await _choose_sign_in(hass, flow_id)
    result = await _submit_sign_in(hass, flow_id, email=email, password=password)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "dyson_code", result
    return await _submit_and_wait(hass, flow_id, {CONF_CODE: code})


async def test_sign_in_creates_entry_and_caches_other_lamps(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    flow_lamps: FlowLamps,
    cloud: FakeCloudController,
) -> None:
    """Signing in fetches the wanted key, caches the other lamp and creates the entry."""
    result = await _start_flow(hass)
    assert result["type"] is FlowResultType.MENU
    flow_id = result["flow_id"]

    await _choose_sign_in(hass, flow_id)
    result = await _submit_sign_in(hass, flow_id)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "dyson_code"
    assert result["description_placeholders"]["email"] == EMAIL
    assert cloud.begin_calls == [EMAIL]
    assert cloud.countries == ["GB"]
    # A private session with a dummy cookie jar, not the shared HA session.
    assert len(cloud.sessions) == 1
    session = cloud.sessions[0]
    assert session is not async_get_clientsession(hass)
    assert isinstance(session.cookie_jar, aiohttp.DummyCookieJar)
    assert not session.closed
    flow_obj = _flow_obj(hass, flow_id)
    assert flow_obj._cloud_session is session
    assert flow_obj._secret_timer is not None

    result = await _submit_and_wait(hass, flow_id, {CONF_CODE: CODE})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == SERIAL
    assert result["data"] == {
        "address": ADDRESS,
        CONF_NAME: SERIAL,
        CONF_LTK: DEMO_LTK,
        CONF_ACCOUNT_ID: ACCOUNT_ID,
    }
    entry = result["result"]
    assert entry.unique_id == ADDRESS

    assert cloud.complete_calls == [{"email": EMAIL, "challenge": "challenge-1", "code": CODE}]
    assert cloud.device_calls == 1
    # Wanted lamp first, then the other Bluetooth lamp; not the Wi-Fi fan.
    assert cloud.fetch_calls == [SERIAL, OTHER_SERIAL]

    cached = peek_cached_key(hass, OTHER_SERIAL)
    assert cached is not None
    assert cached.ltk == OTHER_LTK
    assert cached.account_id == ACCOUNT_ID
    assert set(vars(cached)) == {"ltk", "account_id", "cancel"}
    # The key and the account ID are hidden from the repr.
    assert OTHER_LTK not in repr(cached)
    assert ACCOUNT_ID not in repr(cached)
    assert peek_cached_key(hass, SERIAL) is None
    assert peek_cached_key(hass, WIFI_SERIAL) is None

    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert flow_lamps.lamps[0].is_connected is False  # temporary validation link
    assert flow_lamps.lamps[1].is_connected  # entry session
    # The private cloud session was closed and the timer disarmed.
    assert session.closed
    assert flow_obj._cloud_session is None
    assert flow_obj._secret_timer is None


@pytest.mark.parametrize(("configured", "expected"), [(None, "GB"), ("DE", "DE")])
async def test_country_default(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    flow_lamps: FlowLamps,
    cloud: FakeCloudController,
    configured: str | None,
    expected: str,
) -> None:
    """Country defaults to hass.config.country or GB."""
    hass.config.country = configured
    result = await _start_flow(hass)
    flow_id = result["flow_id"]
    await _choose_sign_in(hass, flow_id)
    # No country key submitted: the schema default is used.
    result = await hass.config_entries.flow.async_configure(
        flow_id, {CONF_EMAIL: EMAIL, CONF_PASSWORD: PASSWORD}
    )
    assert result["step_id"] == "dyson_code"
    assert cloud.countries == [expected]
    hass.config_entries.flow.async_abort(flow_id)
    await hass.async_block_till_done()
    assert all(session.closed for session in cloud.sessions)


async def test_double_submit_sends_one_email(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    flow_lamps: FlowLamps,
    cloud: FakeCloudController,
) -> None:
    """A double submit of the sign-in form only calls begin_login once."""
    result = await _start_flow(hass)
    flow_id = result["flow_id"]
    await _choose_sign_in(hass, flow_id)
    cloud.begin_gate = asyncio.Event()
    payload = {CONF_EMAIL: EMAIL, CONF_PASSWORD: PASSWORD, CONF_COUNTRY: "GB"}

    first = asyncio.create_task(hass.config_entries.flow.async_configure(flow_id, payload))
    second = asyncio.create_task(hass.config_entries.flow.async_configure(flow_id, payload))
    await asyncio.wait_for(cloud.begin_started.wait(), 5)
    for _ in range(5):
        await asyncio.sleep(0)
    cloud.begin_gate.set()
    results = await asyncio.gather(first, second)

    assert cloud.begin_calls == [EMAIL]
    for res in results:
        assert res["type"] is FlowResultType.FORM
        assert res["step_id"] == "dyson_code"

    result = await _submit_and_wait(hass, flow_id, {CONF_CODE: CODE})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert cloud.begin_calls == [EMAIL]


async def test_wrong_code_keeps_challenge_and_can_retry(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    flow_lamps: FlowLamps,
    cloud: FakeCloudController,
) -> None:
    """A wrong code stays on the code form with the same challenge; no new email."""
    result = await _start_flow(hass)
    flow_id = result["flow_id"]
    await _choose_sign_in(hass, flow_id)
    assert (await _submit_sign_in(hass, flow_id))["step_id"] == "dyson_code"
    flow_obj = _flow_obj(hass, flow_id)

    result = await hass.config_entries.flow.async_configure(flow_id, {CONF_CODE: "000000"})
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "dyson_code"
    assert result["errors"] == {"base": "invalid_sign_in"}
    assert result["description_placeholders"]["email"] == EMAIL
    assert cloud.begin_calls == [EMAIL]
    assert [call["challenge"] for call in cloud.complete_calls] == ["challenge-1"]
    assert flow_obj._challenge_id == "challenge-1"
    assert flow_obj._password == PASSWORD

    # A second wrong try still uses the same challenge (no new email).
    result = await hass.config_entries.flow.async_configure(flow_id, {CONF_CODE: "111111"})
    assert result["errors"] == {"base": "invalid_sign_in"}
    assert cloud.begin_calls == [EMAIL]

    result = await _submit_and_wait(hass, flow_id, {CONF_CODE: CODE})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert cloud.begin_calls == [EMAIL]
    assert [call["challenge"] for call in cloud.complete_calls] == [
        "challenge-1",
        "challenge-1",
        "challenge-1",
    ]


async def test_go_back_from_code_requests_a_new_code(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    flow_lamps: FlowLamps,
    cloud: FakeCloudController,
) -> None:
    """The code form offers a way back to correct the password / send a new code."""
    result = await _start_flow(hass)
    flow_id = result["flow_id"]
    await _choose_sign_in(hass, flow_id)
    await _submit_sign_in(hass, flow_id)
    flow_obj = _flow_obj(hass, flow_id)
    assert flow_obj._challenge_id == "challenge-1"

    result = await hass.config_entries.flow.async_configure(flow_id, {CONF_GO_BACK: True})
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "dyson_sign_in"
    assert flow_obj._password is None
    assert flow_obj._challenge_id is None
    # The email is offered again as form text (prefill).
    filled = result["data_schema"]({CONF_PASSWORD: PASSWORD})
    assert filled[CONF_EMAIL] == EMAIL
    assert cloud.begin_calls == [EMAIL]

    result = await _submit_sign_in(hass, flow_id)
    assert result["step_id"] == "dyson_code"
    assert cloud.begin_calls == [EMAIL, EMAIL]
    result = await _submit_and_wait(hass, flow_id, {CONF_CODE: CODE})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert [call["challenge"] for call in cloud.complete_calls] == ["challenge-2"]


async def test_wrong_password_error_allows_going_back(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    flow_lamps: FlowLamps,
    cloud: FakeCloudController,
) -> None:
    """A wrong password shows the combined error; going back fixes it."""
    result = await _start_flow(hass)
    flow_id = result["flow_id"]
    await _choose_sign_in(hass, flow_id)
    assert (await _submit_sign_in(hass, flow_id, password="wrong-password"))["step_id"] == (
        "dyson_code"
    )
    result = await hass.config_entries.flow.async_configure(flow_id, {CONF_CODE: CODE})
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "dyson_code"
    assert result["errors"] == {"base": "invalid_sign_in"}
    assert cloud.begin_calls == [EMAIL]

    result = await hass.config_entries.flow.async_configure(flow_id, {CONF_GO_BACK: True})
    assert result["step_id"] == "dyson_sign_in"
    assert (await _submit_sign_in(hass, flow_id))["step_id"] == "dyson_code"
    result = await _submit_and_wait(hass, flow_id, {CONF_CODE: CODE})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert cloud.begin_calls == [EMAIL, EMAIL]


async def test_rate_limit_on_begin_login(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    flow_lamps: FlowLamps,
    cloud: FakeCloudController,
) -> None:
    """Rate limits are reported with the wait when known, without retries."""
    result = await _start_flow(hass)
    flow_id = result["flow_id"]
    await _choose_sign_in(hass, flow_id)

    cloud.begin_error = CloudRateLimitError(42)
    result = await _submit_sign_in(hass, flow_id)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "dyson_sign_in"
    assert result["errors"] == {"base": "rate_limited"}
    assert result["description_placeholders"]["retry_after"] == "42"
    assert cloud.begin_calls == [EMAIL]
    flow_obj = _flow_obj(hass, flow_id)
    assert flow_obj._password is None

    # No automatic retry.
    await hass.async_block_till_done()
    await asyncio.sleep(0.05)
    assert cloud.begin_calls == [EMAIL]

    cloud.begin_error = CloudRateLimitError(None)
    result = await _submit_sign_in(hass, flow_id)
    assert result["errors"] == {"base": "rate_limited_unknown"}
    assert "retry_after" not in result["description_placeholders"]
    assert cloud.begin_calls == [EMAIL, EMAIL]

    cloud.begin_error = None
    assert (await _submit_sign_in(hass, flow_id))["step_id"] == "dyson_code"
    assert cloud.begin_calls == [EMAIL, EMAIL, EMAIL]


async def test_rate_limit_and_cloud_errors_on_complete_login(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    flow_lamps: FlowLamps,
    cloud: FakeCloudController,
) -> None:
    """Code step errors keep the challenge and can be retried without a new email."""
    result = await _start_flow(hass)
    flow_id = result["flow_id"]
    await _choose_sign_in(hass, flow_id)
    await _submit_sign_in(hass, flow_id)
    flow_obj = _flow_obj(hass, flow_id)

    cloud.complete_error = CloudRateLimitError(7)
    result = await hass.config_entries.flow.async_configure(flow_id, {CONF_CODE: CODE})
    assert result["step_id"] == "dyson_code"
    assert result["errors"] == {"base": "rate_limited"}
    assert result["description_placeholders"]["retry_after"] == "7"
    assert flow_obj._challenge_id == "challenge-1"

    cloud.complete_error = CloudRateLimitError(None)
    result = await hass.config_entries.flow.async_configure(flow_id, {CONF_CODE: CODE})
    assert result["errors"] == {"base": "rate_limited_unknown"}

    cloud.complete_error = CloudError("Dyson is down")
    result = await hass.config_entries.flow.async_configure(flow_id, {CONF_CODE: CODE})
    assert result["step_id"] == "dyson_code"
    assert result["errors"] == {"base": "cloud_error"}
    assert flow_obj._challenge_id == "challenge-1"
    assert flow_obj._password == PASSWORD

    cloud.complete_error = None
    result = await _submit_and_wait(hass, flow_id, {CONF_CODE: CODE})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert cloud.begin_calls == [EMAIL]
    assert {call["challenge"] for call in cloud.complete_calls} == {"challenge-1"}


async def test_begin_login_auth_and_cloud_errors(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    flow_lamps: FlowLamps,
    cloud: FakeCloudController,
) -> None:
    """A rejected or unreachable begin_login is shown on the sign-in form."""
    result = await _start_flow(hass)
    flow_id = result["flow_id"]
    await _choose_sign_in(hass, flow_id)
    flow_obj = _flow_obj(hass, flow_id)

    # Unknown email -> CloudAuthError from the fake.
    result = await _submit_sign_in(hass, flow_id, email="nobody@example.invalid")
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "dyson_sign_in"
    assert result["errors"] == {"base": "invalid_sign_in"}
    assert flow_obj._password is None
    assert flow_obj._email is None

    cloud.begin_error = CloudError("Dyson is down")
    result = await _submit_sign_in(hass, flow_id)
    assert result["step_id"] == "dyson_sign_in"
    assert result["errors"] == {"base": "cloud_error"}
    assert flow_obj._password is None

    cloud.begin_error = None
    result = await _submit_sign_in(hass, flow_id)
    assert result["step_id"] == "dyson_code"
    result = await _submit_and_wait(hass, flow_id, {CONF_CODE: CODE})
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_lamp_not_on_account_then_right_account(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    flow_lamps: FlowLamps,
    cloud: FakeCloudController,
) -> None:
    """A lamp missing from the account asks to use MyDyson or the right account."""
    # Account 1 knows only the other lamp; account 2 owns this lamp.
    cloud.accounts[EMAIL].devices = [
        CloudDevice(serial=OTHER_SERIAL, name="Other lamp", is_bluetooth_light=True)
    ]
    cloud.accounts[EMAIL].ltks = {OTHER_SERIAL: OTHER_LTK}
    cloud.add_account(OTHER_EMAIL, OTHER_PASSWORD, OTHER_ACCOUNT_ID, lamps={SERIAL: DEMO_LTK})
    flow_lamps.per_address[ADDRESS] = {"account_id": OTHER_ACCOUNT_ID}

    result = await _start_flow(hass)
    flow_id = result["flow_id"]
    result = await _sign_in(hass, flow_id)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "dyson_sign_in"
    assert result["errors"] == {"base": "lamp_not_on_account"}
    # The lamp was not listed, so its key was requested with its serial and
    # the 404 meant it is not on this account.
    assert cloud.fetch_calls == [SERIAL]
    assert peek_cached_key(hass, OTHER_SERIAL) is None
    assert flow_lamps.lamps == []
    flow_obj = _flow_obj(hass, flow_id)
    assert flow_obj._token is None
    assert flow_obj._cloud is None
    assert flow_obj._cloud_session is None
    assert flow_obj._email is None
    assert flow_obj._password is None
    assert flow_obj._secret_timer is None
    assert all(session.closed for session in cloud.sessions)

    # Sign in with the account that owns the lamp.
    assert (await _submit_sign_in(hass, flow_id, email=OTHER_EMAIL, password=OTHER_PASSWORD))[
        "step_id"
    ] == "dyson_code"
    result = await _submit_and_wait(hass, flow_id, {CONF_CODE: CODE})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_LTK] == DEMO_LTK
    assert result["data"][CONF_ACCOUNT_ID] == OTHER_ACCOUNT_ID
    assert cloud.begin_calls == [EMAIL, OTHER_EMAIL]
    assert cloud.fetch_calls == [SERIAL, SERIAL]
    await hass.async_block_till_done()
    assert all(session.closed for session in cloud.sessions)


async def test_name_that_is_not_a_serial_is_not_on_account(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    flow_lamps: FlowLamps,
    cloud: FakeCloudController,
) -> None:
    """An advertised name that is not a serial cannot be matched to the account."""
    result = await _start_flow(hass, name=LAMP_NAME)
    flow_id = result["flow_id"]
    result = await _sign_in(hass, flow_id)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "dyson_sign_in"
    assert result["errors"] == {"base": "lamp_not_on_account"}
    # Not listed under that name: requested with the advertised serial, 404.
    assert cloud.fetch_calls == ["DYSON LIGHTCYCLE"]
    assert flow_lamps.lamps == []


async def test_devices_listing_failure_still_fetches_wanted_key(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    flow_lamps: FlowLamps,
    cloud: FakeCloudController,
) -> None:
    """If listing devices fails, the wanted lamp's key is fetched anyway."""
    cloud.devices_error = CloudError("manifest down")
    result = await _start_flow(hass)
    flow_id = result["flow_id"]
    result = await _sign_in(hass, flow_id)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_LTK] == DEMO_LTK
    assert cloud.device_calls == 1
    assert cloud.fetch_calls == [SERIAL]
    assert peek_cached_key(hass, OTHER_SERIAL) is None


async def test_devices_listing_failure_and_unknown_lamp(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    flow_lamps: FlowLamps,
    cloud: FakeCloudController,
) -> None:
    """Listing failed and the direct fetch says the lamp is not registered."""
    cloud.devices_error = CloudError("manifest down")
    cloud.ltk_errors[SERIAL] = CloudDeviceNotFoundError("not registered")
    result = await _start_flow(hass)
    flow_id = result["flow_id"]
    result = await _sign_in(hass, flow_id)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "dyson_sign_in"
    assert result["errors"] == {"base": "lamp_not_on_account"}
    assert cloud.fetch_calls == [SERIAL]


async def test_fetch_wanted_key_failure(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    flow_lamps: FlowLamps,
    cloud: FakeCloudController,
) -> None:
    """A cloud failure while fetching the wanted key starts sign-in over."""
    cloud.ltk_errors[SERIAL] = CloudError("ltk endpoint down")
    result = await _start_flow(hass)
    flow_id = result["flow_id"]
    result = await _sign_in(hass, flow_id)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "dyson_sign_in"
    assert result["errors"] == {"base": "cloud_error"}
    flow_obj = _flow_obj(hass, flow_id)
    assert flow_obj._token is None
    assert flow_obj._cloud is None
    assert flow_obj._cloud_session is None
    assert flow_obj._email is None
    assert flow_obj._password is None
    assert flow_obj._account_id is None
    assert flow_obj._secret_timer is None
    await hass.async_block_till_done()
    assert all(session.closed for session in cloud.sessions)

    # The flow is back on the sign-in form; signing in again works once Dyson
    # answers.
    cloud.ltk_errors.clear()
    assert (await _submit_sign_in(hass, flow_id))["step_id"] == "dyson_code"
    result = await _submit_and_wait(hass, flow_id, {CONF_CODE: CODE})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert cloud.begin_calls == [EMAIL, EMAIL]


async def test_other_lamp_key_failure_does_not_fail_this_lamp(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    flow_lamps: FlowLamps,
    cloud: FakeCloudController,
) -> None:
    """A failure for another lamp on the account is ignored."""
    cloud.ltk_errors[OTHER_SERIAL] = CloudError("other lamp failed")
    result = await _start_flow(hass)
    flow_id = result["flow_id"]
    result = await _sign_in(hass, flow_id)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert cloud.fetch_calls == [SERIAL, OTHER_SERIAL]
    assert peek_cached_key(hass, OTHER_SERIAL) is None


async def test_unreachable_lamp_keeps_key_for_retry(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    flow_lamps: FlowLamps,
    cloud: FakeCloudController,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After sign-in, an unreachable lamp can be retried without signing in again."""
    flow_lamps.kwargs = {"fail_connects": 10**6}
    monkeypatch.setattr(config_flow.const, "CONNECT_TIMEOUT", 0.4)

    result = await _start_flow(hass)
    flow_id = result["flow_id"]
    result = await _sign_in(hass, flow_id)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "retry_connection"
    assert result["errors"] == {"base": "cannot_connect"}
    assert cloud.begin_calls == [EMAIL]
    assert len(cloud.complete_calls) == 1
    assert cloud.fetch_calls == [SERIAL, OTHER_SERIAL]
    flow_obj = _flow_obj(hass, flow_id)
    assert flow_obj._key_source == "signin"
    assert flow_obj._pending[CONF_LTK] == DEMO_LTK
    assert flow_obj._email is None
    assert flow_obj._password is None
    assert flow_obj._token is None
    assert flow_obj._secret_timer is not None
    assert not flow_lamps.lamps[0].is_connected

    # Still unreachable: the retry form comes back with the error.
    result = await _submit_and_wait(hass, flow_id, {})
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "retry_connection"
    assert result["errors"] == {"base": "cannot_connect"}
    assert cloud.begin_calls == [EMAIL]
    assert len(cloud.complete_calls) == 1

    # The lamp is reachable now: the kept key connects without another sign-in.
    flow_lamps.kwargs = {}
    result = await _submit_and_wait(hass, flow_id, {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_LTK] == DEMO_LTK
    assert result["data"][CONF_ACCOUNT_ID] == ACCOUNT_ID
    assert cloud.begin_calls == [EMAIL]
    assert len(cloud.complete_calls) == 1
    assert cloud.fetch_calls == [SERIAL, OTHER_SERIAL]
    await hass.async_block_till_done()
    entry = result["result"]
    assert entry.state is ConfigEntryState.LOADED
    assert flow_obj._secret_timer is None
    assert all(session.closed for session in cloud.sessions)


async def test_open_flow_gets_confirm_step_via_http_view(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    flow_lamps: FlowLamps,
    cloud: FakeCloudController,
    hass_client: Any,
) -> None:
    """An already open flow for another lamp re-renders to the confirm step."""
    assert await async_setup_component(hass, "http", {})
    assert await async_setup_component(hass, "config", {})
    flow_lamps.per_address[OTHER_ADDRESS] = {"ltk": OTHER_LTK}

    # Lamp B's flow is already open and waiting at the menu.
    flow_a = await _start_flow(hass)
    flow_b = await _init_bluetooth_flow(
        hass, make_service_info(address=OTHER_ADDRESS, name=OTHER_SERIAL)
    )
    assert flow_b["type"] is FlowResultType.MENU
    flow_a_id = flow_a["flow_id"]
    flow_b_id = flow_b["flow_id"]

    # Signing in from lamp A's flow fetches and caches lamp B's key.
    result = await _sign_in(hass, flow_a_id)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert peek_cached_key(hass, OTHER_SERIAL) is not None

    # Reopening flow B (GET on the real HTTP view) re-runs its current step.
    client = await hass_client()
    url = f"/api/config/config_entries/flow/{flow_b_id}"
    response = await client.get(url)
    assert response.status == 200
    data = await response.json()
    assert data["type"] == "form"
    assert data["step_id"] == "confirm_cached"
    assert data["description_placeholders"] == {
        "name": OTHER_SERIAL,
        "address": OTHER_ADDRESS,
    }
    assert "menu_options" not in data
    progress = [
        flow for flow in hass.config_entries.flow.async_progress() if flow["flow_id"] == flow_b_id
    ]
    assert progress[0]["step_id"] == "confirm_cached"

    # Confirming through the HTTP view creates the entry for lamp B.
    response = await client.post(url, json={})
    assert response.status == 200
    data = await response.json()
    assert data["type"] == "progress"
    assert data["step_id"] == "connecting"
    await hass.async_block_till_done()
    response = await client.get(url)
    assert response.status == 200
    data = await response.json()
    assert data["type"] == "create_entry"
    assert data["result"]["title"] == OTHER_SERIAL
    assert data["result"]["domain"] == DOMAIN

    await hass.async_block_till_done()
    entries = hass.config_entries.async_entries(DOMAIN)
    assert {entry.unique_id for entry in entries} == {ADDRESS, OTHER_ADDRESS}
    entry_b = next(entry for entry in entries if entry.unique_id == OTHER_ADDRESS)
    assert entry_b.data[CONF_LTK] == OTHER_LTK
    assert entry_b.data[CONF_ACCOUNT_ID] == ACCOUNT_ID
    assert entry_b.state is ConfigEntryState.LOADED
    assert peek_cached_key(hass, OTHER_SERIAL) is None
    # Both entries connected to their own lamps, each with its own key.
    assert flow_lamps.owner(ADDRESS) is not None
    assert flow_lamps.owner(OTHER_ADDRESS) is not None
    assert flow_lamps.owner(ADDRESS) is not flow_lamps.owner(OTHER_ADDRESS)
    assert cloud.begin_calls == [EMAIL]


async def test_new_flow_uses_cached_key_directly(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    flow_lamps: FlowLamps,
    cloud: FakeCloudController,
) -> None:
    """A flow opened while a cached key exists starts at the confirm step."""
    flow_lamps.per_address[OTHER_ADDRESS] = {"ltk": OTHER_LTK}
    store_cached_key(hass, OTHER_SERIAL, OTHER_LTK, ACCOUNT_ID)

    result = await _init_bluetooth_flow(
        hass, make_service_info(address=OTHER_ADDRESS, name=OTHER_SERIAL)
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "confirm_cached"
    assert result["description_placeholders"] == {
        "name": OTHER_SERIAL,
        "address": OTHER_ADDRESS,
    }
    flow_id = result["flow_id"]
    # Re-rendering keeps the confirm step and does not consume the key.
    again = await hass.config_entries.flow.async_configure(flow_id)
    assert again["step_id"] == "confirm_cached"
    assert peek_cached_key(hass, OTHER_SERIAL) is not None

    result = await _submit_and_wait(hass, flow_id, {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_LTK] == OTHER_LTK
    assert result["data"][CONF_ACCOUNT_ID] == ACCOUNT_ID
    assert peek_cached_key(hass, OTHER_SERIAL) is None
    assert cloud.begin_calls == []


async def test_cached_key_rejected_shows_key_rejected_menu(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    flow_lamps: FlowLamps,
    cloud: FakeCloudController,
) -> None:
    """A cached key that the lamp rejects shows a menu step saying so."""
    # The lamp expects DEMO_LTK, but the cache holds a different key.
    flow_lamps.per_address[OTHER_ADDRESS] = {"ltk": DEMO_LTK}
    store_cached_key(hass, OTHER_SERIAL, OTHER_LTK, ACCOUNT_ID)
    result = await _init_bluetooth_flow(
        hass, make_service_info(address=OTHER_ADDRESS, name=OTHER_SERIAL)
    )
    assert result["step_id"] == "confirm_cached"
    flow_id = result["flow_id"]

    result = await _submit_and_wait(hass, flow_id, {})
    assert result["type"] is FlowResultType.MENU
    assert result["step_id"] == STEP_KEY_REJECTED
    assert list(result["menu_options"]) == ["dyson_sign_in", "manual_key"]
    assert result["description_placeholders"] == {
        "name": OTHER_SERIAL,
        "address": OTHER_ADDRESS,
    }
    assert peek_cached_key(hass, OTHER_SERIAL) is None
    assert cloud.begin_calls == []

    # The rejected menu's manual path still works.
    result = await choose_manual_key(hass, flow_id)
    assert result["step_id"] == "confirm"
    result = await _submit_and_wait(
        hass, flow_id, {CONF_LTK: DEMO_LTK, CONF_ACCOUNT_ID: ACCOUNT_ID}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_cached_key_dropped_by_timer_at_expiry(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    flow_lamps: FlowLamps,
    cloud: FakeCloudController,
) -> None:
    """After an hour the cached key is dropped by its timer."""
    flow_lamps.per_address[OTHER_ADDRESS] = {"ltk": OTHER_LTK}
    result = await _start_flow(hass)
    flow_id = result["flow_id"]
    result = await _sign_in(hass, flow_id)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert peek_cached_key(hass, OTHER_SERIAL) is not None

    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=CACHED_KEY_TTL + 1))
    await hass.async_block_till_done()

    assert peek_cached_key(hass, OTHER_SERIAL) is None
    assert not hass.data.get(CACHED_KEYS)
    # A flow for the other lamp is back to the normal menu.
    result = await _init_bluetooth_flow(
        hass, make_service_info(address=OTHER_ADDRESS, name=OTHER_SERIAL)
    )
    assert result["type"] is FlowResultType.MENU


async def test_secrets_cleared_on_success_and_not_logged(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    flow_lamps: FlowLamps,
    cloud: FakeCloudController,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Email, password, code and token never leak and are cleared on success."""
    caplog.set_level(logging.DEBUG)
    caplog.clear()
    result = await _start_flow(hass)
    flow_id = result["flow_id"]
    await _choose_sign_in(hass, flow_id)
    await _submit_sign_in(hass, flow_id)
    flow_obj = _flow_obj(hass, flow_id)
    assert flow_obj._password == PASSWORD
    assert flow_obj._email == EMAIL
    assert flow_obj._token is None

    result = await _submit_and_wait(hass, flow_id, {CONF_CODE: CODE})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    entry = result["result"]

    # Everything secret on the flow object is gone after success.
    assert flow_obj._email is None
    assert flow_obj._password is None
    assert flow_obj._challenge_id is None
    assert flow_obj._token is None
    assert flow_obj._cloud is None
    assert flow_obj._account_id is None
    assert flow_obj._pending is None
    assert flow_obj._key_source is None
    assert flow_obj._begin_task is None
    assert flow_obj._complete_task is None
    assert flow_obj._cloud_session is None
    assert flow_obj._secret_timer is None
    await hass.async_block_till_done()
    assert all(session.closed for session in cloud.sessions)

    # The entry holds only the lamp's own data.
    assert set(entry.data) == {"address", CONF_NAME, CONF_LTK, CONF_ACCOUNT_ID}
    entry_text = json.dumps(dict(entry.data))
    for secret in (EMAIL, PASSWORD, CODE, "fake-token-"):
        assert secret not in entry_text
    assert EMAIL not in json.dumps(hass.config_entries.flow.async_progress())

    logged = caplog.text
    for secret in (EMAIL, PASSWORD, CODE, "fake-token-"):
        assert secret not in logged, f"secret {secret!r} leaked into the log"


async def test_abort_and_dialog_close_clear_secrets(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    flow_lamps: FlowLamps,
    cloud: FakeCloudController,
    hass_client: Any,
) -> None:
    """Aborting or closing the dialog clears the flow's sign-in secrets."""
    assert await async_setup_component(hass, "http", {})
    assert await async_setup_component(hass, "config", {})

    # Abort while waiting for the code.
    result = await _start_flow(hass)
    flow_id = result["flow_id"]
    await _choose_sign_in(hass, flow_id)
    await _submit_sign_in(hass, flow_id)
    flow_obj = _flow_obj(hass, flow_id)
    assert flow_obj._email == EMAIL
    assert flow_obj._password == PASSWORD
    assert flow_obj._challenge_id == "challenge-1"
    assert flow_obj._cloud is not None
    assert cloud.begin_calls == [EMAIL]

    hass.config_entries.flow.async_abort(flow_id)
    await hass.async_block_till_done()
    for attr in ("_email", "_password", "_challenge_id", "_token", "_cloud", "_account_id"):
        assert getattr(flow_obj, attr) is None
    assert flow_obj._cloud_session is None
    assert flow_obj._secret_timer is None
    assert cloud.sessions[0].closed

    # Close the dialog (HTTP DELETE, as the frontend does) while waiting for the code.
    result = await _start_flow(hass)
    flow_id = result["flow_id"]
    await _choose_sign_in(hass, flow_id)
    await _submit_sign_in(hass, flow_id)
    flow_obj = _flow_obj(hass, flow_id)
    assert flow_obj._password == PASSWORD
    assert cloud.begin_calls == [EMAIL, EMAIL]

    client = await hass_client()
    response = await client.delete(f"/api/config/config_entries/flow/{flow_id}")
    assert response.status == 200
    await hass.async_block_till_done()
    for attr in ("_email", "_password", "_challenge_id", "_token", "_cloud", "_account_id"):
        assert getattr(flow_obj, attr) is None
    assert flow_obj._cloud_session is None
    assert flow_obj._secret_timer is None
    assert all(session.closed for session in cloud.sessions)
    assert not [f for f in hass.config_entries.flow.async_progress() if f["flow_id"] == flow_id]


async def test_dialog_closed_during_complete_login_stops_and_clears(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    flow_lamps: FlowLamps,
    cloud: FakeCloudController,
) -> None:
    """Closing the dialog while Dyson is verifying the code stops the sign-in."""
    result = await _start_flow(hass)
    flow_id = result["flow_id"]
    await _choose_sign_in(hass, flow_id)
    await _submit_sign_in(hass, flow_id)
    flow_obj = _flow_obj(hass, flow_id)

    cloud.complete_gate = asyncio.Event()
    task = asyncio.create_task(hass.config_entries.flow.async_configure(flow_id, {CONF_CODE: CODE}))
    await asyncio.wait_for(cloud.complete_started.wait(), 5)

    # The dialog is closed before Dyson answers.
    hass.config_entries.flow.async_abort(flow_id)
    await hass.async_block_till_done()
    assert flow_obj._email is None
    assert flow_obj._password is None
    assert flow_obj._challenge_id is None
    assert flow_obj._token is None
    assert flow_obj._cloud is None

    cloud.complete_gate.set()
    outcome = await asyncio.gather(task, return_exceptions=True)
    await hass.async_block_till_done()
    # The in-flight request was cancelled and nothing was fetched.
    assert isinstance(outcome[0], asyncio.CancelledError)
    assert cloud.device_calls == 0
    assert cloud.fetch_calls == []
    assert flow_obj._token is None
    assert flow_obj._account_id is None
    assert flow_obj._complete_task is None
    assert flow_obj._secret_timer is None
    assert all(session.closed for session in cloud.sessions)
    assert hass.config_entries.async_entries(DOMAIN) == []
    assert not [
        flow for flow in hass.config_entries.flow.async_progress() if flow["flow_id"] == flow_id
    ]


async def test_reauth_menu_and_sign_in_updates_entry(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    flow_lamps: FlowLamps,
    cloud: FakeCloudController,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reauth starts at the menu; signing in swaps the key and reloads."""
    entry = await setup_entry(hass, make_entry(**{CONF_NAME: SERIAL}))
    await hass.async_block_till_done()
    await wait_until(lambda: entry.runtime_data.session.connected)
    old_session = entry.runtime_data.session
    old_lamp = flow_lamps.owner(ADDRESS)
    assert old_lamp is not None

    # The lamp no longer accepts the stored key: the old session, resumed
    # after the validation, must not reconnect with it.
    async def _refuse_connect() -> None:
        raise LampConnectionError("lamp refuses the stored key")

    monkeypatch.setattr(old_lamp, "connect", _refuse_connect)
    # The lamp now only accepts the new key from the account.
    cloud.accounts[EMAIL].ltks[SERIAL] = OTHER_LTK
    flow_lamps.per_address[ADDRESS] = {"ltk": OTHER_LTK}

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_REAUTH, "entry_id": entry.entry_id}
    )
    assert result["type"] is FlowResultType.MENU
    assert list(result["menu_options"]) == ["dyson_sign_in", "manual_key"]
    flow_id = result["flow_id"]

    result = await _sign_in(hass, flow_id)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert entry.data[CONF_LTK] == OTHER_LTK
    assert entry.data[CONF_ACCOUNT_ID] == ACCOUNT_ID
    assert cloud.fetch_calls == [SERIAL, OTHER_SERIAL]
    assert peek_cached_key(hass, OTHER_SERIAL) is not None
    assert old_lamp is not None

    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data.session is not old_session
    await wait_until(lambda: entry.runtime_data.session.connected)
    # The reload stopped the resumed old session and the new one connected.
    await wait_until(lambda: not old_session.connected and not old_lamp.is_connected)
    assert flow_lamps.owner(ADDRESS) is flow_lamps.lamps[-1]
    assert not flow_lamps.links["violations"]
    assert all(session.closed for session in cloud.sessions)


async def test_reconfigure_menu_and_sign_in_updates_entry(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    flow_lamps: FlowLamps,
    cloud: FakeCloudController,
) -> None:
    """Reconfigure starts at the menu; signing in updates the keys and reloads."""
    entry = await setup_entry(hass, make_entry(**{CONF_NAME: SERIAL}))
    await hass.async_block_till_done()
    await wait_until(lambda: entry.runtime_data.session.connected)
    old_session = entry.runtime_data.session

    cloud.accounts[EMAIL].ltks[SERIAL] = OTHER_LTK
    flow_lamps.per_address[ADDRESS] = {"ltk": OTHER_LTK}

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
    )
    assert result["type"] is FlowResultType.MENU
    assert list(result["menu_options"]) == ["dyson_sign_in", "manual_key"]
    flow_id = result["flow_id"]

    result = await _sign_in(hass, flow_id)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_LTK] == OTHER_LTK
    assert entry.data[CONF_ACCOUNT_ID] == ACCOUNT_ID
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data.session is not old_session
    await wait_until(lambda: entry.runtime_data.session.connected)
    await wait_until(lambda: not old_session.connected)
    assert not flow_lamps.links["violations"]
    assert all(session.closed for session in cloud.sessions)


def test_translations_cover_every_step_error_and_abort() -> None:
    """Every step, error, abort and placeholder used by the flow is translated."""
    import pathlib

    path = pathlib.Path(config_flow.__file__).parent / "translations" / "en.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    config = data["config"]
    steps = config["step"]
    errors = config["error"]
    aborts = config["abort"]

    expected_steps = {
        "user",
        config_flow.STEP_MENU,
        config_flow.STEP_KEY_REJECTED,
        config_flow.STEP_DYSON_SIGN_IN,
        config_flow.STEP_DYSON_CODE,
        config_flow.STEP_CONFIRM,
        config_flow.STEP_REAUTH_CONFIRM,
        config_flow.STEP_RECONFIGURE_MANUAL,
        config_flow.STEP_CONFIRM_CACHED,
        config_flow.STEP_RETRY_CONNECTION,
    }
    assert expected_steps <= set(steps)
    for step_id in expected_steps:
        assert steps[step_id].get("title"), step_id
        assert steps[step_id].get("description"), step_id

    for menu_step in (config_flow.STEP_MENU, config_flow.STEP_KEY_REJECTED):
        assert list(steps[menu_step]["menu_options"]) == list(config_flow.MENU_OPTIONS)
        assert steps[menu_step]["menu_options"] == steps[config_flow.STEP_MENU]["menu_options"]
    assert set(steps[config_flow.STEP_DYSON_SIGN_IN]["data"]) == {
        CONF_EMAIL,
        CONF_PASSWORD,
        CONF_COUNTRY,
    }
    assert set(steps[config_flow.STEP_DYSON_CODE]["data"]) == {CONF_CODE, CONF_GO_BACK}
    for step_id in (
        config_flow.STEP_CONFIRM,
        config_flow.STEP_REAUTH_CONFIRM,
        config_flow.STEP_RECONFIGURE_MANUAL,
    ):
        assert set(steps[step_id]["data"]) == {CONF_LTK, CONF_ACCOUNT_ID}
    assert "connecting" in config["progress"]

    expected_errors = {
        "invalid_ltk",
        "invalid_account",
        "invalid_auth",
        "invalid_sign_in",
        "rate_limited",
        "rate_limited_unknown",
        "lamp_not_on_account",
        "lamp_not_identified",
        "cloud_error",
        "cannot_connect",
        "unknown",
    }
    assert set(errors) == expected_errors
    assert "{retry_after}" in errors["rate_limited"]
    assert "password" in errors["invalid_sign_in"].lower()
    assert "code" in errors["invalid_sign_in"].lower()
    assert "MyDyson" in errors["lamp_not_on_account"]

    expected_aborts = {
        "already_configured",
        "already_in_progress",
        "no_devices_found",
        "not_supported",
        "reauth_successful",
        "reconfigure_successful",
        "unknown",
    }
    assert set(aborts) == expected_aborts

    # Every literal error/abort key in the flow source is translated.
    source = pathlib.Path(config_flow.__file__).read_text(encoding="utf-8")
    used_errors = set(re.findall(r'"base": "([a-z_]+)"', source))
    used_errors |= set(re.findall(r'errors\[\w+\] = "([a-z_]+)"', source))
    used_errors |= set(re.findall(r'return "((?:rate_limited)[a-z_]*)"', source))
    assert used_errors <= set(errors), used_errors - set(errors)
    used_aborts = set(re.findall(r'async_abort\(reason="([a-z_]+)"', source))
    assert used_aborts <= set(aborts), used_aborts - set(aborts)
    # Every placeholder in a form error is provided by the form result.
    assert "retry_after" in source


async def test_cached_key_with_unreachable_lamp_then_retry_succeeds(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    flow_lamps: FlowLamps,
    cloud: FakeCloudController,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cached key is kept when the lamp is unreachable and retried without sign-in."""
    flow_lamps.kwargs = {"fail_connects": 10**6}
    monkeypatch.setattr(config_flow.const, "CONNECT_TIMEOUT", 0.4)
    store_cached_key(hass, SERIAL, DEMO_LTK, ACCOUNT_ID)

    result = await _start_flow(hass)
    assert result["step_id"] == "confirm_cached"
    flow_id = result["flow_id"]
    result = await _submit_and_wait(hass, flow_id, {})
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "retry_connection"
    assert result["errors"] == {"base": "cannot_connect"}
    flow_obj = _flow_obj(hass, flow_id)
    assert flow_obj._key_source == "cache"
    assert flow_obj._pending[CONF_LTK] == DEMO_LTK
    assert flow_obj._pending[CONF_ACCOUNT_ID] == ACCOUNT_ID
    assert flow_obj._secret_timer is not None
    assert cloud.begin_calls == []
    assert peek_cached_key(hass, SERIAL) is None

    # Still unreachable: the retry form comes back with the kept key.
    result = await _submit_and_wait(hass, flow_id, {})
    assert result["step_id"] == "retry_connection"
    assert result["errors"] == {"base": "cannot_connect"}
    assert cloud.begin_calls == []

    # Reachable now: no new sign-in is needed.
    flow_lamps.kwargs = {}
    result = await _submit_and_wait(hass, flow_id, {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_LTK] == DEMO_LTK
    assert result["data"][CONF_ACCOUNT_ID] == ACCOUNT_ID
    assert cloud.begin_calls == []
    assert flow_obj._pending is None
    assert flow_obj._secret_timer is None


async def test_abandoned_flow_clears_secrets_by_timer_and_reopens_at_sign_in(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    flow_lamps: FlowLamps,
    cloud: FakeCloudController,
) -> None:
    """An abandoned (never deleted) discovered flow drops its secrets after 15 minutes."""
    result = await _start_flow(hass)
    flow_id = result["flow_id"]
    await _choose_sign_in(hass, flow_id)
    await _submit_sign_in(hass, flow_id)
    flow_obj = _flow_obj(hass, flow_id)
    assert flow_obj._password == PASSWORD
    assert flow_obj._email == EMAIL
    assert flow_obj._challenge_id == "challenge-1"
    assert flow_obj._secret_timer is not None
    session = cloud.sessions[0]
    assert not session.closed

    # Discovered flows are "continued", never DELETEd, so async_remove does not
    # run. The timer has to clear the secrets instead.
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=SIGN_IN_SECRET_TIMEOUT + 1))
    await hass.async_block_till_done()

    assert flow_obj._email is None
    assert flow_obj._password is None
    assert flow_obj._challenge_id is None
    assert flow_obj._token is None
    assert flow_obj._cloud is None
    assert flow_obj._cloud_session is None
    assert flow_obj._secret_timer is None
    assert session.closed
    assert cloud.begin_calls == [EMAIL]

    # Posting the stale code form leads back to sign-in instead of verifying.
    result = await hass.config_entries.flow.async_configure(flow_id, {CONF_CODE: CODE})
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == STEP_DYSON_SIGN_IN
    assert cloud.complete_calls == []
    assert cloud.begin_calls == [EMAIL]
    # Reopening the flow also lands on the sign-in form.
    result = await hass.config_entries.flow.async_configure(flow_id)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == STEP_DYSON_SIGN_IN


@pytest.mark.parametrize("source", [SOURCE_REAUTH, SOURCE_RECONFIGURE])
async def test_successful_check_not_collected_leaves_lamp_online(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    flow_lamps: FlowLamps,
    source: str,
) -> None:
    """A successful reauth/reconfigure check nobody collects resumes the session."""
    entry = await setup_entry(hass)
    await hass.async_block_till_done()
    await wait_for_state(hass, LIGHT_ENTITY, "off")
    old_session = entry.runtime_data.session
    old_lamp = flow_lamps.owner(ADDRESS)
    assert old_lamp is not None

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": source, "entry_id": entry.entry_id}
    )
    assert result["type"] is FlowResultType.MENU
    flow_id = result["flow_id"]
    form = await choose_manual_key(hass, flow_id)
    expected_form = "reauth_confirm" if source == SOURCE_REAUTH else "reconfigure_manual"
    assert form["step_id"] == expected_form
    result = await hass.config_entries.flow.async_configure(
        flow_id, {CONF_LTK: DEMO_LTK, CONF_ACCOUNT_ID: ACCOUNT_ID}
    )
    assert result["type"] is FlowResultType.SHOW_PROGRESS
    await hass.async_block_till_done()

    # Validation succeeded but the flow result was never consumed: the entry's
    # own session was resumed and the lamp is online again (the old key still
    # works, so the reauth flow clears itself as a false alarm).
    await wait_until(lambda: old_session.connected and flow_lamps.owner(ADDRESS) is old_lamp)
    await wait_for_state(hass, LIGHT_ENTITY, "off")
    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data.session is old_session
    assert old_lamp.is_connected

    if source == SOURCE_REAUTH:
        # A working connection clears the false-alarm reauth flow.
        await wait_until(
            lambda: (
                not [
                    flow
                    for flow in hass.config_entries.flow.async_progress()
                    if flow["flow_id"] == flow_id
                ]
            )
        )
        assert entry.data[CONF_LTK] == DEMO_LTK
        assert old_session.connected
        return

    # Collecting the reconfigure result still updates and reloads the entry;
    # the reload stops the resumed session and starts a fresh one.
    result = await hass.config_entries.flow.async_configure(flow_id)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data.session is not old_session
    await wait_until(lambda: entry.runtime_data.session.connected)
    await wait_until(lambda: not old_session.connected and not old_lamp.is_connected)
    await wait_for_state(hass, LIGHT_ENTITY, "off")
    assert not flow_lamps.links["violations"]


async def test_lamp_first_seen_without_name_refreshes_from_advertisement(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    flow_lamps: FlowLamps,
    cloud: FakeCloudController,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A lamp first seen without a name gets it from the last advertisement."""
    named_info = make_service_info(address=ADDRESS, name=SERIAL)
    current: dict[str, Any] = {"info": None}

    def _last_service_info(hass_: HomeAssistant, address: str, connectable: bool = True) -> Any:
        assert address == ADDRESS
        return current["info"]

    monkeypatch.setattr(config_flow, "async_last_service_info", _last_service_info)

    result = await _init_bluetooth_flow(hass, make_service_info(address=ADDRESS, name=""))
    assert result["type"] is FlowResultType.MENU
    # No advertised name is known yet: the address stands in for the name.
    assert result["description_placeholders"]["name"] == ADDRESS
    flow_id = result["flow_id"]

    # A named advertisement was heard since; reopening the flow refreshes it.
    current["info"] = named_info
    result = await hass.config_entries.flow.async_configure(flow_id)
    assert result["type"] is FlowResultType.MENU
    assert result["description_placeholders"]["name"] == SERIAL

    result = await _sign_in(hass, flow_id)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == SERIAL
    assert result["data"][CONF_NAME] == SERIAL
    assert result["data"][CONF_LTK] == DEMO_LTK


async def test_lamp_still_named_by_address_is_not_sent_to_dyson(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    flow_lamps: FlowLamps,
    cloud: FakeCloudController,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The Bluetooth address is never sent to Dyson as a serial."""
    monkeypatch.setattr(
        config_flow,
        "async_last_service_info",
        lambda hass_, address, connectable=True: None,
    )
    result = await _init_bluetooth_flow(hass, make_service_info(address=ADDRESS, name=""))
    assert result["description_placeholders"]["name"] == ADDRESS
    flow_id = result["flow_id"]

    result = await _sign_in(hass, flow_id)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "dyson_sign_in"
    assert result["errors"] == {"base": "lamp_not_identified"}
    assert len(cloud.complete_calls) == 1
    assert cloud.device_calls == 0
    assert cloud.fetch_calls == []
    flow_obj = _flow_obj(hass, flow_id)
    assert flow_obj._cloud is None
    assert flow_obj._cloud_session is None
    assert flow_obj._secret_timer is None
    assert flow_lamps.lamps == []


async def test_unlisted_lamp_key_is_requested_with_advertised_serial(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    flow_lamps: FlowLamps,
    cloud: FakeCloudController,
) -> None:
    """A lamp missing from the device list still gets its key requested."""
    cloud.accounts[EMAIL].devices = [
        CloudDevice(serial=OTHER_SERIAL, name="Other", is_bluetooth_light=True)
    ]
    cloud.accounts[EMAIL].ltks = {OTHER_SERIAL: OTHER_LTK, SERIAL: DEMO_LTK}

    result = await _start_flow(hass)
    flow_id = result["flow_id"]
    result = await _sign_in(hass, flow_id)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_LTK] == DEMO_LTK
    # Wanted lamp requested with its advertised serial, then the other lamp.
    assert cloud.fetch_calls == [SERIAL, OTHER_SERIAL]
    assert peek_cached_key(hass, OTHER_SERIAL) is not None


async def test_serial_is_matched_case_insensitively_and_requested_uppercase(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    flow_lamps: FlowLamps,
    cloud: FakeCloudController,
) -> None:
    """Matching ignores case and any device type; the request uses upper case."""
    cloud.accounts[EMAIL].devices = [
        CloudDevice(serial=SERIAL.lower(), name="Lamp", is_bluetooth_light=False),
        CloudDevice(serial=OTHER_SERIAL, name="Other", is_bluetooth_light=True),
    ]
    cloud.accounts[EMAIL].ltks = {SERIAL: DEMO_LTK, OTHER_SERIAL: OTHER_LTK}

    result = await _start_flow(hass)
    result = await _sign_in(hass, result["flow_id"])
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_LTK] == DEMO_LTK
    assert cloud.fetch_calls == [SERIAL, OTHER_SERIAL]


async def test_unnamed_device_in_list_matches_by_serial(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    flow_lamps: FlowLamps,
    cloud: FakeCloudController,
) -> None:
    """A device without a name is still matched by its serial."""
    cloud.accounts[EMAIL].devices = [
        CloudDevice(serial=SERIAL, name="", is_bluetooth_light=True),
        CloudDevice(serial=OTHER_SERIAL, name="", is_bluetooth_light=True),
    ]

    result = await _start_flow(hass)
    result = await _sign_in(hass, result["flow_id"])
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_LTK] == DEMO_LTK
    assert peek_cached_key(hass, OTHER_SERIAL) is not None


async def test_cached_key_in_reauth(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    flow_lamps: FlowLamps,
    cloud: FakeCloudController,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reauth uses a cached key of the lamp without the menu or a sign-in."""
    entry = await setup_entry(hass, make_entry(**{CONF_NAME: SERIAL}))
    await hass.async_block_till_done()
    await wait_until(lambda: entry.runtime_data.session.connected)
    old_session = entry.runtime_data.session
    old_lamp = flow_lamps.owner(ADDRESS)
    assert old_lamp is not None

    # The lamp no longer accepts the stored key.
    async def _refuse_connect() -> None:
        raise LampConnectionError("lamp refuses the stored key")

    monkeypatch.setattr(old_lamp, "connect", _refuse_connect)
    flow_lamps.per_address[ADDRESS] = {"ltk": OTHER_LTK}
    store_cached_key(hass, SERIAL, OTHER_LTK, ACCOUNT_ID)

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_REAUTH, "entry_id": entry.entry_id}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "confirm_cached"
    assert result["description_placeholders"] == {"name": SERIAL, "address": ADDRESS}
    flow_id = result["flow_id"]

    result = await _submit_and_wait(hass, flow_id, {})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert entry.data[CONF_LTK] == OTHER_LTK
    assert entry.data[CONF_ACCOUNT_ID] == ACCOUNT_ID
    assert peek_cached_key(hass, SERIAL) is None
    assert cloud.begin_calls == []

    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data.session is not old_session
    await wait_until(lambda: entry.runtime_data.session.connected)
    await wait_until(lambda: not old_session.connected)
    assert not flow_lamps.links["violations"]


async def test_cached_key_in_reconfigure(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    flow_lamps: FlowLamps,
    cloud: FakeCloudController,
) -> None:
    """Reconfigure uses a cached key of the lamp without the menu or a sign-in."""
    entry = await setup_entry(hass, make_entry(**{CONF_NAME: SERIAL}))
    await hass.async_block_till_done()
    await wait_until(lambda: entry.runtime_data.session.connected)
    old_session = entry.runtime_data.session
    flow_lamps.per_address[ADDRESS] = {"ltk": OTHER_LTK}
    store_cached_key(hass, SERIAL, OTHER_LTK, ACCOUNT_ID)

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "confirm_cached"
    flow_id = result["flow_id"]

    result = await _submit_and_wait(hass, flow_id, {})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_LTK] == OTHER_LTK
    assert entry.data[CONF_ACCOUNT_ID] == ACCOUNT_ID
    assert peek_cached_key(hass, SERIAL) is None
    assert cloud.begin_calls == []

    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data.session is not old_session
    await wait_until(lambda: entry.runtime_data.session.connected)
    await wait_until(lambda: not old_session.connected)
    assert not flow_lamps.links["violations"]


async def test_cached_key_in_user_picker(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    flow_lamps: FlowLamps,
    cloud: FakeCloudController,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Picking a lamp in the user flow shows the cached-key confirm step."""
    store_cached_key(hass, SERIAL, DEMO_LTK, ACCOUNT_ID)
    infos = [make_service_info(address=ADDRESS, name=SERIAL)]
    monkeypatch.setattr(
        "custom_components.dyson_lightcycle.config_flow.async_discovered_service_info",
        lambda hass_: infos,
    )

    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["step_id"] == "user"
    flow_id = result["flow_id"]
    result = await hass.config_entries.flow.async_configure(flow_id, {CONF_ADDRESS: ADDRESS})
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "confirm_cached"
    result = await _submit_and_wait(hass, flow_id, {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_LTK] == DEMO_LTK
    assert result["data"][CONF_ACCOUNT_ID] == ACCOUNT_ID
    assert cloud.begin_calls == []
    assert peek_cached_key(hass, SERIAL) is None


async def test_closing_during_begin_login_stops_and_clears(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    flow_lamps: FlowLamps,
    cloud: FakeCloudController,
) -> None:
    """Closing the dialog while the code email is requested cancels and clears."""
    result = await _start_flow(hass)
    flow_id = result["flow_id"]
    await _choose_sign_in(hass, flow_id)
    cloud.begin_gate = asyncio.Event()
    task = asyncio.create_task(
        hass.config_entries.flow.async_configure(
            flow_id, {CONF_EMAIL: EMAIL, CONF_PASSWORD: PASSWORD, CONF_COUNTRY: "GB"}
        )
    )
    await asyncio.wait_for(cloud.begin_started.wait(), 5)
    await asyncio.sleep(0)
    flow_obj = _flow_obj(hass, flow_id)
    assert flow_obj._password == PASSWORD
    begin_task = flow_obj._begin_task
    assert begin_task is not None and not begin_task.done()
    session = cloud.sessions[0]

    hass.config_entries.flow.async_abort(flow_id)
    await hass.async_block_till_done()
    outcome = await asyncio.gather(task, return_exceptions=True)
    assert isinstance(outcome[0], asyncio.CancelledError) or (
        outcome[0]["type"] is FlowResultType.ABORT
    )
    await hass.async_block_till_done()

    assert begin_task.done()
    assert flow_obj._email is None
    assert flow_obj._password is None
    assert flow_obj._challenge_id is None
    assert flow_obj._cloud is None
    assert flow_obj._cloud_session is None
    assert flow_obj._secret_timer is None
    assert session.closed
    assert cloud.device_calls == 0
    assert cloud.fetch_calls == []
    assert hass.config_entries.async_entries(DOMAIN) == []


async def test_double_submit_of_code_calls_complete_login_once(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    flow_lamps: FlowLamps,
    cloud: FakeCloudController,
) -> None:
    """A double submit of the code shares one complete_login and key fetch."""
    result = await _start_flow(hass)
    flow_id = result["flow_id"]
    await _choose_sign_in(hass, flow_id)
    assert (await _submit_sign_in(hass, flow_id))["step_id"] == "dyson_code"

    cloud.complete_gate = asyncio.Event()
    first = asyncio.create_task(
        hass.config_entries.flow.async_configure(flow_id, {CONF_CODE: CODE})
    )
    second = asyncio.create_task(
        hass.config_entries.flow.async_configure(flow_id, {CONF_CODE: CODE})
    )
    await asyncio.wait_for(cloud.complete_started.wait(), 5)
    for _ in range(5):
        await asyncio.sleep(0)
    cloud.complete_gate.set()
    results = await asyncio.gather(first, second)

    assert len(cloud.complete_calls) == 1
    for res in results:
        assert res["type"] is FlowResultType.SHOW_PROGRESS
        assert res["step_id"] == "connecting"

    await hass.async_block_till_done()
    result = await hass.config_entries.flow.async_configure(flow_id)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert cloud.device_calls == 1
    assert cloud.fetch_calls == [SERIAL, OTHER_SERIAL]


async def test_cloud_errors_are_logged_as_warnings_without_secrets(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    flow_lamps: FlowLamps,
    cloud: FakeCloudController,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Every CloudError is logged as a warning with only method, path and status."""
    caplog.set_level(logging.WARNING, logger="custom_components.dyson_lightcycle")
    caplog.clear()
    result = await _start_flow(hass)
    flow_id = result["flow_id"]
    await _choose_sign_in(hass, flow_id)

    cloud.begin_error = CloudError(
        "Dyson API POST /v3/userregistration/email/auth failed with HTTP 500"
    )
    result = await _submit_sign_in(hass, flow_id)
    assert result["errors"] == {"base": "cloud_error"}

    cloud.begin_error = None
    assert (await _submit_sign_in(hass, flow_id))["step_id"] == "dyson_code"
    cloud.complete_error = CloudError(
        "Dyson API POST /v3/userregistration/email/verify failed with HTTP 502"
    )
    result = await hass.config_entries.flow.async_configure(flow_id, {CONF_CODE: CODE})
    assert result["errors"] == {"base": "cloud_error"}

    cloud.complete_error = None
    cloud.ltk_errors[SERIAL] = CloudError("Dyson API GET /v1/lec/<serial>/ltk failed with HTTP 503")
    result = await _submit_and_wait(hass, flow_id, {CONF_CODE: CODE})
    assert result["errors"] == {"base": "cloud_error"}

    cloud.ltk_errors.clear()
    cloud.devices_error = CloudError("Dyson API GET /v3/manifest failed with HTTP 500")
    assert (await _submit_sign_in(hass, flow_id))["step_id"] == "dyson_code"
    result = await _submit_and_wait(hass, flow_id, {CONF_CODE: CODE})
    assert result["type"] is FlowResultType.CREATE_ENTRY

    warnings = [
        record.getMessage()
        for record in caplog.records
        if record.name.startswith("custom_components.dyson_lightcycle")
        and record.levelno == logging.WARNING
    ]
    assert any(
        "starting Dyson sign-in" in m
        and "POST /v3/userregistration/email/auth failed with HTTP 500" in m
        for m in warnings
    )
    assert any(
        "completing Dyson sign-in" in m
        and "POST /v3/userregistration/email/verify failed with HTTP 502" in m
        for m in warnings
    )
    assert any(
        "fetching the lamp key" in m and "GET /v1/lec/<serial>/ltk failed with HTTP 503" in m
        for m in warnings
    )
    assert any(
        "listing Dyson devices" in m and "GET /v3/manifest failed with HTTP 500" in m
        for m in warnings
    )
    text = caplog.text
    for secret in (EMAIL, PASSWORD, CODE, "fake-token-"):
        assert secret not in text


async def test_other_lamp_fetch_stops_on_rate_limit(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    flow_lamps: FlowLamps,
    cloud: FakeCloudController,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A rate limit while caching other lamps stops the remaining fetches."""
    third_serial = "ABC-DE-999999"
    cloud.accounts[EMAIL].devices.append(
        CloudDevice(serial=third_serial, name="Third", is_bluetooth_light=True)
    )
    cloud.accounts[EMAIL].ltks[third_serial] = DEMO_LTK
    cloud.ltk_errors[OTHER_SERIAL] = CloudRateLimitError(30)
    caplog.set_level(logging.WARNING, logger="custom_components.dyson_lightcycle.config_flow")
    caplog.clear()

    result = await _start_flow(hass)
    result = await _sign_in(hass, result["flow_id"])
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert cloud.fetch_calls == [SERIAL, OTHER_SERIAL]
    assert peek_cached_key(hass, OTHER_SERIAL) is None
    assert peek_cached_key(hass, third_serial) is None
    warnings = [
        record.getMessage()
        for record in caplog.records
        if record.name.startswith("custom_components.dyson_lightcycle")
        and record.levelno == logging.WARNING
    ]
    assert any("another lamp's key" in m for m in warnings)


async def test_signed_in_key_rejected_shows_key_rejected_menu(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    flow_lamps: FlowLamps,
    cloud: FakeCloudController,
) -> None:
    """A key fetched by sign-in that the lamp rejects shows the key_rejected menu."""
    # The account returns a key the lamp does not accept.
    cloud.accounts[EMAIL].ltks[SERIAL] = OTHER_LTK
    result = await _start_flow(hass)
    flow_id = result["flow_id"]
    result = await _sign_in(hass, flow_id)
    assert result["type"] is FlowResultType.MENU
    assert result["step_id"] == STEP_KEY_REJECTED
    assert list(result["menu_options"]) == ["dyson_sign_in", "manual_key"]
    assert result["description_placeholders"] == {"name": SERIAL, "address": ADDRESS}
    flow_obj = _flow_obj(hass, flow_id)
    assert flow_obj._pending is None
    assert flow_obj._key_source is None
    assert flow_obj._secret_timer is None

    # The manual path is still offered.
    assert (await choose_manual_key(hass, flow_id))["step_id"] == "confirm"


async def test_retry_form_after_timer_cleared_key_leads_to_menu(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    flow_lamps: FlowLamps,
    cloud: FakeCloudController,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The retry form copes with its kept key having been cleared by the timer."""
    flow_lamps.kwargs = {"fail_connects": 10**6}
    monkeypatch.setattr(config_flow.const, "CONNECT_TIMEOUT", 0.4)
    store_cached_key(hass, SERIAL, DEMO_LTK, ACCOUNT_ID)

    result = await _start_flow(hass)
    assert result["step_id"] == "confirm_cached"
    flow_id = result["flow_id"]
    result = await _submit_and_wait(hass, flow_id, {})
    assert result["step_id"] == "retry_connection"
    flow_obj = _flow_obj(hass, flow_id)
    assert flow_obj._pending is not None
    assert flow_obj._secret_timer is not None

    # The abandoned retry form times out and drops the kept key.
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=SIGN_IN_SECRET_TIMEOUT + 1))
    await hass.async_block_till_done()
    assert flow_obj._pending is None
    assert flow_obj._secret_timer is None

    # Submitting or reopening the stale retry form goes to the menu.
    result = await hass.config_entries.flow.async_configure(flow_id, {})
    assert result["type"] is FlowResultType.MENU
    assert result["step_id"] == "menu"
    result = await hass.config_entries.flow.async_configure(flow_id)
    assert result["type"] is FlowResultType.MENU
    assert result["step_id"] == "menu"


async def test_timer_during_validation_rearms_instead_of_clearing(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    flow_lamps: FlowLamps,
    cloud: FakeCloudController,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A timer that fires while validation runs clears nothing and re-arms."""
    scheduled: list[dict[str, Any]] = []

    def _fake_call_later(hass_: HomeAssistant, delay: float, action: Any) -> Any:
        record = {"delay": delay, "action": action, "cancelled": False}
        scheduled.append(record)

        def _cancel() -> None:
            record["cancelled"] = True

        return _cancel

    monkeypatch.setattr(config_flow, "async_call_later", _fake_call_later)
    result = await _start_flow(hass)
    flow_id = result["flow_id"]
    await _choose_sign_in(hass, flow_id)
    assert (await _submit_sign_in(hass, flow_id))["step_id"] == "dyson_code"
    secret_timers = [s for s in scheduled if s["delay"] == SIGN_IN_SECRET_TIMEOUT]
    assert len(secret_timers) == 1

    # Validation hangs on a lamp that never finishes connecting.
    flow_lamps.lamp_class = HangingLamp
    result = await hass.config_entries.flow.async_configure(flow_id, {CONF_CODE: CODE})
    assert result["type"] is FlowResultType.SHOW_PROGRESS
    await wait_until(lambda: len(flow_lamps.lamps) >= 1, timeout=5.0)
    hanging = flow_lamps.lamps[0]
    assert isinstance(hanging, HangingLamp)
    await asyncio.wait_for(hanging.connect_started.wait(), 5)

    flow_obj = _flow_obj(hass, flow_id)
    assert flow_obj._pending[CONF_LTK] == DEMO_LTK
    assert flow_obj._validation_task is not None and not flow_obj._validation_task.done()

    # The 15 minute timer fires while the validation is still running.
    secret_timers[0]["action"](dt_util.utcnow())
    assert flow_obj._pending is not None
    assert flow_obj._pending[CONF_LTK] == DEMO_LTK
    assert flow_obj._secret_timer is not None
    secret_timers = [s for s in scheduled if s["delay"] == SIGN_IN_SECRET_TIMEOUT]
    assert len(secret_timers) == 2
    rearmed = secret_timers[1]
    assert not rearmed["cancelled"]

    # Closing the flow cancels the re-armed timer and clears everything.
    hass.config_entries.flow.async_abort(flow_id)
    await hass.async_block_till_done()
    assert flow_obj._pending is None
    assert flow_obj._secret_timer is None
    assert rearmed["cancelled"]
