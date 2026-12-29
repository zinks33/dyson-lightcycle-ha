"""A single lamp connection: BLE link management, LTK handshake, state mirror
and paced control writes.
"""

import asyncio
import contextlib
import functools
import logging
import os
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any, NoReturn

from .crypto import (
    ReauthHmacError,
    build_reauth_payload_a,
    build_reauth_payload_c,
    derive_aes_key,
    parse_ltk,
    parse_reauth_payload_b,
    uuid_to_bytes,
)
from .errors import LampAuthError, LampConnectionError, LampError
from .protocol import (
    ATTR_DAYLIGHT,
    CHAR_AUTH,
    CHAR_AUTO_BRIGHTNESS,
    CHAR_BRIGHTNESS_LM,
    CHAR_COLOR_TEMP,
    CHAR_MOVEMENT,
    CHAR_POWER,
    CHAR_WRITE_ATTR,
    PRESETS,
    MessageAssembler,
    MsgType,
    ProductInfo,
    build_attribute_read,
    build_attribute_subscribe,
    build_clock_write,
    clamp_kelvin,
    encode_kelvin,
    encode_lumens,
    fragment_message,
    lumens_to_percent,
    parse_attribute_message,
    parse_product_info,
    percent_to_lumens,
    preset_for_attribute,
    read_kelvin,
)
from .state import DEFAULT_LAMP_STATE, LampState, describe_lamp_state, with_patch
from .transport import LampTransport

_LOGGER = logging.getLogger(__name__)

# How long a reported brightness is held before it counts. When the lamp's own
# button switches it off, a mid-fade value arrives just before the off report.
_BRIGHTNESS_SETTLE = 0.4

# Characteristics without which the session cannot work.
_REQUIRED_CHARACTERISTICS = (CHAR_AUTH, CHAR_POWER, CHAR_BRIGHTNESS_LM, CHAR_COLOR_TEMP)

# Attributes the lamp should push reports for.
_SUBSCRIBED_ATTRIBUTES = (
    ATTR_DAYLIGHT,
    PRESETS["study"],
    PRESETS["relax"],
    PRESETS["precision"],
)

# State characteristics subscribed after authentication, in this order.
_STATE_CHARACTERISTICS = (
    CHAR_POWER,
    CHAR_BRIGHTNESS_LM,
    CHAR_COLOR_TEMP,
    CHAR_AUTO_BRIGHTNESS,
    CHAR_MOVEMENT,
)

# Consecutive polls with every read failing before the link is declared dead.
_POLL_FAILURE_LIMIT = 2


@dataclass(frozen=True)
class SessionTiming:
    """Timings in seconds (write gap etc.) used by :class:`LampSession`."""

    # Minimum spacing between control writes on the state characteristics.
    min_write_gap: float = 0.150
    # How long to wait for each handshake reply.
    handshake_timeout: float = 15.0
    # How long to wait for an attribute-channel reply.
    attribute_timeout: float = 2.0
    # How long to wait for product info before attempting the handshake anyway.
    product_info_timeout: float = 5.0
    # After a brightness or power-on command, how long to distrust reported
    # brightness: the lamp sends stray levels while it ramps.
    ramp_settle: float = 3.0
    # Delay after the last command before one verification state poll;
    # 0 disables it.
    verify_delay: float = 3.5
    # Consecutive auth-confirming failures before they count as bad key.
    auth_failure_limit: int = 3
    # Gap between fragments of an auth-channel message.
    auth_fragment_gap: float = 0.025
    # Connect attempts per reconnect cycle.
    connect_attempts: int = 4
    # Gap between connect attempts inside one cycle.
    connect_retry_delay: float = 1.5
    # Delays between failed cycles; the last value repeats.
    reconnect_backoff: tuple[float, ...] = (2.0, 5.0, 15.0, 30.0, 60.0)
    # Interval for the slow state poll backstop; 0 disables polling.
    poll_interval: float = 60.0
    # Upper bound for connecting, and for discovery. Connecting through a
    # Bluetooth proxy retries internally and can take most of a minute.
    connect_timeout: float = 60.0
    # Upper bound for any other single transport operation.
    operation_timeout: float = 10.0


@dataclass(frozen=True)
class AttributeReply:
    """Status and value from an attribute read reply (``0x91``)."""

    status: int
    value: bytes


@dataclass(frozen=True)
class _StateReadResult:
    patch: dict[str, Any]
    attempted: int
    succeeded: int
    revisions: dict[str, int]


@dataclass
class _PendingWrite:
    key: str
    run: Callable[[], Awaitable[None]]
    future: asyncio.Future[None]


@dataclass
class _AttributeWaiter:
    future: asyncio.Future[AttributeReply | None]
    handle: asyncio.TimerHandle | None = None


@dataclass
class _HeldBrightness:
    value: int
    handle: asyncio.TimerHandle | None = None


def _short_uuid(uuid: str) -> str:
    return uuid[4:8]


def _describe_error(error: BaseException) -> str:
    return str(error) or type(error).__name__


def _format_duration(seconds: float) -> str:
    milliseconds = round(seconds * 1000)
    if milliseconds >= 1000:
        if milliseconds % 1000 == 0:
            return f"{milliseconds // 1000}s"
        return f"{milliseconds / 1000:.1f}s"
    return f"{milliseconds}ms"


def _as_lamp_error(error: BaseException) -> LampError:
    if isinstance(error, LampError):
        return error
    return LampConnectionError(_describe_error(error))


