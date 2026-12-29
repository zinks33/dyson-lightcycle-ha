"""Config flow for the Dyson Lightcycle integration."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, override

import aiohttp
import probatio
from homeassistant.components.bluetooth import (
    BluetoothServiceInfoBleak,
    async_discovered_service_info,
    async_last_service_info,
)
from homeassistant.config_entries import (
    SOURCE_REAUTH,
    SOURCE_RECONFIGURE,
    ConfigEntryState,
    ConfigFlow,
    ConfigFlowResult,
)
from homeassistant.const import CONF_ADDRESS
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.selector import (
    BooleanSelector,
    CountrySelector,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
from homeassistant.util.hass_dict import HassKey

from . import bleak_transport, const
from .const import (
    CACHED_KEY_TTL,
    CONF_ACCOUNT_ID,
    CONF_CODE,
    CONF_COUNTRY,
    CONF_EMAIL,
    CONF_GO_BACK,
    CONF_LTK,
    CONF_NAME,
    CONF_PASSWORD,
    DEFAULT_COUNTRY,
    DOMAIN,
    SERVICE_UUID,
    SIGN_IN_SECRET_TIMEOUT,
)
from .lib import (
    LampAuthError,
    LampConnectionError,
    LampSession,
    LampTransport,
)
from .lib.cloud import CloudDevice, DysonCloud, normalize_serial
from .lib.errors import (
    CloudAuthError,
    CloudDeviceNotFoundError,
    CloudError,
    CloudRateLimitError,
)

if TYPE_CHECKING:
    from . import DysonLightcycleConfigEntry

_LOGGER = logging.getLogger(__name__)

# Step ids (also the translation keys under config.step / config.progress).
STEP_MENU = "menu"
STEP_KEY_REJECTED = "key_rejected"
STEP_DYSON_SIGN_IN = "dyson_sign_in"
STEP_DYSON_CODE = "dyson_code"
STEP_MANUAL_KEY = "manual_key"
STEP_CONFIRM = "confirm"
STEP_REAUTH_CONFIRM = "reauth_confirm"
STEP_RECONFIGURE_MANUAL = "reconfigure_manual"
STEP_CONFIRM_CACHED = "confirm_cached"
STEP_RETRY_CONNECTION = "retry_connection"
STEP_CONNECTING = "connecting"

MENU_OPTIONS = (STEP_DYSON_SIGN_IN, STEP_MANUAL_KEY)

# Key sources for the lamp keys being validated.
SOURCE_MANUAL = "manual"
SOURCE_SIGN_IN = "signin"
SOURCE_CACHE = "cache"


@dataclass
class CachedLampKey:
    """A key of another lamp on the signed-in account (in memory only)."""

    ltk: str
    account_id: str
    cancel: Callable[[], None] | None = None

    def __repr__(self) -> str:
        return "CachedLampKey(ltk=<hidden>, account_id=<hidden>)"


CACHED_KEYS: HassKey[dict[str, CachedLampKey]] = HassKey("dyson_lightcycle_cached_keys")


def async_create_cloud(session: aiohttp.ClientSession, country: str) -> DysonCloud:
    """Create the Dyson cloud client (patched out in tests)."""
    return DysonCloud(session, country)


def _log_cloud_error(action: str, err: CloudError) -> None:
    _LOGGER.warning("Dyson cloud request failed while %s: %s", action, err)


def _serial_key(value: str) -> str:
    """Normalize a serial for comparison."""
    return normalize_serial((value or "").strip())


def _drop_cached_key(hass: HomeAssistant, key: str, entry: CachedLampKey) -> None:
    cache = hass.data.get(CACHED_KEYS)
    if cache is not None and cache.get(key) is entry:
        cache.pop(key, None)
    if entry.cancel is not None:
        entry.cancel()
        entry.cancel = None


def store_cached_key(hass: HomeAssistant, serial: str, ltk: str, account_id: str) -> None:
    """Remember another lamp's key for an hour, in memory only."""
    key = _serial_key(serial)
    if not key:
        return
    cache = hass.data.setdefault(CACHED_KEYS, {})
    if (previous := cache.pop(key, None)) is not None and previous.cancel is not None:
        previous.cancel()
    entry = CachedLampKey(ltk=ltk, account_id=account_id)

    @callback
    def _expire(_now: datetime) -> None:
        _drop_cached_key(hass, key, entry)

    entry.cancel = async_call_later(hass, CACHED_KEY_TTL, _expire)
    cache[key] = entry


def peek_cached_key(hass: HomeAssistant, serial: str) -> CachedLampKey | None:
    """Return a cached key without using it."""
    key = _serial_key(serial)
    cache = hass.data.get(CACHED_KEYS)
    if not key or not cache:
        return None
    return cache.get(key)


