"""Config flow for the Dyson Lightcycle integration."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import uuid
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, override

import probatio
from homeassistant.components.bluetooth import (
    BluetoothServiceInfoBleak,
    async_discovered_service_info,
)
from homeassistant.config_entries import ConfigEntryState, ConfigFlow, ConfigFlowResult
from homeassistant.const import CONF_ADDRESS
from homeassistant.core import callback
from homeassistant.helpers.selector import (
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from . import bleak_transport, const
from .const import (
    CONF_ACCOUNT_ID,
    CONF_LTK,
    CONF_NAME,
    DEFAULT_NAME,
    DOMAIN,
    SERVICE_UUID,
)
from .lib import (
    LampAuthError,
    LampConnectionError,
    LampSession,
    LampTransport,
)

if TYPE_CHECKING:
    from . import DysonLightcycleConfigEntry

_LOGGER = logging.getLogger(__name__)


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
    name = (info.name or "").strip()
    if not name and info.device is not None:
        name = (info.device.name or "").strip()
    return name or DEFAULT_NAME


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

    @callback
    @override
    def async_remove(self) -> None:
        """Release the lamp if the user closes the dialog mid-validation."""
        task, self._validation_task = self._validation_task, None
        session, self._temp_session = self._temp_session, None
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
            # The dialog can also close after validation succeeded but before
            # the entry was updated: put the entry's session back to work.
            self._resume_paused_session()

    @callback
    def _resume_paused_session(self) -> None:
        """Restart the entry's own session after a validation that did not win."""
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

    # ------------------------------------------------------------- discovery

    @override
    async def async_step_bluetooth(
        self, discovery_info: BluetoothServiceInfoBleak
    ) -> ConfigFlowResult:
        """Handle a lamp discovered over Bluetooth."""
        if not is_lamp(discovery_info):
            return self.async_abort(reason="not_supported")
        address = discovery_info.address.upper()
        name = _advertised_name(discovery_info)
        await self.async_set_unique_id(address)
        self._abort_if_unique_id_configured()
        self._address = address
        self._name = name
        self.context["title_placeholders"] = {"name": name}
        return await self.async_step_confirm()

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
                self._name = _advertised_name(info)
                return await self.async_step_confirm()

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
                            address: f"{_advertised_name(info)} ({address})"
                            for address, info in sorted(self._discovered.items())
                        }
                    )
                }
            ),
            errors=errors,
        )

    # ------------------------------------------------------------ key entry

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
        self._pending = {"kind": "create", **keys}
        return self._start_validation()

    def _show_confirm_form(self, errors: dict[str, str]) -> ConfigFlowResult:
        address = self._address or ""
        return self.async_show_form(
            step_id="confirm",
            data_schema=_keys_schema(optional=False),
            errors=errors,
            description_placeholders={
                "name": self._name or address,
                "address": address,
            },
        )

    # ---------------------------------------------------------------- reauth

    @override
    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        """Start reauthentication after the lamp rejected the stored key."""
        entry = self._get_reauth_entry()
        self._address = entry.data[CONF_ADDRESS]
        self._name = entry.data.get(CONF_NAME) or self._address
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for a working lamp key and account ID."""
        if user_input is None:
            return self._show_reauth_form({})
        errors, keys = self._parse_keys(user_input)
        if errors:
            return self._show_reauth_form(errors)
        self._pending = {"kind": "reauth", **keys}
        return self._start_validation()

    def _show_reauth_form(self, errors: dict[str, str]) -> ConfigFlowResult:
        address = self._address or ""
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=_keys_schema(optional=False),
            errors=errors,
            description_placeholders={
                "name": self._name or address,
                "address": address,
            },
        )

    # ----------------------------------------------------------- reconfigure

    @override
    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change the lamp key or account ID of an existing entry."""
        entry = self._get_reconfigure_entry()
        self._address = entry.data[CONF_ADDRESS]
        self._name = entry.data.get(CONF_NAME) or self._address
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
        self._pending = {"kind": "reconfigure", CONF_LTK: ltk, CONF_ACCOUNT_ID: account_id}
        return self._start_validation()

    def _show_reconfigure_form(self, errors: dict[str, str]) -> ConfigFlowResult:
        address = self._address or ""
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=_keys_schema(optional=True),
            errors=errors,
            description_placeholders={
                "name": self._name or address,
                "address": address,
            },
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
            step_id="connecting",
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
                step_id="connecting",
                progress_action="connecting",
                progress_task=task,
            )
        return self.async_show_progress_done(next_step_id="validation_result")

    async def async_step_validation_result(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle the outcome of the temporary connection attempt."""
        task, self._validation_task = self._validation_task, None
        pending, self._pending = self._pending, None
        if task is None or pending is None:
            return self.async_abort(reason="unknown")
        if task.cancelled():
            return self.async_abort(reason="unknown")
        error = task.exception()
        if error is not None:
            _LOGGER.error("Validating the lamp keys failed", exc_info=error)
            errors = {"base": "unknown"}
        else:
            errors = task.result() or {}
        if errors:
            return self._show_pending_form(pending, errors)
        return await self._async_finish(pending)

    def _show_pending_form(
        self, pending: dict[str, Any], errors: dict[str, str]
    ) -> ConfigFlowResult:
        kind = pending["kind"]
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
            return self.async_create_entry(
                title=name,
                data={
                    CONF_ADDRESS: address,
                    CONF_NAME: name,
                    CONF_LTK: pending[CONF_LTK],
                    CONF_ACCOUNT_ID: pending[CONF_ACCOUNT_ID],
                },
            )
        # Validation succeeded: the old session stays stopped for the reload.
        self._paused = None
        entry = self._get_reconfigure_entry() if kind == "reconfigure" else self._get_reauth_entry()
        return self.async_update_reload_and_abort(
            entry,
            data_updates={
                CONF_LTK: pending[CONF_LTK],
                CONF_ACCOUNT_ID: pending[CONF_ACCOUNT_ID],
            },
        )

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
        again after the temporary session has stopped unless validation
        succeeded; then the reload takes over.
        """
        succeeded = False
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
                except asyncio.CancelledError:
                    raise
                except Exception:
                    _LOGGER.exception("Unexpected error while validating the lamp keys")
                    return {"base": "unknown"}
                succeeded = True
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
            if not succeeded:
                self._resume_paused_session()

    @staticmethod
    async def _release_transport(transport: LampTransport) -> None:
        """Disconnect a transport that never got a session."""
        with contextlib.suppress(Exception):
            await transport.disconnect()