class LampSession:
    """One persistent BLE session with a Dyson Lightcycle lamp."""

    def __init__(
        self,
        *,
        name: str,
        transport: LampTransport,
        ltk: str,
        account_id: str,
        timing: SessionTiming | None = None,
    ) -> None:
        try:
            self._key = derive_aes_key(parse_ltk(ltk))
            uuid_to_bytes(account_id)
        except ValueError as err:
            raise ValueError(str(err)) from err
        self._name = name
        self._transport = transport
        self._account_id = account_id
        self._timing = timing if timing is not None else SessionTiming()
        self._label = f"{name} ({transport.address})"

        self._state = DEFAULT_LAMP_STATE
        # Last state the lamp itself reported or acknowledged; never optimistic.
        self._confirmed = DEFAULT_LAMP_STATE
        self._connected = False
        self._product_info: ProductInfo | None = None
        self._last_error: LampError | None = None
        self._running = False
        self._task: asyncio.Task[None] | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

        self._listeners: list[Callable[[], None]] = []
        self._auth_error_event = asyncio.Event()
        self._auth_error: LampAuthError | None = None
        self._status_waiters: set[asyncio.Future[None]] = set()
        self._auth_strikes = 0
        self._product_info_answered = False
        self._notification_revisions: dict[str, int] = {
            "on": 0,
            "brightness": 0,
            "kelvin": 0,
            "auto_brightness": 0,
            "movement": 0,
            "daylight": 0,
            "preset": 0,
        }

        self._chars: dict[str, frozenset[str]] = {}
        self._auth_assembler = MessageAssembler()
        self._attr_assembler = MessageAssembler()
        self._reply_waiters: dict[int, tuple[asyncio.Future[Any], asyncio.TimerHandle]] = {}
        self._attribute_waiters: dict[int, _AttributeWaiter] = {}

        self._pending_writes: list[_PendingWrite] = []
        self._drain_task: asyncio.Task[None] | None = None
        self._last_write_at = float("-inf")
        self._ramping_until = 0.0
        # Bumped by every optimistic command so a stale poll cannot overwrite it.
        self._control_revision = 0
        # Per-setting generations so an older failure cannot undo a newer command.
        self._setting_revisions: dict[str, int] = {
            "on": 0,
            "brightness": 0,
            "kelvin": 0,
            "auto_brightness": 0,
            "movement": 0,
        }
        self._ramp_revision = 0
        self._enqueue_sequence = 0

        self._poll_task: asyncio.Task[None] | None = None
        self._poll_handle: asyncio.TimerHandle | None = None
        self._verify_handle: asyncio.TimerHandle | None = None
        self._after_connect_task: asyncio.Task[None] | None = None
        self._consecutive_poll_failures = 0
        self._held_brightness: _HeldBrightness | None = None
        self._disconnect_event: asyncio.Event | None = None
        # Set when the link drops before the session is marked connected.
        self._link_lost_during_setup = False

        self._transport.on_disconnected(self._on_transport_disconnected)

    # ------------------------------------------------------------------ public API

    @property
    def state(self) -> LampState:
        """Current mirrored/optimistic lamp state."""
        return self._state

    @property
    def connected(self) -> bool:
        """Whether the link is up and authenticated."""
        return self._connected

    @property
    def product_info(self) -> ProductInfo | None:
        """Product and firmware info reported by the lamp, if known."""
        return self._product_info

    @property
    def last_error(self) -> LampError | None:
        """The most recent connection/auth error, cleared on success."""
        return self._last_error

    def start(self) -> asyncio.Task[None]:
        """Start connecting and keep reconnecting until :meth:`stop`."""
        if self._task is not None and not self._task.done():
            return self._task
        loop = asyncio.get_running_loop()
        self._loop = loop
        self._running = True
        self._auth_error = None
        self._auth_error_event.clear()
        self._auth_strikes = 0
        self._product_info_answered = False
        self._task = loop.create_task(
            self._supervisor(),
            name=f"dyson-lightcycle:{self._name}:supervisor",
        )
        return self._task

    async def stop(self) -> None:
        """Disconnect and stop all background work promptly."""
        self._running = False
        self._stop_polling()
        self._stop_verification()
        self._set_connected(False)
        self._drop_reported_brightness()
        self._fail_session_waiters(LampConnectionError("session stopped"))
        self._reject_pending_writes(LampConnectionError("session stopped"))
        event = self._disconnect_event
        if event is not None:
            event.set()
        tasks = self._cancel_for_stop()
        cancelled: asyncio.CancelledError | None = None
        try:
            for task, what in tasks:
                await self._wait_cancelled_task(task, what)
        except asyncio.CancelledError as err:
            cancelled = err
        finally:
            try:
                await self._bounded(
                    self._transport.disconnect(),
                    self._timing.operation_timeout,
                    "disconnect",
                )
            except asyncio.CancelledError as err:
                if cancelled is None:
                    cancelled = err
            except Exception as err:
                _LOGGER.debug(
                    "Disconnect from %s failed: %s",
                    self._label,
                    _describe_error(err),
                )
            finally:
                self._cleanup_local()
        if cancelled is not None:
            raise cancelled

    async def wait_connected(self, timeout: float) -> None:  # noqa: ASYNC109
        """Wait for the lamp to be connected and authenticated.

        Raises LampAuthError as soon as the key is rejected, otherwise
        LampConnectionError on timeout.
        """
        if self._connected:
            return
        if self._auth_error_event.is_set():
            raise self._auth_error or LampAuthError(f"{self._label} rejected the lamp key")
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            if self._connected:
                return
            if self._auth_error_event.is_set():
                raise self._auth_error or LampAuthError(f"{self._label} rejected the lamp key")
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise LampConnectionError(f"timed out waiting for {self._label} to connect")
            waiter: asyncio.Future[None] = loop.create_future()
            self._status_waiters.add(waiter)
            try:
                async with asyncio.timeout(remaining):
                    await waiter
            except TimeoutError as err:
                raise LampConnectionError(
                    f"timed out waiting for {self._label} to connect"
                ) from err
            finally:
                self._status_waiters.discard(waiter)
                if waiter.done() and not waiter.cancelled():
                    waiter.exception()

    def add_listener(self, callback: Callable[[], None]) -> Callable[[], None]:
        """Register a listener for state/connection/product info changes."""
        self._listeners.append(callback)

        def remove() -> None:
            with contextlib.suppress(ValueError):
                self._listeners.remove(callback)

        return remove

    async def set_power(self, on: bool) -> None:
        """Turn the lamp on or off; applied optimistically before the write lands."""
        if not self._connected:
            raise LampConnectionError(f"not connected to {self._label}")
        revision = self._bump_setting("on")
        ramp_revision = self._bump_ramp() if on else self._ramp_revision
        previous_ramp = self._ramping_until
        self._control_revision += 1
        self._patch_state({"on": on}, confirmed=False)
        if on:
            self._expect_ramp()
        self._schedule_verification()

        async def run() -> None:
            if on:
                self._expect_ramp()  # from when the write actually goes out
            await self._write_char(CHAR_POWER, bytes([1 if on else 0]))
            self._confirmed = with_patch(self._confirmed, {"on": on})
            self._schedule_verification()

        try:
            await self._enqueue_write(CHAR_POWER, run)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # The lamp never accepted the value: put the confirmed one back,
            # unless a newer command for this setting has superseded it.
            if self._setting_revisions["on"] == revision:
                if self._ramp_revision == ramp_revision:
                    self._ramping_until = previous_ramp
                self._patch_state({"on": self._confirmed.on}, confirmed=False)
            if isinstance(exc, LampError):
                raise
            raise LampConnectionError(_describe_error(exc)) from exc

    async def set_brightness(self, percent: float) -> None:
        """Set brightness as a 0-100 % level (mapped to 100-1000 lm)."""
        if not self._connected:
            raise LampConnectionError(f"not connected to {self._label}")
        lumens = percent_to_lumens(percent)
        value = lumens_to_percent(lumens)
        revision = self._bump_setting("brightness")
        ramp_revision = self._bump_ramp()
        previous_ramp = self._ramping_until
        self._control_revision += 1
        self._patch_state({"brightness": value}, confirmed=False)
        self._expect_ramp()
        self._schedule_verification()

        async def run() -> None:
            self._expect_ramp()
            await self._write_char(CHAR_BRIGHTNESS_LM, encode_lumens(lumens))
            self._confirmed = with_patch(self._confirmed, {"brightness": value})
            self._schedule_verification()

        try:
            await self._enqueue_write(CHAR_BRIGHTNESS_LM, run)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if self._setting_revisions["brightness"] == revision:
                if self._ramp_revision == ramp_revision:
                    self._ramping_until = previous_ramp
                self._patch_state({"brightness": self._confirmed.brightness}, confirmed=False)
            if isinstance(exc, LampError):
                raise
            raise LampConnectionError(_describe_error(exc)) from exc

    async def set_kelvin(self, kelvin: int) -> None:
        """Set colour temperature in Kelvin (clamped to 2700-6500 K)."""
        if not self._connected:
            raise LampConnectionError(f"not connected to {self._label}")
        target = clamp_kelvin(kelvin)
        revision = self._bump_setting("kelvin")
        self._control_revision += 1
        self._patch_state({"kelvin": target}, confirmed=False)
        self._schedule_verification()

        async def run() -> None:
            await self._write_char(CHAR_COLOR_TEMP, encode_kelvin(target))
            self._confirmed = with_patch(self._confirmed, {"kelvin": target})
            self._schedule_verification()

        try:
            await self._enqueue_write(CHAR_COLOR_TEMP, run)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if self._setting_revisions["kelvin"] == revision:
                self._patch_state({"kelvin": self._confirmed.kelvin}, confirmed=False)
            if isinstance(exc, LampError):
                raise
            raise LampConnectionError(_describe_error(exc)) from exc

    async def set_auto_brightness(self, on: bool) -> None:
        """Switch the lamp's Auto brightness mode on or off."""
        await self._set_bool_characteristic(
            setting="auto_brightness",
            uuid=CHAR_AUTO_BRIGHTNESS,
            on=on,
        )

    async def set_movement(self, on: bool) -> None:
        """Switch the lamp's movement mode on or off."""
        await self._set_bool_characteristic(
            setting="movement",
            uuid=CHAR_MOVEMENT,
            on=on,
        )

    # ------------------------------------------------------------------- internals

    async def _set_bool_characteristic(self, *, setting: str, uuid: str, on: bool) -> None:
        if not self._connected:
            raise LampConnectionError(f"not connected to {self._label}")
        revision = self._bump_setting(setting)
        self._control_revision += 1
        self._patch_state({setting: on}, confirmed=False)
        self._schedule_verification()

        async def run() -> None:
            await self._write_char(uuid, bytes([1 if on else 0]))
            self._confirmed = with_patch(self._confirmed, {setting: on})
            self._schedule_verification()

        try:
            await self._enqueue_write(uuid, run)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if self._setting_revisions[setting] == revision:
                current = getattr(self._confirmed, setting)
                self._patch_state({setting: current}, confirmed=False)
            if isinstance(exc, LampError):
                raise
            raise LampConnectionError(_describe_error(exc)) from exc

    # -------------------------------------------------------------- connection loop

    async def _supervisor(self) -> None:
        failures = 0
        try:
            while self._running:
                try:
                    await self._connect_cycle()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    if not self._running:
                        break
                    err = _as_lamp_error(exc)
                    self._record_attempt_error(err)
                    await self._teardown_transport()
                    if not self._running:
                        break
                    backoff = self._timing.reconnect_backoff
                    delay = backoff[min(failures, len(backoff) - 1)] if backoff else 1.0
                    failures += 1
                    _LOGGER.debug(
                        "Could not connect to %s: %s - retrying in %s",
                        self._label,
                        _describe_error(err),
                        _format_duration(delay),
                    )
                    await asyncio.sleep(delay)
                    continue
                failures = 0
                self._set_connected(False)
                self._fail_session_waiters(LampConnectionError(f"connection to {self._label} lost"))
                await self._teardown_transport()
                if not self._running:
                    break
                backoff = self._timing.reconnect_backoff
                delay = backoff[0] if backoff else 1.0
                await asyncio.sleep(delay)
        finally:
            self._cleanup_local()

    async def _connect_cycle(self) -> None:
        attempts = max(1, self._timing.connect_attempts)
        last_error: LampError | None = None
        for attempt in range(1, attempts + 1):
            if not self._running:
                raise LampConnectionError("stopped")
            try:
                await self._attempt_connection()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                err = _as_lamp_error(exc)
                last_error = err
                self._record_attempt_error(err)
                _LOGGER.debug(
                    "Connection attempt %d/%d to %s failed: %s",
                    attempt,
                    attempts,
                    self._label,
                    _describe_error(err),
                )
                await self._teardown_transport()
                if not self._running:
                    if err is exc:
                        raise
                    raise err from exc
                if attempt < attempts:
                    await asyncio.sleep(self._timing.connect_retry_delay)
                continue
            event = self._disconnect_event
            if event is not None:
                await event.wait()
            return
        if last_error is None:
            last_error = LampConnectionError(f"could not connect to {self._label}")
        raise last_error

    async def _attempt_connection(self) -> None:
        _LOGGER.debug("Connecting to %s", self._label)
        self._link_lost_during_setup = False
        self._product_info_answered = False
        self._disconnect_event = asyncio.Event()
        self._connected = False

        await self._bounded(self._transport.connect(), self._timing.connect_timeout, "connect")
        # A transport may retry internally and report an abandoned attempt
        # disconnected before returning the healthy link; do not condemn it.
        self._link_lost_during_setup = False
        self._require_running()

        discovered = await self._bounded(
            self._transport.discover_characteristics(),
            self._timing.connect_timeout,
            "characteristic discovery",
        )
        self._require_running()
        chars = {uuid.lower(): frozenset(properties) for uuid, properties in discovered.items()}
        for uuid in _REQUIRED_CHARACTERISTICS:
            if uuid not in chars:
                raise LampConnectionError(
                    f"lamp does not expose required characteristic {_short_uuid(uuid)}"
                )
        self._chars = chars
        self._auth_assembler.reset()
        self._attr_assembler.reset()
        self._connected = False  # not usable until the handshake completes

        # Only the auth characteristic notifies before authentication.
        await self._subscribe(CHAR_AUTH, self._on_auth_notification, "auth characteristic")
        self._require_running()
        self._raise_if_link_lost()

        await self._request_product_info()
        self._raise_if_link_lost()
        await self._handshake()
        _LOGGER.debug("Authenticated with %s", self._label)
        self._raise_if_link_lost()

        for uuid in _STATE_CHARACTERISTICS:
            self._require_running()
            self._raise_if_link_lost()
            if uuid not in self._chars:
                continue
            try:
                callback = functools.partial(self._on_state_notification, uuid)
                await self._subscribe(uuid, callback, _short_uuid(uuid))
            except asyncio.CancelledError:
                raise
            except Exception as err:
                self._raise_if_link_lost()
                self._require_running()
                _LOGGER.debug(
                    "Could not subscribe to %s on %s: %s",
                    _short_uuid(uuid),
                    self._label,
                    _describe_error(err),
                )
            self._raise_if_link_lost()
        try:
            await self._subscribe(CHAR_WRITE_ATTR, self._on_attribute_notification, "attributes")
        except asyncio.CancelledError:
            raise
        except Exception as err:
            self._raise_if_link_lost()
            self._require_running()
            _LOGGER.debug(
                "Could not subscribe to the attribute channel on %s: %s. "
                "Daylight-mode changes may not be reported.",
                self._label,
                _describe_error(err),
            )
        self._raise_if_link_lost()
        self._require_running()

        read = await self._read_state()
        # Reads and subscriptions above tolerate errors, so a dropped link would
        # otherwise go unnoticed and the session would look connected forever.
        self._raise_if_link_lost()
        self._require_running()
        if read.attempted > 0 and read.succeeded == 0:
            raise LampConnectionError(f"could not read the lamp state from {self._label}")
        self._patch_state(self._filter_notified_patch(read.patch, read.revisions))

        signal = self._disconnect_event
        self._last_error = None
        self._auth_error = None
        self._auth_error_event.clear()
        self._auth_strikes = 0
        self._set_connected(True)
        self._start_polling()
        # Everything else is best effort and must not delay "connected".
        self._after_connect_task = asyncio.create_task(
            self._after_connect(signal),
            name=f"dyson-lightcycle:{self._name}:after-connect",
        )

    async def _subscribe(
        self,
        uuid: str,
        callback: Callable[[bytes], None],
        what: str,
    ) -> None:
        for attempt in (1, 2):
            try:
                await self._bounded(
                    self._transport.subscribe(uuid, callback),
                    self._timing.operation_timeout,
                    f"subscribe to {what}",
                )
                return
            except asyncio.CancelledError:
                raise
            except Exception:
                if attempt == 2:
                    raise
                self._require_running()
                self._raise_if_link_lost()

    def _record_attempt_error(self, error: LampError) -> None:
        if error is self._last_error:
            return
        self._last_error = error
        if isinstance(error, LampAuthError):
            self._auth_error = error
            self._auth_error_event.set()
        else:
            self._auth_error = None
            self._auth_error_event.clear()
        self._wake_status_waiters()
        self._notify()

    def _raise_auth_strike(self, message: str, cause: BaseException | None = None) -> NoReturn:
        self._auth_strikes += 1
        limit = max(1, self._timing.auth_failure_limit)
        if self._auth_strikes >= limit:
            error: LampError = LampAuthError(message)
        else:
            error = LampConnectionError(f"{message} (auth strike {self._auth_strikes}/{limit})")
        if cause is not None:
            raise error from cause
        raise error

    def _require_running(self) -> None:
        if not self._running:
            raise LampConnectionError("stopped")

    def _raise_if_link_lost(self) -> None:
        if self._link_lost_during_setup:
            raise LampConnectionError("link lost during connection setup")

    async def _after_connect(self, signal: asyncio.Event | None) -> None:
        def alive() -> bool:
            return self._connected and self._disconnect_event is signal

        try:
            try:
                # Post-connect writes share the command queue so the lamp's
                # 150 ms pacing holds even when a command arrives right after
                # reconnecting.
                await self._enqueue_fragments("connect-clock", CHAR_WRITE_ATTR, build_clock_write())
            except asyncio.CancelledError:
                raise
            except Exception as err:
                _LOGGER.debug("Clock write to %s failed: %s", self._label, _describe_error(err))
            if not alive():
                return

            # Subscriptions are confirmed with 0x98 (not the 0x94 write ack), so
            # they are plain writes; the lamp pushes a 0x97 report for each once
            # subscribed.
            for attribute in _SUBSCRIBED_ATTRIBUTES:
                if not alive():
                    return
                try:
                    await self._enqueue_fragments(
                        f"connect-attr-sub-{attribute}",
                        CHAR_WRITE_ATTR,
                        build_attribute_subscribe(attribute),
                        response=False,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as err:
                    _LOGGER.debug(
                        "Could not subscribe to attribute 0x%x on %s: %s",
                        attribute,
                        self._label,
                        _describe_error(err),
                    )

            daylight = await self._read_attribute(ATTR_DAYLIGHT)
            if (
                alive()
                and daylight is not None
                and daylight.status == 0
                and len(daylight.value) >= 1
            ):
                self._patch_state({"daylight": daylight.value[0] != 0})
        except asyncio.CancelledError:
            raise
        except Exception as err:
            _LOGGER.debug(
                "Post-connect setup on %s failed: %s",
                self._label,
                _describe_error(err),
            )

    async def _request_product_info(self) -> None:
        """Request product info before the handshake.

        Must precede the handshake: the lamp silently ignores it otherwise. A
        missing answer is tolerated, a lost link is not.
        """
        future, handle = self._create_reply_waiter(
            MsgType.PRODUCT_INFO, self._timing.product_info_timeout
        )
        try:
            try:
                await self._write_fragments(
                    CHAR_AUTH, fragment_message(MsgType.REQUEST_PRODUCT_INFO)
                )
                await future
            except asyncio.CancelledError:
                raise
            except Exception as err:
                if self._link_lost_during_setup or not self._running:
                    if isinstance(err, LampError):
                        raise
                    raise LampConnectionError(
                        f"product info request to {self._label} failed: {_describe_error(err)}"
                    ) from err
                _LOGGER.debug(
                    "No product info from %s: %s",
                    self._label,
                    _describe_error(err),
                )
        finally:
            self._drop_reply_waiter(MsgType.PRODUCT_INFO, future, handle)

    async def _handshake(self) -> None:
        nonce = os.urandom(16)
        future_b, handle_b = self._create_reply_waiter(
            MsgType.REAUTH_PAYLOAD_B, self._timing.handshake_timeout
        )
        try:
            try:
                await self._write_fragments(
                    CHAR_AUTH,
                    fragment_message(
                        MsgType.REAUTH_PAYLOAD_A,
                        build_reauth_payload_a(self._account_id, self._key, nonce),
                    ),
                )
                message_b = await future_b
            except asyncio.CancelledError:
                raise
            except TimeoutError as err:
                if self._link_lost_during_setup or not self._running:
                    raise LampConnectionError(
                        f"link lost during handshake with {self._label}"
                    ) from err
                if not self._product_info_answered:
                    raise LampConnectionError(
                        f"{self._label} did not answer the handshake and "
                        "product info was not answered on this link"
                    ) from err
                self._raise_auth_strike(
                    f"{self._label} did not answer the handshake; "
                    "the LTK or account id may be wrong",
                    err,
                )
            except LampError:
                raise
            except Exception as err:
                if self._link_lost_during_setup or not self._running:
                    raise LampConnectionError(
                        f"handshake write to {self._label} failed: {_describe_error(err)}"
                    ) from err
                raise LampConnectionError(
                    f"handshake with {self._label} failed: {_describe_error(err)}"
                ) from err
            try:
                challenge = parse_reauth_payload_b(self._key, message_b.payload, nonce)
            except ReauthHmacError as err:
                raise LampAuthError(str(err)) from err
            except ValueError as err:
                self._raise_auth_strike(str(err), err)
        finally:
            self._drop_reply_waiter(MsgType.REAUTH_PAYLOAD_B, future_b, handle_b)

        future_e, handle_e = self._create_reply_waiter(
            MsgType.CONNECTION_ESTABLISHED, self._timing.handshake_timeout
        )
        try:
            try:
                await self._write_fragments(
                    CHAR_AUTH,
                    fragment_message(
                        MsgType.REAUTH_PAYLOAD_C,
                        build_reauth_payload_c(self._key, challenge),
                    ),
                )
                await future_e
            except asyncio.CancelledError:
                raise
            except TimeoutError as err:
                if self._link_lost_during_setup or not self._running:
                    raise LampConnectionError(
                        f"link lost during handshake with {self._label}"
                    ) from err
                raise LampConnectionError(
                    f"timed out waiting for authentication confirmation from {self._label}"
                ) from err
            except LampError:
                raise
            except Exception as err:
                raise LampConnectionError(
                    f"handshake confirmation write to {self._label} failed: {_describe_error(err)}"
                ) from err
        finally:
            self._drop_reply_waiter(MsgType.CONNECTION_ESTABLISHED, future_e, handle_e)
        self._auth_strikes = 0

    def _create_reply_waiter(
        self, msg_type: int, timeout: float
    ) -> tuple[asyncio.Future[Any], asyncio.TimerHandle]:
        loop = asyncio.get_running_loop()
        future: asyncio.Future[Any] = loop.create_future()

        def on_timeout() -> None:
            entry = self._reply_waiters.get(msg_type)
            if entry is not None and entry[0] is future:
                del self._reply_waiters[msg_type]
            if not future.done():
                future.set_exception(
                    TimeoutError(
                        f"timed out after {timeout * 1000:.0f}ms waiting for "
                        f"message 0x{msg_type:x} from {self._label}"
                    )
                )

        handle = loop.call_later(timeout, on_timeout)
        self._reply_waiters[msg_type] = (future, handle)
        return future, handle

    def _drop_reply_waiter(
        self,
        msg_type: int,
        future: asyncio.Future[Any],
        handle: asyncio.TimerHandle,
    ) -> None:
        handle.cancel()
        entry = self._reply_waiters.get(msg_type)
        if entry is not None and entry[0] is future:
            del self._reply_waiters[msg_type]
        if not future.done():
            future.cancel()
        elif not future.cancelled():
            future.exception()  # retrieve to avoid unhandled warnings

    # ---------------------------------------------------------------------------- reads

    async def _read_state(
        self,
        on_progress: Callable[[_StateReadResult], None] | None = None,
    ) -> _StateReadResult:
        patch: dict[str, Any] = {}
        attempted = 0
        succeeded = 0
        base_revisions = dict(self._notification_revisions)

        async def read(uuid: str) -> bytes | None:
            nonlocal attempted, succeeded
            if self._link_lost_during_setup:
                raise LampConnectionError("link lost during connection setup")
            if uuid not in self._chars:
                return None
            attempted += 1
            data = await self._try_read(uuid)
            if self._link_lost_during_setup:
                raise LampConnectionError("link lost during connection setup")
            if data is not None:
                succeeded += 1
            return data

        def report() -> None:
            if on_progress is not None:
                on_progress(_StateReadResult(dict(patch), attempted, succeeded, base_revisions))

        power = await read(CHAR_POWER)
        if power is not None and len(power) >= 1:
            patch["on"] = power[0] != 0
        report()

        raw_lumens = await read(CHAR_BRIGHTNESS_LM)
        if raw_lumens is not None and len(raw_lumens) >= 2 and self._now() >= self._ramping_until:
            lumens = int.from_bytes(raw_lumens[0:2], "little")
            # An off lamp reports 0 lm or a fading value; keep the last level.
            if patch.get("on") is not False:
                patch["brightness"] = lumens_to_percent(lumens)
        report()

        raw_kelvin = await read(CHAR_COLOR_TEMP)
        if raw_kelvin is not None:
            kelvin = read_kelvin(raw_kelvin)
            if kelvin is not None:
                patch["kelvin"] = kelvin
        report()

        auto_brightness = await read(CHAR_AUTO_BRIGHTNESS)
        if auto_brightness is not None and len(auto_brightness) >= 1:
            patch["auto_brightness"] = auto_brightness[0] != 0
        report()

        movement = await read(CHAR_MOVEMENT)
        if movement is not None and len(movement) >= 1:
            patch["movement"] = movement[0] != 0
        report()

        return _StateReadResult(patch, attempted, succeeded, base_revisions)

    async def _try_read(self, uuid: str) -> bytes | None:
        try:
            return await self._bounded(
                self._transport.read(uuid),
                self._timing.operation_timeout,
                f"read {_short_uuid(uuid)}",
            )
        except asyncio.CancelledError:
            raise
        except Exception as err:
            _LOGGER.debug(
                "Read %s from %s failed: %s",
                _short_uuid(uuid),
                self._label,
                _describe_error(err),
            )
            return None

    async def _read_attribute(self, attribute: int) -> AttributeReply | None:
        """Ask for an attribute value (0x90); None on refusal or timeout."""
        loop = asyncio.get_running_loop()
        result: asyncio.Future[AttributeReply | None] = loop.create_future()
        self._enqueue_sequence += 1
        sequence = self._enqueue_sequence
        settled = False

        def finish(reply: AttributeReply | None) -> None:
            nonlocal settled
            if settled:
                return
            settled = True
            waiter = self._attribute_waiters.get(attribute)
            if waiter is not None and waiter.future is result:
                del self._attribute_waiters[attribute]
                if waiter.handle is not None:
                    waiter.handle.cancel()
            if not result.done():
                result.set_result(reply)

        def on_timeout() -> None:
            _LOGGER.debug("No answer from %s for attribute 0x%x", self._label, attribute)
            finish(None)

        async def send_read() -> None:
            waiter = _AttributeWaiter(future=result)
            waiter.handle = loop.call_later(self._timing.attribute_timeout, on_timeout)
            self._attribute_waiters[attribute] = waiter
            await self._write_fragments(
                CHAR_WRITE_ATTR,
                build_attribute_read(attribute),
                response=False,
            )

        def on_queued_done(future: asyncio.Future[None]) -> None:
            if future.cancelled():
                finish(None)
                return
            exc = future.exception()
            if exc is not None:
                _LOGGER.debug(
                    "Attribute read 0x%x failed: %s",
                    attribute,
                    _describe_error(exc),
                )
                finish(None)

        queued = self._enqueue_write(f"attribute-read-{attribute}-{sequence}", send_read)
        queued.add_done_callback(on_queued_done)
        try:
            return await result
        except asyncio.CancelledError:
            finish(None)
            raise

    # ---------------------------------------------------------------------------- writes

    async def _write_char(self, uuid: str, data: bytes) -> None:
        if not self._connected:
            raise LampConnectionError(f"not connected to {self._label}")
        response = self._write_mode_for(uuid)
        await self._write_fragments(uuid, [data], response)

    def _write_mode_for(self, uuid: str) -> bool:
        properties = self._chars.get(uuid)
        return properties is not None and "write" in properties

    async def _write_fragments(
        self,
        uuid: str,
        fragments: list[bytes],
        response: bool | None = None,
    ) -> None:
        if response is None:
            response = self._write_mode_for(uuid)
        gap = self._timing.auth_fragment_gap
        for index, fragment in enumerate(fragments):
            if index > 0 and uuid == CHAR_AUTH and gap > 0:
                await asyncio.sleep(gap)
            try:
                await self._bounded(
                    self._transport.write(uuid, fragment, response),
                    self._timing.operation_timeout,
                    f"write to {_short_uuid(uuid)}",
                )
            except asyncio.CancelledError:
                raise
            except LampError:
                raise
            except Exception as err:
                raise LampConnectionError(
                    f"write to {_short_uuid(uuid)} failed: {_describe_error(err)}"
                ) from err

    async def _bounded(self, awaitable: Awaitable[Any], limit: float, what: str) -> Any:
        try:
            async with asyncio.timeout(limit):
                return await awaitable
        except TimeoutError as err:
            raise LampConnectionError(f"{what} on {self._label} timed out after {limit}s") from err
        except asyncio.CancelledError as err:
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                raise
            raise LampConnectionError(
                f"{what} on {self._label} was cancelled: {_describe_error(err)}"
            ) from err

    async def _enqueue_fragments(
        self,
        key: str,
        uuid: str,
        fragments: list[bytes],
        response: bool | None = None,
    ) -> None:
        async def run() -> None:
            await self._write_fragments(uuid, fragments, response)

        await self._enqueue_write(key, run)

    # -------------------------------------------------------------------- notifications

    def _on_auth_notification(self, data: bytes) -> None:
        message = self._auth_assembler.push(data)
        if message is None:
            return
        if message.type == MsgType.PRODUCT_INFO:
            self._product_info_answered = True
            info = parse_product_info(message.payload)
            if info is not None:
                self._product_info = info
                _LOGGER.debug(
                    "%s reports product type %s, firmware %s",
                    self._label,
                    info.product_type,
                    info.firmware,
                )
                self._notify()
        entry = self._reply_waiters.pop(message.type, None)
        if entry is not None:
            future, handle = entry
            handle.cancel()
            if not future.done():
                future.set_result(message)

    def _on_state_notification(self, uuid: str, data: bytes) -> None:
        self._reset_poll_failures()
        if uuid == CHAR_POWER and len(data) >= 1:
            self._mark_notified("on")
            self._patch_state({"on": data[0] != 0})
        elif uuid == CHAR_BRIGHTNESS_LM and len(data) >= 2:
            lumens = int.from_bytes(data[0:2], "little")
            # Zero lumens means the lamp is off, not dimmed to nothing. The
            # lamp also fades out when switched off; those falling values
            # are not a new level.
            if lumens > 0 and self._state.on:
                self._mark_notified("brightness")
                self._hold_reported_brightness(lumens_to_percent(lumens))
        elif uuid == CHAR_COLOR_TEMP:
            kelvin = read_kelvin(data)
            if kelvin is not None:
                self._mark_notified("kelvin")
                self._patch_state({"kelvin": kelvin})
        elif uuid == CHAR_AUTO_BRIGHTNESS and len(data) >= 1:
            self._mark_notified("auto_brightness")
            self._patch_state({"auto_brightness": data[0] != 0})
        elif uuid == CHAR_MOVEMENT and len(data) >= 1:
            self._mark_notified("movement")
            self._patch_state({"movement": data[0] != 0})

    def _on_attribute_notification(self, data: bytes) -> None:
        message = self._attr_assembler.push(data)
        if message is None:
            return
        parsed = parse_attribute_message(message)
        if parsed is None:
            _LOGGER.debug(
                "Unhandled attribute message 0x%x from %s",
                message.type,
                self._label,
            )
            return
        self._reset_poll_failures()
        if parsed.kind == "value":
            waiter = self._attribute_waiters.pop(parsed.attribute, None)
            if waiter is not None:
                if waiter.handle is not None:
                    waiter.handle.cancel()
                if not waiter.future.done():
                    waiter.future.set_result(AttributeReply(parsed.status, parsed.value))
        elif parsed.kind == "report":
            self._apply_attribute_report(parsed.attribute, parsed.value)
        # ack / subscribed / clock-ack are informational: subscriptions are
        # confirmed by the 0x97 reports that follow.

    def _apply_attribute_report(self, attribute: int, value: bytes) -> None:
        on = len(value) >= 1 and value[0] != 0
        if attribute == ATTR_DAYLIGHT:
            self._mark_notified("daylight")
            self._patch_state({"daylight": on})
            return
        preset = preset_for_attribute(attribute)
        if preset is None:
            return
        if on:
            self._mark_notified("preset")
            self._patch_state({"preset": preset})
        elif self._state.preset == preset:
            # The lamp reports the previously active preset off just after the
            # new one on; only clear it if it is the preset we thought active.
            self._mark_notified("preset")
            self._patch_state({"preset": "none"})

    # ------------------------------------------------------------------- state helpers

    def _now(self) -> float:
        return asyncio.get_running_loop().time()

    def _wake_status_waiters(self) -> None:
        waiters = list(self._status_waiters)
        self._status_waiters.clear()
        for waiter in waiters:
            if not waiter.done():
                waiter.set_result(None)

    def _set_connected(self, value: bool) -> None:
        if self._connected == value:
            return
        self._connected = value
        if value:
            _LOGGER.debug("Connected to %s", self._label)
        else:
            _LOGGER.debug("Disconnected from %s", self._label)
        self._wake_status_waiters()
        self._notify()

    def _mark_notified(self, *fields: str) -> None:
        for field in fields:
            self._notification_revisions[field] = self._notification_revisions.get(field, 0) + 1

    def _filter_notified_patch(
        self,
        patch: Mapping[str, Any],
        base_revisions: Mapping[str, int],
    ) -> dict[str, Any]:
        return {
            key: value
            for key, value in patch.items()
            if self._notification_revisions.get(key, 0) == base_revisions.get(key, 0)
        }

    def _bump_setting(self, setting: str) -> int:
        self._setting_revisions[setting] += 1
        return self._setting_revisions[setting]

    def _bump_ramp(self) -> int:
        self._ramp_revision += 1
        return self._ramp_revision

    def _expect_ramp(self) -> None:
        self._drop_reported_brightness()
        self._ramping_until = self._now() + self._timing.ramp_settle

    def _hold_reported_brightness(self, value: int) -> None:
        """Apply reported brightness shortly unless superseded."""
        if self._held_brightness is not None:
            self._held_brightness.value = value  # keep timer, steady stream gets through
            return
        loop = asyncio.get_running_loop()
        delay = max(_BRIGHTNESS_SETTLE, self._ramping_until - loop.time())
        held = _HeldBrightness(value=value)

        def apply() -> None:
            current = self._held_brightness
            self._held_brightness = None
            # Teardown cancels this timer, so the link is still alive here even
            # if the session is not marked connected yet (a notification
            # arriving during setup must not lose the level).
            if current is not None and self._state.on:
                self._patch_state({"brightness": current.value})

        held.handle = loop.call_later(delay, apply)
        self._held_brightness = held

    def _drop_reported_brightness(self) -> None:
        held = self._held_brightness
        if held is not None:
            if held.handle is not None:
                held.handle.cancel()
            self._held_brightness = None

    def _patch_state(self, patch: Mapping[str, Any], *, confirmed: bool = True) -> None:
        if confirmed:
            self._confirmed = with_patch(self._confirmed, patch)
        if ("on" in patch and patch["on"] is False) or "brightness" in patch:
            self._drop_reported_brightness()
        if not patch:
            return
        next_state = with_patch(self._state, patch)
        changed = any(getattr(self._state, key) != getattr(next_state, key) for key in patch)
        if not changed:
            return
        self._state = next_state
        _LOGGER.debug("%s state: %s", self._label, describe_lamp_state(next_state))
        self._notify()

    def _notify(self) -> None:
        for listener in list(self._listeners):
            try:
                listener()
            except Exception:
                _LOGGER.exception("Listener for %s failed", self._label)

    # -------------------------------------------------------------------- write pacing

    def _ensure_drain(self) -> None:
        if self._drain_task is None or self._drain_task.done():
            self._drain_task = asyncio.create_task(
                self._drain_writes(),
                name=f"dyson-lightcycle:{self._name}:writes",
            )

    def _enqueue_write(self, key: str, run: Callable[[], Awaitable[None]]) -> asyncio.Future[None]:
        loop = asyncio.get_running_loop()
        future: asyncio.Future[None] = loop.create_future()
        if not self._connected:
            future.set_exception(LampConnectionError(f"not connected to {self._label}"))
            return future
        pending = _PendingWrite(key, run, future)
        for index, existing in enumerate(self._pending_writes):
            if existing.key == key:
                # A newer value for the same characteristic supersedes the queued one.
                if not existing.future.done():
                    existing.future.set_result(None)
                self._pending_writes[index] = pending
                break
        else:
            self._pending_writes.append(pending)
        self._ensure_drain()
        return future

    async def _drain_writes(self) -> None:
        loop = asyncio.get_running_loop()
        while True:
            if not self._pending_writes:
                return
            if not self._connected:
                self._reject_pending_writes(LampConnectionError(f"not connected to {self._label}"))
                return
            wait = self._last_write_at + self._timing.min_write_gap - loop.time()
            if wait > 0:
                await asyncio.sleep(wait)
            if not self._connected:
                continue
            if not self._pending_writes:
                continue
            pending = self._pending_writes.pop(0)
            self._last_write_at = loop.time()
            try:
                await pending.run()
            except asyncio.CancelledError:
                if not pending.future.done():
                    pending.future.set_exception(
                        LampConnectionError(f"session stopped ({self._label})")
                    )
                raise
            except Exception as exc:
                err = _as_lamp_error(exc)
                _LOGGER.debug("Write to %s failed: %s", self._label, _describe_error(err))
                if not pending.future.done():
                    pending.future.set_exception(err)
            else:
                self._reset_poll_failures()
                if not pending.future.done():
                    pending.future.set_result(None)

    def _reject_pending_writes(self, error: LampError) -> None:
        pending = self._pending_writes
        self._pending_writes = []
        for write in pending:
            if not write.future.done():
                write.future.set_exception(error)

    # ---------------------------------------------------------------------------- polling

    def _stop_polling(self) -> None:
        handle = self._poll_handle
        self._poll_handle = None
        if handle is not None:
            handle.cancel()

    def _stop_verification(self) -> None:
        handle = self._verify_handle
        self._verify_handle = None
        if handle is not None:
            handle.cancel()

    def _start_polling(self) -> None:
        self._stop_polling()
        self._consecutive_poll_failures = 0
        interval = self._timing.poll_interval
        if interval <= 0:
            return
        loop = asyncio.get_running_loop()
        self._poll_handle = loop.call_later(interval, self._on_poll_timer)

    def _start_poll_task(self) -> None:
        if self._poll_task is not None and not self._poll_task.done():
            return
        self._poll_task = asyncio.create_task(
            self._poll_once(),
            name=f"dyson-lightcycle:{self._name}:poll",
        )
        self._poll_task.add_done_callback(self._on_poll_task_done)

    def _on_poll_timer(self) -> None:
        self._poll_handle = None
        if not self._connected:
            return
        interval = self._timing.poll_interval
        if interval > 0:
            loop = asyncio.get_running_loop()
            self._poll_handle = loop.call_later(interval, self._on_poll_timer)
        self._start_poll_task()

    def _schedule_verification(self) -> None:
        self._stop_verification()
        if self._timing.verify_delay <= 0 or not self._connected:
            return
        loop = asyncio.get_running_loop()
        delay = self._timing.verify_delay
        remaining_ramp = self._ramping_until - loop.time()
        if remaining_ramp > delay:
            delay = remaining_ramp
        self._verify_handle = loop.call_later(delay, self._on_verify_timer)

    def _on_verify_timer(self) -> None:
        self._verify_handle = None
        if not self._connected or self._timing.verify_delay <= 0:
            return
        if self._has_pending_commands():
            self._schedule_verification()
            return
        if self._poll_task is not None and not self._poll_task.done():
            self._schedule_verification()
            return
        self._start_poll_task()

    def _on_poll_task_done(self, task: asyncio.Task[None]) -> None:
        if self._poll_task is task:
            self._poll_task = None
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            _LOGGER.debug("Poll task for %s failed: %s", self._label, _describe_error(exc))

    async def _poll_once(self) -> None:
        if not self._connected or self._has_pending_commands():
            return
        signal = self._disconnect_event
        revision = self._control_revision
        timeout = max(0.05, self._timing.attribute_timeout * 5)
        latest: _StateReadResult | None = None

        def on_progress(result: _StateReadResult) -> None:
            nonlocal latest
            latest = result

        result: _StateReadResult | None = None
        try:
            async with asyncio.timeout(timeout):
                result = await self._read_state(on_progress=on_progress)
        except TimeoutError:
            result = None
        if not self._connected or self._disconnect_event is not signal:
            return
        if self._control_revision != revision or self._has_pending_commands():
            return  # a command appeared or was in flight; its value wins
        value = result if result is not None else latest
        if value is None:
            self._record_poll_failure("state read timed out")
            return
        if value.attempted > 0 and value.succeeded == 0:
            reason = "state read timed out" if result is None else "all state reads failed"
            self._record_poll_failure(reason)
            return
        self._reset_poll_failures()
        patch = self._filter_notified_patch(value.patch, value.revisions)
        self._patch_state(patch)

    def _has_pending_commands(self) -> bool:
        drain = self._drain_task
        draining = drain is not None and not drain.done()
        return draining or bool(self._pending_writes)

    def _reset_poll_failures(self) -> None:
        self._consecutive_poll_failures = 0

    def _record_poll_failure(self, reason: str) -> None:
        self._consecutive_poll_failures += 1
        _LOGGER.debug(
            "State poll of %s failed (%d/%d): %s",
            self._label,
            self._consecutive_poll_failures,
            _POLL_FAILURE_LIMIT,
            reason,
        )
        if self._consecutive_poll_failures >= _POLL_FAILURE_LIMIT:
            self._force_reconnect(f"lamp is not responding ({reason})")

    def _force_reconnect(self, reason: str) -> None:
        """Drop a link whose lamp no longer answers reads and let the loop reconnect."""
        if not self._connected:
            return
        _LOGGER.debug("Reconnecting to %s: %s", self._label, reason)
        self._stop_polling()
        self._stop_verification()
        self._set_connected(False)
        self._drop_reported_brightness()
        event = self._disconnect_event
        if event is not None:
            event.set()
        error = LampConnectionError(f"lost connection to {self._label}: {reason}")
        self._fail_session_waiters(error)
        self._reject_pending_writes(error)

    # ---------------------------------------------------------------------------- teardown

    def _on_transport_disconnected(self) -> None:
        loop = self._loop
        if loop is None:
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            self._handle_transport_disconnect()
        else:
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(self._handle_transport_disconnect)

    def _handle_transport_disconnect(self) -> None:
        if not self._running:
            return
        if not self._connected:
            self._link_lost_during_setup = True
            self._fail_session_waiters(
                LampConnectionError(f"lost connection to {self._label} during setup")
            )
            return
        self._stop_polling()
        self._stop_verification()
        self._set_connected(False)
        self._drop_reported_brightness()
        event = self._disconnect_event
        if event is not None:
            event.set()
        error = LampConnectionError(f"lost connection to {self._label}")
        self._fail_session_waiters(error)
        self._reject_pending_writes(error)

    async def _wait_cancelled_task(self, task: asyncio.Task[Any], what: str) -> None:
        try:
            await task
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                raise
            # Expected: stop() cancelled the child task.
        except Exception as err:
            _LOGGER.debug("%s task for %s failed: %s", what, self._label, _describe_error(err))

    def _cancel_background_now(self) -> list[tuple[asyncio.Task[Any], str]]:
        self._stop_polling()
        self._stop_verification()
        tasks: list[tuple[asyncio.Task[Any], str]] = []
        for attr, what in (
            ("_after_connect_task", "after-connect"),
            ("_drain_task", "write-drain"),
            ("_poll_task", "poll"),
        ):
            task = getattr(self, attr)
            setattr(self, attr, None)
            if task is not None:
                if not task.done():
                    task.cancel()
                tasks.append((task, what))
        return tasks

    def _cancel_for_stop(self) -> list[tuple[asyncio.Task[Any], str]]:
        tasks = self._cancel_background_now()
        supervisor = self._task
        self._task = None
        if supervisor is not None:
            if not supervisor.done():
                supervisor.cancel()
            tasks.insert(0, (supervisor, "supervisor"))
        return tasks

    async def _cancel_background_tasks(self) -> None:
        for task, what in self._cancel_background_now():
            await self._wait_cancelled_task(task, what)

    async def _teardown_transport(self) -> None:
        self._drop_reported_brightness()
        self._chars.clear()
        self._auth_assembler.reset()
        self._attr_assembler.reset()
        self._stop_polling()
        self._stop_verification()
        await self._cancel_background_tasks()
        try:
            await self._bounded(
                self._transport.disconnect(),
                self._timing.operation_timeout,
                "disconnect",
            )
        except asyncio.CancelledError:
            raise
        except Exception as err:
            _LOGGER.debug("Disconnect from %s failed: %s", self._label, _describe_error(err))

    def _fail_session_waiters(self, error: LampError) -> None:
        reply_entries = list(self._reply_waiters.items())
        self._reply_waiters.clear()
        for _, (future, handle) in reply_entries:
            handle.cancel()
            if not future.done():
                future.set_exception(error)
        attribute_entries = list(self._attribute_waiters.items())
        self._attribute_waiters.clear()
        for _, waiter in attribute_entries:
            if waiter.handle is not None:
                waiter.handle.cancel()
            if not waiter.future.done():
                waiter.future.set_result(None)

    def _cleanup_local(self) -> None:
        self._connected = False
        self._stop_polling()
        self._stop_verification()
        self._drop_reported_brightness()
        self._fail_session_waiters(LampConnectionError("session stopped"))
        self._reject_pending_writes(LampConnectionError("session stopped"))
        self._chars.clear()
        self._auth_assembler.reset()
        self._attr_assembler.reset()