def take_cached_key(hass: HomeAssistant, serial: str) -> CachedLampKey | None:
    """Return a cached key and remove it (used once)."""
    key = _serial_key(serial)
    entry = peek_cached_key(hass, serial)
    if entry is None:
        return None
    cache = hass.data.get(CACHED_KEYS)
    if cache is not None:
        cache.pop(key, None)
    if entry.cancel is not None:
        entry.cancel()
        entry.cancel = None
    return entry


def clear_cached_keys(hass: HomeAssistant) -> None:
    """Drop all cached keys and their expiry timers."""
    cache = hass.data.pop(CACHED_KEYS, None)
    if not cache:
        return
    for entry in cache.values():
        if entry.cancel is not None:
            entry.cancel()
            entry.cancel = None


def _rate_limit_error(err: CloudRateLimitError) -> str:
    return "rate_limited" if err.retry_after is not None else "rate_limited_unknown"


def _normalize_ltk(value: str) -> str | None:
    """Return the 32 hex characters of a lamp key, tolerating separators."""
    hex_string = re.sub(r"[^0-9a-fA-F]", "", value)
    if len(hex_string) != 32:
        return None
    return hex_string.lower()


def _normalize_account_id(value: str) -> str | None:
    """Return the canonical spelling of a Dyson account UUID."""
    try:
        return str(uuid.UUID(value.strip()))
    except ValueError, AttributeError:
        return None


def is_lamp(info: BluetoothServiceInfoBleak) -> bool:
    """Return whether the advertisement carries the lamp service."""
    return any(uuid_str.lower() == SERVICE_UUID for uuid_str in info.service_uuids)


def _advertised_name(info: BluetoothServiceInfoBleak) -> str:
    """Return the advertised name, or an empty string when there is none."""
    name = (info.name or "").strip()
    if not name and info.device is not None:
        name = (info.device.name or "").strip()
    return name


def _keys_schema(*, optional: bool) -> probatio.Schema:
    if optional:
        ltk_field = probatio.Optional(CONF_LTK, default="")
        account_field = probatio.Optional(CONF_ACCOUNT_ID, default="")
    else:
        ltk_field = probatio.Required(CONF_LTK)
        account_field = probatio.Required(CONF_ACCOUNT_ID)
    return probatio.Schema(
        {
            ltk_field: TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD)),
            account_field: TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD)),
        }
    )


class DysonLightcycleConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for a Dyson Lightcycle lamp."""

    VERSION = 1

    def __init__(self) -> None:
        self._address: str | None = None
        self._name: str | None = None
        self._discovered: dict[str, BluetoothServiceInfoBleak] = {}
        self._pending: dict[str, Any] | None = None
        self._validation_task: asyncio.Task[dict[str, str]] | None = None
        self._temp_session: LampSession | None = None
        # The entry's own session while it is stopped for a reauth/reconfigure
        # validation, together with the entry that owns it.
        self._paused: tuple[DysonLightcycleConfigEntry, LampSession] | None = None
        self._key_source: str | None = None
        # Dyson sign-in state. Email, password, code, token and the cloud
        # client live only on this flow object and are cleared as soon as they
        # are no longer needed.
        self._email: str | None = None
        self._password: str | None = None
        self._country: str | None = None
        self._cloud: DysonCloud | None = None
        self._cloud_session: aiohttp.ClientSession | None = None
        self._challenge_id: str | None = None
        self._begin_task: asyncio.Task[str] | None = None
        self._complete_task: asyncio.Task[ConfigFlowResult | None] | None = None
        self._token: str | None = None
        self._account_id: str | None = None
        self._secret_timer: Callable[[], None] | None = None
        self._removed = False

    # ---------------------------------------------------------- housekeeping

    @callback
    def _reset_keys(self) -> None:
        """Forget the lamp keys held for validation."""
        self._key_source = None
        self._pending = None

    @callback
    def _cancel_secret_timer(self) -> None:
        if self._secret_timer is not None:
            self._secret_timer()
            self._secret_timer = None

    @callback
    def _arm_secret_timer(self) -> None:
        """(Re)start the timer that clears abandoned sign-in secrets."""
        self._cancel_secret_timer()

        @callback
        def _expire(_now: datetime) -> None:
            self._secret_timer = None
            for task in (self._begin_task, self._complete_task, self._validation_task):
                if task is not None and not task.done():
                    # Work in flight still needs the secrets: clear them later.
                    self._arm_secret_timer()
                    return
            self._clear_secrets()

        self._secret_timer = async_call_later(self.hass, SIGN_IN_SECRET_TIMEOUT, _expire)

    @callback
    def _drop_cloud(self) -> None:
        """Forget the cloud client and close its private HTTP session."""
        session, self._cloud_session = self._cloud_session, None
        self._cloud = None
        if session is not None and not session.closed:
            self.hass.async_create_task(
                self._async_close_session(session), f"{DOMAIN} close cloud session"
            )

    @staticmethod
    async def _async_close_session(session: aiohttp.ClientSession) -> None:
        await session.close()
        session.detach()

    @callback
    def _clear_secrets(self) -> None:
        """Forget everything that must not outlive the sign-in/flow."""
        self._cancel_secret_timer()
        self._email = None
        self._password = None
        self._country = None
        self._challenge_id = None
        self._token = None
        self._account_id = None
        self._begin_task = None
        self._complete_task = None
        self._drop_cloud()
        self._reset_keys()

    @callback
    @override
    def async_remove(self) -> None:
        """Release the lamp and forget secrets if the dialog is closed."""
        self._removed = True
        task, self._validation_task = self._validation_task, None
        session, self._temp_session = self._temp_session, None
        begin, self._begin_task = self._begin_task, None
        complete, self._complete_task = self._complete_task, None
        if begin is not None and not begin.done():
            begin.cancel()
        if complete is not None and not complete.done():
            complete.cancel()
        self._clear_secrets()
        if task is not None and not task.done():
            task.cancel()
        if session is not None:
            # The validation task stops the session and resumes the entry's own
            # session in its own finally block.
            self.hass.async_create_task(
                self._async_release_temp_session(task, session),
                f"{DOMAIN} release temporary session",
            )
        elif task is None or task.done():
            # No validation is running anymore: put the entry's session back
            # to work (a running one resumes in its own finally block).
            self._resume_paused_session()

    @callback
    def _resume_paused_session(self) -> None:
        """Restart the entry's own session after a paused validation."""
        paused, self._paused = self._paused, None
        if paused is None:
            return
        entry, session = paused
        if entry.state is not ConfigEntryState.LOADED:
            return
        runtime = entry.runtime_data
        if runtime is None or runtime.session is not session:
            return
        runtime.monitor.resume()
        session.start()

    @staticmethod
    async def _async_release_temp_session(
        task: asyncio.Task[dict[str, str]] | None, session: LampSession
    ) -> None:
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
        with contextlib.suppress(Exception):
            await session.stop()

    def _kind(self) -> str:
        if self.source == SOURCE_REAUTH:
            return "reauth"
        if self.source == SOURCE_RECONFIGURE:
            return "reconfigure"
        return "create"

    def _placeholders(self, **extra: str) -> dict[str, str]:
        placeholders = {
            "name": self._name or self._address or "",
            "address": self._address or "",
        }
        placeholders.update(extra)
        return placeholders

    def _default_country(self) -> str:
        return self.hass.config.country or DEFAULT_COUNTRY

    @callback
    def _refresh_name_from_advertisement(self) -> None:
        """Replace an address placeholder with the advertised serial."""
        address = self._address
        if not address:
            return
        if self._name and _serial_key(self._name) != _serial_key(address):
            return
        info = async_last_service_info(self.hass, address, connectable=True)
        if info is None:
            return
        name = _advertised_name(info)
        if name and _serial_key(name) != _serial_key(address):
            self._name = name
            self.context["title_placeholders"] = {"name": name}

    # ------------------------------------------------------------- discovery

    @override
    async def async_step_bluetooth(
        self, discovery_info: BluetoothServiceInfoBleak
    ) -> ConfigFlowResult:
        """Handle a lamp discovered over Bluetooth."""
        if not is_lamp(discovery_info):
            return self.async_abort(reason="not_supported")
        address = discovery_info.address.upper()
        name = _advertised_name(discovery_info) or address
        await self.async_set_unique_id(address)
        self._abort_if_unique_id_configured()
        self._address = address
        self._name = name
        self.context["title_placeholders"] = {"name": name}
        return await self.async_step_menu()

    @override
    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Let the user pick one of the discovered lamps."""
        errors: dict[str, str] = {}
        if user_input is not None:
            address = str(user_input[CONF_ADDRESS]).upper()
            info = self._discovered.get(address)
            if info is None:
                errors["base"] = "cannot_connect"
            else:
                await self.async_set_unique_id(address, raise_on_progress=False)
                self._abort_if_unique_id_configured()
                self._address = address
                self._name = _advertised_name(info) or address
                return await self.async_step_menu()

        if not self._discovered:
            configured = self._async_current_ids(include_ignore=False)
            for info in async_discovered_service_info(self.hass):
                address = info.address.upper()
                if address in configured or not is_lamp(info):
                    continue
                self._discovered.setdefault(address, info)

        if not self._discovered:
            return self.async_abort(reason="no_devices_found")

        return self.async_show_form(
            step_id="user",
            data_schema=probatio.Schema(
                {
                    probatio.Required(CONF_ADDRESS): probatio.In(
                        {
                            address: f"{_advertised_name(info) or address} ({address})"
                            for address, info in sorted(self._discovered.items())
                        }
                    )
                }
            ),
            errors=errors,
        )

    # ------------------------------------------------------------ menu

    @override
    async def async_step_menu(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Choose between Dyson sign-in and entering the lamp key manually."""
        if self._address is None:
            return self.async_abort(reason="unknown")
        self._refresh_name_from_advertisement()
        if peek_cached_key(self.hass, self._name or self._address) is not None:
            return await self.async_step_confirm_cached()
        return self.async_show_menu(
            step_id=STEP_MENU,
            menu_options=MENU_OPTIONS,
            description_placeholders=self._placeholders(),
        )

    async def async_step_key_rejected(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """The lamp rejected a cached or signed-in key; offer the menu again."""
        if self._address is None:
            return self.async_abort(reason="unknown")
        return self.async_show_menu(
            step_id=STEP_KEY_REJECTED,
            menu_options=MENU_OPTIONS,
            description_placeholders=self._placeholders(),
        )

    async def async_step_manual_key(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Dispatch to the manual key form of this flow's kind."""
        kind = self._kind()
        if kind == "reauth":
            return await self.async_step_reauth_confirm(user_input)
        if kind == "reconfigure":
            return await self.async_step_reconfigure_manual(user_input)
        return await self.async_step_confirm(user_input)

    async def async_step_confirm_cached(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Confirm using the key cached from a recent Dyson sign-in."""
        if self._address is None:
            return self.async_abort(reason="unknown")
        serial = self._name or self._address
        cached = peek_cached_key(self.hass, serial)
        if cached is None:
            return await self.async_step_menu()
        if user_input is not None:
            used = take_cached_key(self.hass, serial)
            if used is None:
                return await self.async_step_menu()
            self._key_source = SOURCE_CACHE
            self._pending = {
                "kind": self._kind(),
                CONF_LTK: used.ltk,
                CONF_ACCOUNT_ID: used.account_id,
            }
            self._arm_secret_timer()
            return self._start_validation()
        return self.async_show_form(
            step_id=STEP_CONFIRM_CACHED,
            data_schema=probatio.Schema({}),
            description_placeholders=self._placeholders(),
        )

    async def async_step_retry_connection(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Retry the lamp connection with a kept key."""
        if self._pending is None or self._key_source not in (SOURCE_SIGN_IN, SOURCE_CACHE):
            return await self.async_step_menu()
        if user_input is not None:
            return self._start_validation()
        return self.async_show_form(
            step_id=STEP_RETRY_CONNECTION,
            data_schema=probatio.Schema({}),
            description_placeholders=self._placeholders(),
        )

    # ------------------------------------------------------------ Dyson sign-in

    def _show_sign_in_form(
        self,
        errors: dict[str, str],
        *,
        email: str | None = None,
        country: str | None = None,
        extra_placeholders: Mapping[str, str] | None = None,
    ) -> ConfigFlowResult:
        email = email if email is not None else self._email
        country = country or self._country or self._default_country()
        schema = probatio.Schema(
            {
                probatio.Required(CONF_EMAIL, default=email or ""): TextSelector(
                    TextSelectorConfig(type=TextSelectorType.EMAIL)
                ),
                probatio.Required(CONF_PASSWORD): TextSelector(
                    TextSelectorConfig(type=TextSelectorType.PASSWORD)
                ),
                probatio.Required(CONF_COUNTRY, default=country): CountrySelector(),
            }
        )
        return self.async_show_form(
            step_id=STEP_DYSON_SIGN_IN,
            data_schema=schema,
            errors=errors,
            description_placeholders=self._placeholders(**(extra_placeholders or {})),
        )

    async def async_step_dyson_sign_in(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the Dyson account; submitting emails a one-time code."""
        errors: dict[str, str] = {}
        placeholders: dict[str, str] = {}
        email = self._email
        country = self._country
        if user_input is not None:
            email = str(user_input.get(CONF_EMAIL) or "").strip()
            password = str(user_input.get(CONF_PASSWORD) or "")
            country = str(user_input.get(CONF_COUNTRY) or "") or DEFAULT_COUNTRY

            # A double submit shares the one in-flight begin_login call.
            task = self._begin_task
            if task is not None and task.done():
                task = None
            if task is None:
                if not email or not password:
                    errors["base"] = "invalid_sign_in"
                    email = email or None
                else:
                    self._email = email
                    self._password = password
                    self._country = country
                    self._challenge_id = None
                    self._drop_cloud()
                    session = async_create_clientsession(
                        self.hass,
                        auto_cleanup=False,
                        cookie_jar=aiohttp.DummyCookieJar(),
                    )
                    self._cloud_session = session
                    try:
                        cloud = async_create_cloud(session, country)
                    except Exception:
                        self._drop_cloud()
                        raise
                    self._cloud = cloud
                    self._arm_secret_timer()
                    task = self.hass.async_create_task(
                        cloud.begin_login(email), f"{DOMAIN} begin_login"
                    )
                    self._begin_task = task

            if task is not None:
                try:
                    challenge = await asyncio.shield(task)
                except CloudAuthError as err:
                    _log_cloud_error("starting Dyson sign-in", err)
                    errors["base"] = "invalid_sign_in"
                except CloudRateLimitError as err:
                    _log_cloud_error("starting Dyson sign-in", err)
                    errors["base"] = _rate_limit_error(err)
                    if err.retry_after is not None:
                        placeholders["retry_after"] = str(err.retry_after)
                except CloudError as err:
                    _log_cloud_error("starting Dyson sign-in", err)
                    errors["base"] = "cloud_error"
                except Exception:
                    _LOGGER.exception("Unexpected error while starting Dyson sign-in")
                    errors["base"] = "unknown"
                else:
                    self._begin_task = None
                    if self._removed:
                        self._clear_secrets()
                        return self.async_abort(reason="unknown")
                    self._challenge_id = challenge
                    return await self.async_step_dyson_code()
                # This attempt is over; the user has to submit the form again.
                self._begin_task = None
                self._email = None
                self._password = None
                self._challenge_id = None
                self._cancel_secret_timer()
                self._drop_cloud()

        return self._show_sign_in_form(
            errors,
            email=email,
            country=country,
            extra_placeholders=placeholders,
        )

    def _show_code_form(
        self,
        errors: dict[str, str],
        *,
        extra_placeholders: Mapping[str, str] | None = None,
    ) -> ConfigFlowResult:
        placeholders = self._placeholders(email=self._email or "")
        placeholders.update(extra_placeholders or {})
        return self.async_show_form(
            step_id=STEP_DYSON_CODE,
            data_schema=probatio.Schema(
                {
                    probatio.Optional(CONF_CODE, default=""): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.TEXT, autocomplete="one-time-code")
                    ),
                    probatio.Optional(CONF_GO_BACK, default=False): BooleanSelector(),
                }
            ),
            errors=errors,
            description_placeholders=placeholders,
        )

    async def async_step_dyson_code(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the one-time code emailed by Dyson."""
        cloud = self._cloud
        challenge = self._challenge_id
        email = self._email
        password = self._password
        if cloud is None or challenge is None or email is None or password is None:
            # The sign-in timed out or was never completed: start again.
            return await self.async_step_dyson_sign_in()
        if user_input is None:
            return self._show_code_form({})

        code = str(user_input.get(CONF_CODE) or "").strip()
        if user_input.get(CONF_GO_BACK):
            # Back to the sign-in form: a new code is requested by
            # submitting it again, and the password can be corrected.
            self._challenge_id = None
            self._password = None
            return await self.async_step_dyson_sign_in()
        if not code:
            return self._show_code_form({"base": "invalid_sign_in"})

        # A double submit of the code shares one complete_login + key fetch.
        task = self._complete_task
        if task is not None and task.done():
            task = None
        if task is None:
            task = self.hass.async_create_task(
                self._async_login_and_fetch(email, password, challenge, code),
                f"{DOMAIN} complete_login",
            )
            self._complete_task = task
        try:
            outcome = await asyncio.shield(task)
        except Exception:
            _LOGGER.exception("Unexpected error while completing Dyson sign-in")
            return self._show_code_form({"base": "unknown"})
        if self._complete_task is task:
            self._complete_task = None
        if outcome is not None:
            return outcome
        return self._start_validation()

    async def _async_login_and_fetch(
        self, email: str, password: str, challenge: str, code: str
    ) -> ConfigFlowResult | None:
        """Verify the code and fetch keys; None means validation can start."""
        cloud = self._cloud
        if cloud is None:
            return await self.async_step_dyson_sign_in()
        try:
            login = await cloud.complete_login(email, password, challenge, code)
        except CloudAuthError as err:
            # Dyson does not say whether the password or the code was wrong:
            # stay on the code form, keeping the same challenge.
            _log_cloud_error("completing Dyson sign-in", err)
            return self._show_code_form({"base": "invalid_sign_in"})
        except CloudRateLimitError as err:
            _log_cloud_error("completing Dyson sign-in", err)
            placeholders = {}
            if err.retry_after is not None:
                placeholders["retry_after"] = str(err.retry_after)
            return self._show_code_form(
                {"base": _rate_limit_error(err)}, extra_placeholders=placeholders
            )
        except CloudError as err:
            _log_cloud_error("completing Dyson sign-in", err)
            return self._show_code_form({"base": "cloud_error"})
        except Exception:
            _LOGGER.exception("Unexpected error while completing Dyson sign-in")
            return self._show_code_form({"base": "unknown"})

        # Code accepted: the sign-in credentials are no longer needed.
        self._email = None
        self._password = None
        self._challenge_id = None
        if self._removed:
            self._clear_secrets()
            return self.async_abort(reason="unknown")
        self._token = login.token
        self._account_id = login.account_id
        return await self._async_fetch_keys_after_sign_in()

    def _after_sign_in_error(
        self, error_key: str, retry_after: int | None = None
    ) -> ConfigFlowResult:
        """Show a post-sign-in failure on the sign-in form (start over)."""
        self._account_id = None
        self._cancel_secret_timer()
        placeholders = {}
        if retry_after is not None:
            placeholders["retry_after"] = str(retry_after)
        return self._show_sign_in_form({"base": error_key}, extra_placeholders=placeholders)

    async def _async_fetch_keys_after_sign_in(self) -> ConfigFlowResult | None:
        """Fetch the wanted lamp's key and cache the account's other lamps."""
        cloud, token, account_id = self._cloud, self._token, self._account_id
        if self._removed:
            self._clear_secrets()
            return self.async_abort(reason="unknown")
        if cloud is None or token is None or account_id is None:
            return await self.async_step_dyson_sign_in()

        self._refresh_name_from_advertisement()
        name = (self._name or "").strip()
        devices: list[CloudDevice] | None = None
        try:
            if not name or _serial_key(name) == _serial_key(self._address or ""):
                # Never send the Bluetooth address to Dyson as a serial.
                return self._after_sign_in_error("lamp_not_identified")
            try:
                devices = await cloud.get_devices(token)
                if self._removed:
                    return self.async_abort(reason="unknown")
            except CloudRateLimitError as err:
                _log_cloud_error("listing Dyson devices", err)
                return self._after_sign_in_error(_rate_limit_error(err), err.retry_after)
            except CloudAuthError as err:
                _log_cloud_error("listing Dyson devices", err)
                return self._after_sign_in_error("invalid_sign_in")
            except CloudError as err:
                # Listing failed: still fetch the wanted lamp's key below.
                _log_cloud_error("listing Dyson devices", err)
                devices = None
            except Exception:
                _LOGGER.exception("Unexpected error while listing Dyson devices")
                return self._after_sign_in_error("unknown")

            # Match the wanted lamp by serial only; a lamp that is not listed
            # is still requested with its advertised serial below.
            wanted: CloudDevice | None = None
            if devices is not None:
                serial_key = _serial_key(name)
                wanted = next(
                    (device for device in devices if _serial_key(device.serial) == serial_key),
                    None,
                )
            wanted_serial = wanted.serial if wanted is not None else name

            try:
                ltk = await cloud.fetch_ltk(normalize_serial(wanted_serial), token)
                if self._removed:
                    return self.async_abort(reason="unknown")
            except CloudDeviceNotFoundError as err:
                _log_cloud_error("fetching the lamp key", err)
                return self._after_sign_in_error("lamp_not_on_account")
            except CloudAuthError as err:
                _log_cloud_error("fetching the lamp key", err)
                return self._after_sign_in_error("invalid_sign_in")
            except CloudRateLimitError as err:
                _log_cloud_error("fetching the lamp key", err)
                return self._after_sign_in_error(_rate_limit_error(err), err.retry_after)
            except CloudError as err:
                _log_cloud_error("fetching the lamp key", err)
                return self._after_sign_in_error("cloud_error")
            except Exception:
                _LOGGER.exception("Unexpected error while fetching the lamp key")
                return self._after_sign_in_error("unknown")

            # Cache the keys of the account's other Bluetooth lamps. A failure
            # for one of them must not fail this lamp; a rate limit stops the
            # remaining requests.
            if devices is not None:
                for device in devices:
                    if self._removed:
                        return self.async_abort(reason="unknown")
                    if (
                        not device.is_bluetooth_light
                        or not _serial_key(device.serial)
                        or (wanted is not None and device is wanted)
                        or _serial_key(device.serial) == _serial_key(wanted_serial)
                    ):
                        continue
                    try:
                        other_ltk = await cloud.fetch_ltk(normalize_serial(device.serial), token)
                    except CloudRateLimitError as err:
                        _log_cloud_error("fetching another lamp's key", err)
                        break
                    except CloudError as err:
                        _log_cloud_error("fetching another lamp's key", err)
                        continue
                    except Exception as err:
                        _LOGGER.debug(
                            "Could not fetch the key for another lamp on the account: %s",
                            type(err).__name__,
                        )
                        continue
                    if other_ltk:
                        store_cached_key(self.hass, device.serial, other_ltk, account_id)
        finally:
            # The token and the cloud client are not needed anymore.
            self._token = None
            self._drop_cloud()

        if self._removed:
            return self.async_abort(reason="unknown")
        self._key_source = SOURCE_SIGN_IN
        self._pending = {
            "kind": self._kind(),
            CONF_LTK: ltk,
            CONF_ACCOUNT_ID: account_id,
        }
        return None

    # ------------------------------------------------------------ manual key

    @override
    async def async_step_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the lamp key and account ID of a newly discovered lamp."""
        if user_input is None:
            return self._show_confirm_form({})
        errors, keys = self._parse_keys(user_input)
        if errors:
            return self._show_confirm_form(errors)
        self._key_source = SOURCE_MANUAL
        self._pending = {"kind": "create", **keys}
        return self._start_validation()

    def _show_confirm_form(self, errors: dict[str, str]) -> ConfigFlowResult:
        address = self._address or ""
        return self.async_show_form(
            step_id=STEP_CONFIRM,
            data_schema=_keys_schema(optional=False),
            errors=errors,
            description_placeholders=self._placeholders(
                name=self._name or address, address=address
            ),
        )

    @override
    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        """Start reauthentication after the lamp rejected the stored key."""
        entry = self._get_reauth_entry()
        self._address = entry.data[CONF_ADDRESS]
        self._name = entry.data.get(CONF_NAME) or self._address
        return await self.async_step_menu()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for a working lamp key and account ID."""
        if user_input is None:
            return self._show_reauth_form({})
        errors, keys = self._parse_keys(user_input)
        if errors:
            return self._show_reauth_form(errors)
        self._key_source = SOURCE_MANUAL
        self._pending = {"kind": "reauth", **keys}
        return self._start_validation()

    def _show_reauth_form(self, errors: dict[str, str]) -> ConfigFlowResult:
        address = self._address or ""
        return self.async_show_form(
            step_id=STEP_REAUTH_CONFIRM,
            data_schema=_keys_schema(optional=False),
            errors=errors,
            description_placeholders=self._placeholders(
                name=self._name or address, address=address
            ),
        )

    @override
    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change the lamp key or account ID of an existing entry."""
        entry = self._get_reconfigure_entry()
        self._address = entry.data[CONF_ADDRESS]
        self._name = entry.data.get(CONF_NAME) or self._address
        return await self.async_step_menu()

    async def async_step_reconfigure_manual(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Enter a new lamp key or account ID by hand."""
        entry = self._get_reconfigure_entry()
        if user_input is None:
            return self._show_reconfigure_form({})

        errors: dict[str, str] = {}
        raw_ltk = str(user_input.get(CONF_LTK) or "").strip()
        raw_account = str(user_input.get(CONF_ACCOUNT_ID) or "").strip()
        if raw_ltk:
            ltk = _normalize_ltk(raw_ltk)
            if ltk is None:
                errors[CONF_LTK] = "invalid_ltk"
        else:
            ltk = entry.data[CONF_LTK]
        if raw_account:
            account_id = _normalize_account_id(raw_account)
            if account_id is None:
                errors[CONF_ACCOUNT_ID] = "invalid_account"
        else:
            account_id = entry.data[CONF_ACCOUNT_ID]
        if errors:
            return self._show_reconfigure_form(errors)
        self._key_source = SOURCE_MANUAL
        self._pending = {
            "kind": "reconfigure",
            CONF_LTK: ltk,
            CONF_ACCOUNT_ID: account_id,
        }
        return self._start_validation()

    def _show_reconfigure_form(self, errors: dict[str, str]) -> ConfigFlowResult:
        address = self._address or ""
        return self.async_show_form(
            step_id=STEP_RECONFIGURE_MANUAL,
            data_schema=_keys_schema(optional=True),
            errors=errors,
            description_placeholders=self._placeholders(
                name=self._name or address, address=address
            ),
        )

    # ------------------------------------------------------------ validation

    @staticmethod
    def _parse_keys(
        user_input: Mapping[str, Any],
    ) -> tuple[dict[str, str], dict[str, str]]:
        errors: dict[str, str] = {}
        ltk = _normalize_ltk(str(user_input.get(CONF_LTK) or ""))
        if ltk is None:
            errors[CONF_LTK] = "invalid_ltk"
        account_id = _normalize_account_id(str(user_input.get(CONF_ACCOUNT_ID) or ""))
        if account_id is None:
            errors[CONF_ACCOUNT_ID] = "invalid_account"
        keys = {CONF_LTK: ltk or "", CONF_ACCOUNT_ID: account_id or ""}
        return errors, keys

    def _start_validation(self) -> ConfigFlowResult:
        """Validate the keys in the background, showing a progress step."""
        pending = self._pending
        if pending is None or self._address is None:
            return self.async_abort(reason="unknown")
        if self._validation_task is not None:
            # A duplicate submit (for example a double-clicked code) shares the
            # validation that is already under way.
            return self.async_show_progress(
                step_id=STEP_CONNECTING,
                progress_action="connecting",
                progress_task=self._validation_task,
            )
        name = self._name or self._address
        entry: DysonLightcycleConfigEntry | None = None
        if pending["kind"] == "reauth":
            entry = self._get_reauth_entry()
        elif pending["kind"] == "reconfigure":
            entry = self._get_reconfigure_entry()
        self._validation_task = self.hass.async_create_task(
            self._async_validate(
                self._address, name, pending[CONF_LTK], pending[CONF_ACCOUNT_ID], entry
            ),
            f"{DOMAIN} validate {self._address}",
        )
        return self.async_show_progress(
            step_id=STEP_CONNECTING,
            progress_action="connecting",
            progress_task=self._validation_task,
        )

    async def async_step_connecting(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Wait for the temporary connection attempt to finish."""
        task = self._validation_task
        if task is None:
            return self.async_abort(reason="unknown")
        if not task.done():
            return self.async_show_progress(
                step_id=STEP_CONNECTING,
                progress_action="connecting",
                progress_task=task,
            )
        return self.async_show_progress_done(next_step_id="validation_result")

    async def async_step_validation_result(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle the outcome of the temporary connection attempt."""
        task, self._validation_task = self._validation_task, None
        pending = self._pending
        if task is None or pending is None:
            self._reset_keys()
            return self.async_abort(reason="unknown")
        if task.cancelled():
            self._reset_keys()
            return self.async_abort(reason="unknown")
        error = task.exception()
        if error is not None:
            _LOGGER.error("Validating the lamp keys failed", exc_info=error)
            errors = {"base": "unknown"}
        else:
            errors = task.result() or {}
        if errors:
            return await self._show_pending_form(pending, errors)
        return await self._async_finish(pending)

    async def _show_pending_form(
        self, pending: dict[str, Any], errors: dict[str, str]
    ) -> ConfigFlowResult:
        source = self._key_source
        if source in (SOURCE_SIGN_IN, SOURCE_CACHE) and errors.get("base") == "cannot_connect":
            # Keep the key (and self._pending) so the lamp can be retried
            # without a new sign-in; restart its expiry timer.
            self._arm_secret_timer()
            return self.async_show_form(
                step_id=STEP_RETRY_CONNECTION,
                data_schema=probatio.Schema({}),
                errors=errors,
                description_placeholders=self._placeholders(),
            )
        kind = pending["kind"]
        self._reset_keys()
        self._cancel_secret_timer()
        if source != SOURCE_MANUAL:
            if errors.get("base") == "invalid_auth":
                return await self.async_step_key_rejected()
            return await self.async_step_menu()
        if kind == "reauth":
            return self._show_reauth_form(errors)
        if kind == "reconfigure":
            return self._show_reconfigure_form(errors)
        return self._show_confirm_form(errors)

    async def _async_finish(self, pending: dict[str, Any]) -> ConfigFlowResult:
        kind = pending["kind"]
        if kind == "create":
            address = self._address
            if address is None:
                return self.async_abort(reason="unknown")
            # Another flow may have created the entry while we were connecting.
            await self.async_set_unique_id(address, raise_on_progress=False)
            self._abort_if_unique_id_configured()
            name = self._name or address
            result = self.async_create_entry(
                title=name,
                data={
                    CONF_ADDRESS: address,
                    CONF_NAME: name,
                    CONF_LTK: pending[CONF_LTK],
                    CONF_ACCOUNT_ID: pending[CONF_ACCOUNT_ID],
                },
            )
        else:
            entry = (
                self._get_reconfigure_entry() if kind == "reconfigure" else self._get_reauth_entry()
            )
            result = self.async_update_reload_and_abort(
                entry,
                data_updates={
                    CONF_LTK: pending[CONF_LTK],
                    CONF_ACCOUNT_ID: pending[CONF_ACCOUNT_ID],
                },
            )
        self._clear_secrets()
        return result

    async def _async_validate(
        self,
        address: str,
        name: str,
        ltk: str,
        account_id: str,
        entry: DysonLightcycleConfigEntry | None = None,
    ) -> dict[str, str]:
        """Connect with a temporary session and report form errors (or none).

        For reauth and reconfigure the entry's running session is stopped
        first, because only one link to the lamp is possible. It is started
        again once the temporary session has stopped, also on success: if
        nobody collects the result the lamp stays online, and the reload that
        follows a collected result stops the resumed session again.
        """
        try:
            if entry is not None and entry.state is ConfigEntryState.LOADED:
                old_session = entry.runtime_data.session
                entry.runtime_data.monitor.pause()
                self._paused = (entry, old_session)
                await old_session.stop()

            try:
                transport = bleak_transport.async_create_transport(self.hass, address, name)
            except Exception:
                _LOGGER.exception("Could not create the lamp transport")
                return {"base": "unknown"}

            try:
                session = LampSession(
                    name=name,
                    transport=transport,
                    ltk=ltk,
                    account_id=account_id,
                    timing=const.SESSION_TIMING,
                )
            except ValueError:
                await self._release_transport(transport)
                return {CONF_LTK: "invalid_ltk"}

            self._temp_session = session
            try:
                session.start()
                try:
                    await session.wait_connected(const.CONNECT_TIMEOUT)
                except LampAuthError:
                    return {"base": "invalid_auth"}
                except LampConnectionError:
                    return {"base": "cannot_connect"}
                except Exception:
                    _LOGGER.exception("Unexpected error while validating the lamp keys")
                    return {"base": "unknown"}
                return {}
            finally:
                # Always stop the temporary session, on every path: only one
                # app or bridge can be connected to the lamp at a time.
                try:
                    await session.stop()
                except Exception:
                    _LOGGER.exception("Stopping the temporary lamp session failed")
                finally:
                    if self._temp_session is session:
                        self._temp_session = None
        finally:
            self._resume_paused_session()

    @staticmethod
    async def _release_transport(transport: LampTransport) -> None:
        """Disconnect a transport that never got a session."""
        with contextlib.suppress(Exception):
            await transport.disconnect()
