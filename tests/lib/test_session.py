"""Tests for LampSession (ported from session.test.ts) plus lib additions."""

import asyncio
import logging
from collections.abc import Callable, Mapping
from dataclasses import replace
from typing import Any

import pytest

from custom_components.dyson_lightcycle.lib.errors import (
    LampAuthError,
    LampConnectionError,
    LampError,
)
from custom_components.dyson_lightcycle.lib.protocol import (
    CHAR_AUTH,
    CHAR_AUTO_BRIGHTNESS,
    CHAR_BRIGHTNESS_LM,
    CHAR_COLOR_TEMP,
    CHAR_MOVEMENT,
    CHAR_POWER,
    CHAR_WRITE_ATTR,
    MsgType,
    fragment_message,
    percent_to_lumens,
)
from custom_components.dyson_lightcycle.lib.session import LampSession, SessionTiming
from tests.mock_lamp import DEMO_ACCOUNT_ID, DEMO_LTK, MockLamp

FAST_TIMING = SessionTiming(
    min_write_gap=0.0,
    handshake_timeout=0.4,
    attribute_timeout=0.15,
    connect_attempts=1,
    connect_retry_delay=0.005,
    reconnect_backoff=(0.02, 0.02),
    poll_interval=0.0,
    ramp_settle=0.0,
    verify_delay=0.0,
    auth_fragment_gap=0.0,
)

_SESSIONS: list[LampSession] = []


@pytest.fixture(autouse=True)
async def _stop_sessions():
    yield
    sessions = list(_SESSIONS)
    _SESSIONS.clear()
    await asyncio.gather(*(session.stop() for session in sessions), return_exceptions=True)


def _setup(
    *,
    mock: Mapping[str, Any] | None = None,
    timing: Mapping[str, Any] | None = None,
    ltk: str | None = None,
) -> tuple[MockLamp, LampSession]:
    mock_options: dict[str, Any] = {
        "ltk": DEMO_LTK,
        "account_id": DEMO_ACCOUNT_ID,
        "latency_ms": 1.0,
    }
    if mock:
        mock_options.update(mock)
    lamp = MockLamp(**mock_options)
    timing_options = timing or {}
    session = LampSession(
        name="test",
        transport=lamp,
        ltk=ltk or DEMO_LTK,
        account_id=DEMO_ACCOUNT_ID,
        timing=replace(FAST_TIMING, **timing_options),
    )
    _SESSIONS.append(session)
    return lamp, session


async def _wait_for(
    predicate: Callable[[], bool],
    limit: float = 3.0,
    message: str = "condition",
) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + limit
    for _ in range(max(1, int(limit / 0.005) + 2)):
        if predicate():
            return
        if loop.time() >= deadline:
            break
        await asyncio.sleep(0.005)
    if predicate():
        return
    raise AssertionError(f"Timed out waiting for {message}")


async def _wait_connected(session: LampSession, limit: float = 3.0) -> None:
    event = asyncio.Event()

    def on_change() -> None:
        if session.connected:
            event.set()

    remove = session.add_listener(on_change)
    if session.connected:
        event.set()
    try:
        async with asyncio.timeout(limit):
            await event.wait()
    finally:
        remove()


def _connection_counts(session: LampSession) -> dict[str, int]:
    counts = {"connected": 0, "disconnected": 0}
    last = session.connected

    def on_change() -> None:
        nonlocal last
        current = session.connected
        if current == last:
            return
        last = current
        counts["connected" if current else "disconnected"] += 1

    session.add_listener(on_change)
    return counts


def _suppress_state_notifications(lamp: MockLamp) -> None:
    original_subscribe = lamp.subscribe

    async def subscribe(uuid: str, listener: Callable[[bytes], None]) -> None:
        if uuid in (CHAR_POWER, CHAR_BRIGHTNESS_LM, CHAR_COLOR_TEMP):
            await original_subscribe(uuid, lambda _data: None)
            return
        await original_subscribe(uuid, listener)

    lamp.subscribe = subscribe  # type: ignore[method-assign]


class _HangingConnectTransport:
    def __init__(self) -> None:
        self.address = "hang"
        self.connect_calls = 0
        self.aborted = False
        self.disconnect_calls = 0

    async def connect(self) -> None:
        self.connect_calls += 1
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            self.aborted = True
            raise

    async def disconnect(self) -> None:
        self.disconnect_calls += 1
        await asyncio.sleep(0.001)

    async def discover_characteristics(self) -> dict[str, frozenset[str]]:
        await asyncio.sleep(0.001)
        return {}

    async def read(self, uuid: str) -> bytes:
        await asyncio.sleep(0.001)
        return b""

    async def write(self, uuid: str, data: bytes, response: bool) -> None:
        await asyncio.sleep(0.001)

    async def subscribe(self, uuid: str, callback: Callable[[bytes], None]) -> None:
        await asyncio.sleep(0.001)

    def on_disconnected(self, callback: Callable[[], None]) -> Callable[[], None]:
        def unsubscribe() -> None:
            return None

        return unsubscribe


class TestLampSession:
    async def test_connects_authenticates_and_mirrors_lamp_state(self):
        mock, session = _setup(
            mock={
                "initial": {
                    "on": True,
                    "lumens": 550,
                    "kelvin": 4000,
                    "daylight": True,
                    "auto_brightness": True,
                }
            }
        )
        session.start()
        await _wait_connected(session)

        assert session.connected is True
        assert mock.is_connected is True

        await _wait_for(lambda: session.state.daylight is True, 2.0, "daylight read")
        await _wait_for(lambda: session.product_info is not None, 2.0, "product info")

        assert session.state.on is True
        assert session.state.brightness == 50  # 550 lm on the 100-1000 lm scale
        assert session.state.kelvin == 4000
        assert session.state.auto_brightness is True
        assert session.state.daylight is True
        assert session.state.movement is False
        assert session.state.preset == "none"
        assert session.product_info is not None
        assert session.product_info.product_type == "552"
        assert session.product_info.firmware == "0552PF.00.05.017.0002"
        assert mock.clock is not None
        assert mock.clock > 1_700_000_000

    async def test_sends_power_brightness_and_colour_commands_to_lamp(self):
        mock, session = _setup()
        session.start()
        await _wait_connected(session)

        await session.set_power(True)
        assert mock.state.on is True
        assert session.state.on is True

        await session.set_brightness(25)
        assert mock.state.lumens == percent_to_lumens(25)
        assert session.state.brightness == 25

        await session.set_kelvin(5000)
        assert mock.state.kelvin == 5000
        assert session.state.kelvin == 5000

        await session.set_kelvin(9999)  # clamped to the lamp's range
        assert mock.state.kelvin == 6500

        await session.set_power(False)
        assert mock.state.on is False

    async def test_paces_control_writes_and_coalesces_superseded_brightness(self):
        mock, session = _setup(timing={"min_write_gap": 0.04})
        session.start()
        await _wait_connected(session)
        await _wait_for(
            lambda: sum(1 for write in mock.writes if write.uuid == CHAR_WRITE_ATTR) >= 6,
            2.0,
            "post-connect setup writes",
        )
        loop = asyncio.get_running_loop()
        await _wait_for(
            lambda: len(mock.writes) > 0 and loop.time() - mock.writes[-1].at >= 0.045,
            1.0,
            "pacing gap after setup",
        )

        before = len(mock.writes)
        # The first write starts immediately; while it is in flight (and during
        # the pacing gap after it) newer values replace queued ones.
        first = asyncio.create_task(session.set_brightness(20))
        await _wait_for(
            lambda: any(write.uuid == CHAR_BRIGHTNESS_LM for write in mock.writes[before:]),
            1.0,
            "first brightness write",
        )
        superseded = asyncio.create_task(session.set_brightness(60))
        latest = asyncio.create_task(session.set_brightness(80))
        colour = asyncio.create_task(session.set_kelvin(3000))
        await asyncio.gather(first, superseded, latest, colour)

        control_writes = [
            write
            for write in mock.writes[before:]
            if write.uuid in (CHAR_BRIGHTNESS_LM, CHAR_COLOR_TEMP)
        ]
        # 20 % and then 80 % (60 % was superseded before it was sent), then 3000 K.
        assert len(control_writes) == 3
        assert mock.state.lumens == percent_to_lumens(80)
        assert mock.state.kelvin == 3000

        for index in range(1, len(control_writes)):
            gap = control_writes[index].at - control_writes[index - 1].at
            assert gap >= 0.035

    async def test_follows_changes_made_on_lamp_itself_through_notifications(self):
        mock, session = _setup()
        session.start()
        await _wait_connected(session)
        await _wait_for(lambda: session.state.daylight is False, 2.0, "initial daylight read")

        mock.press_power(True)
        await _wait_for(lambda: session.state.on is True, 1.5, "power")
        mock.press_brightness(50)
        await _wait_for(lambda: session.state.brightness == 50, 1.5, "brightness")
        mock.press_kelvin(4200)
        await _wait_for(lambda: session.state.kelvin == 4200, 1.0, "colour temperature")
        mock.press_daylight(True)
        await _wait_for(lambda: session.state.daylight is True, 1.0, "daylight")

        # A manual brightness write ends daylight tracking on the lamp.
        before = len(mock.writes)
        await session.set_brightness(80)
        assert any(write.uuid == CHAR_BRIGHTNESS_LM for write in mock.writes[before:])
        await _wait_for(
            lambda: session.state.daylight is False,
            1.0,
            "daylight cleared by manual write",
        )

    async def test_reconnects_after_unexpected_link_loss_and_rereads_state(self):
        mock, session = _setup(timing={"reconnect_backoff": (0.02,), "connect_attempts": 1})
        counts = _connection_counts(session)
        session.start()
        await _wait_for(lambda: counts["connected"] == 1, 2.0, "first connect")

        mock.simulate_disconnect()
        mock.press_power(True)  # changed while offline; no notifications delivered

        await _wait_for(lambda: counts["disconnected"] == 1, 1.0, "disconnected event")
        assert session.connected is False

        await _wait_for(lambda: counts["connected"] == 2, 3.0, "reconnect")
        assert session.connected is True
        await _wait_for(lambda: session.state.on is True, 1.0, "state re-read after reconnect")

    async def test_retries_transient_connection_failures_until_lamp_accepts(self):
        mock, session = _setup(
            mock={"fail_connects": 2},
            timing={"connect_attempts": 1, "reconnect_backoff": (0.01,) * 3},
        )
        session.start()
        await _wait_connected(session)
        assert session.connected is True
        assert mock.connect_count == 3

    async def test_never_reports_connected_with_wrong_ltk_and_stops_cleanly(self):
        _mock, session = _setup(
            ltk="ffffffffffffffffffffffffffffffff",
            timing={
                "handshake_timeout": 0.06,
                "connect_attempts": 1,
                "reconnect_backoff": (0.025, 0.025),
            },
        )
        connected_events = 0

        def on_change() -> None:
            nonlocal connected_events
            if session.connected:
                connected_events += 1

        session.add_listener(on_change)
        session.start()
        await asyncio.sleep(0.22)
        assert session.connected is False
        assert connected_events == 0

        loop = asyncio.get_running_loop()
        stopped = loop.time()
        await session.stop()
        assert loop.time() - stopped < 1.0
        assert session.connected is False

    async def test_keeps_last_level_while_lamp_fades_out_after_power_off(self):
        mock, session = _setup(mock={"initial": {"on": True, "lumens": 1000}})
        session.start()
        await _wait_connected(session)
        await session.set_power(False)
        mock.press_brightness(9)  # real lamp reports falling lumens during fade
        await asyncio.sleep(0.05)
        assert session.state.on is False
        assert session.state.brightness == 100

    async def test_ignores_fading_level_just_before_button_reports_off(self):
        mock, session = _setup(mock={"initial": {"on": True, "lumens": 1000}})
        session.start()
        await _wait_connected(session)
        levels: list[int] = []
        session.add_listener(lambda: levels.append(session.state.brightness))
        mock.press_brightness(54)
        mock.press_power(False)
        await _wait_for(lambda: session.state.on is False, 1.0, "off report")
        await asyncio.sleep(0.6)
        assert session.state.brightness == 100
        assert all(level == 100 for level in levels)

    async def test_ignores_stray_levels_while_ramping_to_commanded_one(self):
        mock, session = _setup(
            mock={"initial": {"on": True, "lumens": 1000}},
            timing={"ramp_settle": 0.8},
        )
        session.start()
        await _wait_connected(session)
        await session.set_brightness(24)
        levels: list[int] = []
        session.add_listener(lambda: levels.append(session.state.brightness))
        mock.press_brightness(85)
        await asyncio.sleep(0.55)
        assert session.state.brightness == 24
        mock.press_brightness(24)
        await asyncio.sleep(0.5)
        assert [level for level in levels if level != 24] == []
        # After the ramp, changes made on the lamp are followed again.
        mock.press_brightness(60)
        await _wait_for(lambda: session.state.brightness == 60, 1.5, "lamp-side change")

    async def test_brightness_notification_during_setup_is_not_lost(self):
        mock, session = _setup(mock={"initial": {"on": False, "lumens": 1000}})
        original_read = mock.read
        injected = False

        async def read(uuid: str) -> bytes:
            nonlocal injected
            if uuid == CHAR_BRIGHTNESS_LM and not injected:
                injected = True
                old = await original_read(uuid)
                # While setup is still reading the state, the lamp is switched
                # on and reports a new level. The held notification fires
                # before the session is marked connected.
                mock.press_power(True)
                mock.press_brightness(50)
                await asyncio.sleep(0.55)
                return old
            return await original_read(uuid)

        mock.read = read  # type: ignore[method-assign]
        session.start()
        await _wait_connected(session, 2.0)
        await _wait_for(lambda: session.state.brightness == 50, 0.5, "notified level")
        assert session.state.on is True

    async def test_rejects_commands_while_disconnected(self):
        _mock, session = _setup()
        with pytest.raises(LampConnectionError, match="not connected"):
            await session.set_power(True)

    async def test_uses_slow_poll_as_backstop_when_notifications_are_missed(self):
        mock, session = _setup(timing={"poll_interval": 0.025})
        session.start()
        await _wait_connected(session)

        # Change state without notification, as if one had been lost.
        mock.override_state({"on": True, "lumens": 550, "kelvin": 4200})
        await _wait_for(
            lambda: (
                session.state.on is True
                and session.state.brightness == 50
                and session.state.kelvin == 4200
            ),
            1.0,
            "poll backstop",
        )

    async def test_dropped_power_write_shown_applied_then_restored_from_poll(self):
        mock, session = _setup(
            mock={"drop_state_writes": 1, "initial": {"on": False}},
            timing={"poll_interval": 0.02, "ramp_settle": 0.0},
        )
        session.start()
        await _wait_connected(session)
        power_states: list[bool] = []
        session.add_listener(lambda: power_states.append(session.state.on))

        await session.set_power(True)

        # Write-without-response: a dropped write looks successful.
        assert session.state.on is True
        assert mock.state.on is False

        await _wait_for(lambda: session.state.on is False, 2.0, "poll restores off")
        assert mock.state.on is False
        assert power_states == [True, False]

    async def test_reconnects_instead_of_reporting_connected_when_setup_drops_link(
        self,
    ):
        mock, session = _setup(timing={"connect_attempts": 1, "reconnect_backoff": (0.01, 0.01)})
        original_read = mock.read
        setup_drops = 0

        async def read(uuid: str) -> bytes:
            nonlocal setup_drops
            if uuid == CHAR_POWER and setup_drops == 0:
                setup_drops += 1
                mock.simulate_disconnect()
            return await original_read(uuid)

        mock.read = read  # type: ignore[method-assign]
        connected_events = 0
        mock_connected_when_reported: list[bool] = []

        def on_change() -> None:
            nonlocal connected_events
            if session.connected:
                connected_events += 1
                mock_connected_when_reported.append(mock.is_connected)

        session.add_listener(on_change)
        session.start()
        await _wait_for(
            lambda: connected_events >= 1,
            3.0,
            "connect after setup link drop",
        )
        assert setup_drops == 1
        assert connected_events == 1
        assert mock_connected_when_reported == [True]
        assert session.connected is True
        assert mock.is_connected is True

        await asyncio.sleep(0.05)
        assert connected_events == 1
        assert session.connected is True
        assert mock.is_connected is True

    async def test_cancels_pending_connection_attempt_promptly_on_stop(self):
        transport = _HangingConnectTransport()
        session = LampSession(
            name="hang",
            transport=transport,
            ltk=DEMO_LTK,
            account_id=DEMO_ACCOUNT_ID,
            timing=replace(FAST_TIMING, connect_attempts=1, reconnect_backoff=(10.0,)),
        )
        _SESSIONS.append(session)
        session.start()
        await _wait_for(lambda: transport.connect_calls == 1, 0.5, "connect started")

        loop = asyncio.get_running_loop()
        started = loop.time()
        await session.stop()
        assert loop.time() - started < 0.2
        assert transport.aborted is True
        assert transport.disconnect_calls >= 1

    async def test_stop_on_connected_lamp_waits_for_transport_disconnect(self):
        mock, session = _setup()
        session.start()
        await _wait_connected(session)

        original_disconnect = mock.disconnect
        release = asyncio.Event()
        disconnect_calls = 0

        async def hooked_disconnect() -> None:
            nonlocal disconnect_calls
            disconnect_calls += 1
            await release.wait()

        mock.disconnect = hooked_disconnect  # type: ignore[method-assign]
        try:
            stopping = asyncio.create_task(session.stop())
            await asyncio.sleep(0.02)
            assert disconnect_calls >= 1
            assert stopping.done() is False
            release.set()
            await asyncio.wait_for(stopping, 1.0)
            assert stopping.done() is True
        finally:
            mock.disconnect = original_disconnect

    async def test_fails_attempt_promptly_when_link_drops_during_handshake(self):
        mock, session = _setup(
            timing={
                "handshake_timeout": 5.0,
                "connect_attempts": 1,
                "reconnect_backoff": (0.01, 0.01),
            }
        )
        original_write = mock.write
        auth_writes = 0

        async def write(uuid: str, data: bytes, response: bool) -> None:
            nonlocal auth_writes
            await original_write(uuid, data, response)
            if uuid == CHAR_AUTH:
                auth_writes += 1
                if auth_writes == 1:
                    mock.simulate_disconnect()

        mock.write = write  # type: ignore[method-assign]
        connected_events = 0

        def on_change() -> None:
            nonlocal connected_events
            if session.connected:
                connected_events += 1

        session.add_listener(on_change)
        loop = asyncio.get_running_loop()
        started = loop.time()
        session.start()
        await _wait_for(
            lambda: connected_events == 1,
            1.5,
            "prompt reconnect after handshake-time link drop",
        )
        assert loop.time() - started < 1.5
        assert auth_writes >= 2
        assert mock.is_connected is True

    async def test_reconnects_when_every_state_read_fails_on_consecutive_polls(
        self,
    ):
        mock, session = _setup(
            timing={
                "poll_interval": 0.02,
                "attribute_timeout": 0.15,
                "connect_attempts": 1,
                "reconnect_backoff": (0.05, 0.05),
            }
        )
        original_read = mock.read
        fail_reads = False

        async def read(uuid: str) -> bytes:
            if fail_reads:
                raise LampConnectionError("injected dead link")
            return await original_read(uuid)

        mock.read = read  # type: ignore[method-assign]
        counts = {"connected": 0, "disconnected": 0}
        last_connected = False

        def on_change() -> None:
            nonlocal last_connected, fail_reads
            current = session.connected
            if current == last_connected:
                return
            last_connected = current
            if current:
                counts["connected"] += 1
                if counts["connected"] == 1:
                    fail_reads = True
            else:
                counts["disconnected"] += 1
                fail_reads = False

        session.add_listener(on_change)
        session.start()
        await _wait_for(
            lambda: counts["disconnected"] == 1,
            2.0,
            "disconnect after failed polls",
        )
        assert session.connected is False
        assert counts["connected"] == 1
        await _wait_for(lambda: counts["connected"] == 2, 2.0, "reconnect after dead link")
        assert session.connected is True
        assert mock.is_connected is True

    async def test_does_not_hold_commands_behind_poll_stuck_on_dead_link(self):
        mock, session = _setup(
            timing={
                "poll_interval": 0.02,
                "attribute_timeout": 0.15,
                "connect_attempts": 1,
                "reconnect_backoff": (0.02,),
            }
        )
        session.start()
        await _wait_connected(session)
        await _wait_for(lambda: mock.clock is not None, 1.0, "post-connect setup")
        await asyncio.sleep(0.03)

        original_read = mock.read
        hang_reads = False
        reads_started = 0

        async def read(uuid: str) -> bytes:
            nonlocal reads_started
            if hang_reads:
                reads_started += 1
                await asyncio.Future()
            return await original_read(uuid)

        mock.read = read  # type: ignore[method-assign]
        hang_reads = True
        await _wait_for(lambda: reads_started > 0, 0.5, "poll started on dead link")
        loop = asyncio.get_running_loop()
        started = loop.time()
        await session.set_power(True)
        assert loop.time() - started < 0.15
        assert mock.state.on is True
        assert session.state.on is True
        hang_reads = False

    async def test_does_not_keep_optimistic_state_when_write_fails(self):
        mock, session = _setup(mock={"initial": {"on": False, "lumens": 1000, "kelvin": 4000}})
        session.start()
        await _wait_connected(session)
        await _wait_for(lambda: session.state.kelvin == 4000, 1.0, "initial state")

        original_write = mock.write

        async def write(uuid: str, data: bytes, response: bool) -> None:
            if uuid in (CHAR_POWER, CHAR_BRIGHTNESS_LM, CHAR_COLOR_TEMP):
                raise RuntimeError("injected write failure")
            await original_write(uuid, data, response)

        mock.write = write  # type: ignore[method-assign]
        states: list[tuple[bool, int, int]] = []
        session.add_listener(
            lambda: states.append(
                (
                    session.state.on,
                    session.state.brightness,
                    session.state.kelvin,
                )
            )
        )

        with pytest.raises(LampConnectionError, match="injected write failure"):
            await session.set_power(True)
        assert session.state.on is False
        with pytest.raises(LampConnectionError, match="injected write failure"):
            await session.set_brightness(20)
        assert session.state.brightness == 100
        with pytest.raises(LampConnectionError, match="injected write failure"):
            await session.set_kelvin(5000)
        assert session.state.kelvin == 4000
        assert states[-1] == (False, 100, 4000)
        assert (mock.state.on, mock.state.lumens, mock.state.kelvin) == (
            False,
            1000,
            4000,
        )

        mock.write = original_write  # type: ignore[method-assign]
        await session.set_power(True)
        assert session.state.on is True
        assert mock.state.on is True

    async def test_rejects_commands_to_disconnected_lamp_without_patching(self):
        mock, session = _setup(
            mock={"initial": {"on": False, "lumens": 1000, "kelvin": 4000}},
            timing={"reconnect_backoff": (10.0,)},
        )
        session.start()
        await _wait_connected(session)
        await _wait_for(lambda: session.state.kelvin == 4000, 1.0, "initial state")

        mock.simulate_disconnect()
        await _wait_for(lambda: session.connected is False, 0.5, "disconnected")
        states: list[bool] = []
        session.add_listener(lambda: states.append(session.state.on))

        with pytest.raises(LampConnectionError, match="not connected"):
            await session.set_power(True)
        with pytest.raises(LampConnectionError, match="not connected"):
            await session.set_brightness(50)
        with pytest.raises(LampConnectionError, match="not connected"):
            await session.set_kelvin(5000)
        assert session.state.on is False
        assert session.state.brightness == 100
        assert session.state.kelvin == 4000
        assert states == []

    async def test_paces_post_connect_setup_writes_and_command_after_connect(self):
        mock, session = _setup(
            mock={"initial": {"on": False, "lumens": 1000}},
            timing={"min_write_gap": 0.04},
        )
        session.start()
        await _wait_connected(session)
        await session.set_power(True)

        await _wait_for(
            lambda: (
                sum(1 for write in mock.writes if write.uuid == CHAR_WRITE_ATTR) >= 6
                and any(write.uuid == CHAR_POWER for write in mock.writes)
            ),
            3.0,
            "post-connect writes and command",
        )
        assert mock.clock is not None
        assert mock.clock > 1_700_000_000
        post_auth = [w for w in mock.writes if w.uuid != CHAR_AUTH]
        assert len(post_auth) >= 7
        for index in range(1, len(post_auth)):
            assert post_auth[index].at - post_auth[index - 1].at >= 0.035

    async def test_slow_five_read_poll_taking_longer_than_attribute_timeout(
        self,
    ):
        mock, session = _setup(
            mock={"initial": {"on": False, "lumens": 1000, "kelvin": 2700}},
            timing={
                "poll_interval": 0.02,
                "attribute_timeout": 2.0,
                "connect_attempts": 1,
                "reconnect_backoff": (0.01, 0.01),
            },
        )
        session.start()
        await _wait_connected(session)
        await _wait_for(lambda: mock.clock is not None, 1.0, "post-connect setup")
        await asyncio.sleep(0.03)

        original_read = mock.read
        slow_reads = False

        async def read(uuid: str) -> bytes:
            if slow_reads:
                await asyncio.sleep(0.45)  # five reads = 2.25 s > 2 s
            return await original_read(uuid)

        mock.read = read  # type: ignore[method-assign]
        counts = _connection_counts(session)
        mock.override_state({"on": True, "lumens": 550, "kelvin": 4200})
        slow_reads = True

        await _wait_for(
            lambda: session.state.kelvin == 4200,
            4.0,
            "slow poll result applied",
        )
        assert session.state.on is True
        assert session.state.brightness == 50
        assert session.state.kelvin == 4200
        assert session.connected is True
        assert counts["disconnected"] == 0
        slow_reads = False

    async def test_partial_poll_result_applied_and_not_counted_as_failed(self):
        mock, session = _setup(
            mock={"initial": {"on": False, "lumens": 1000, "kelvin": 2700}},
            timing={
                "poll_interval": 0.02,
                "attribute_timeout": 0.1,
                "connect_attempts": 1,
                "reconnect_backoff": (0.01, 0.01),
            },
        )
        session.start()
        await _wait_connected(session)
        await _wait_for(lambda: mock.clock is not None, 1.0, "post-connect setup")
        await asyncio.sleep(0.03)

        original_read = mock.read
        partial = False

        async def read(uuid: str) -> bytes:
            if partial:
                if uuid == CHAR_POWER:
                    return bytes([0x01])
                await asyncio.Future()  # later reads hang forever
            return await original_read(uuid)

        mock.read = read  # type: ignore[method-assign]
        counts = _connection_counts(session)
        partial = True

        await _wait_for(
            lambda: session.state.on is True,
            2.0,
            "partial poll result applied",
        )
        assert session.connected is True
        assert counts["disconnected"] == 0
        partial = False

    async def test_poll_cannot_undo_command_in_flight_when_poll_starts(self):
        mock, session = _setup(
            mock={"initial": {"on": True, "lumens": 1000, "kelvin": 4000}},
            timing={
                "poll_interval": 0.02,
                "attribute_timeout": 0.2,
                "connect_attempts": 1,
                "reconnect_backoff": (0.01, 0.01),
            },
        )
        session.start()
        await _wait_connected(session)
        await _wait_for(lambda: mock.clock is not None, 1.0, "post-connect setup")
        await asyncio.sleep(0.03)

        original_write = mock.write
        release = asyncio.Event()

        async def write(uuid: str, data: bytes, response: bool) -> None:
            if uuid == CHAR_POWER:
                await release.wait()
            await original_write(uuid, data, response)

        mock.write = write  # type: ignore[method-assign]
        state_events: list[bool] = []
        session.add_listener(lambda: state_events.append(session.state.on))

        command = asyncio.create_task(session.set_power(False))
        await _wait_for(lambda: session.state.on is False, 0.5, "optimistic power off")
        await asyncio.sleep(0.12)
        assert session.state.on is False
        assert True not in state_events

        release.set()
        await command
        assert session.state.on is False
        assert mock.state.on is False

    async def test_rolls_back_to_last_successful_write_when_notifications_missing(
        self,
    ):
        mock, session = _setup(mock={"initial": {"on": False, "lumens": 1000}})
        _suppress_state_notifications(mock)
        session.start()
        await _wait_connected(session)
        await _wait_for(lambda: mock.clock is not None, 1.0, "post-connect setup")

        await session.set_power(True)
        assert session.state.on is True

        original_write = mock.write

        async def write(uuid: str, data: bytes, response: bool) -> None:
            if uuid == CHAR_POWER:
                raise RuntimeError("injected write failure")
            await original_write(uuid, data, response)

        mock.write = write  # type: ignore[method-assign]
        with pytest.raises(LampConnectionError, match="injected write failure"):
            await session.set_power(False)
        assert mock.state.on is True
        assert session.state.on is True
        mock.write = original_write  # type: ignore[method-assign]

    async def test_older_failure_does_not_roll_back_newer_command(self):
        mock, session = _setup(mock={"initial": {"on": True, "lumens": 1000, "kelvin": 4000}})
        _suppress_state_notifications(mock)
        session.start()
        await _wait_connected(session)
        await _wait_for(
            lambda: sum(1 for write in mock.writes if write.uuid == CHAR_WRITE_ATTR) >= 6,
            1.0,
            "post-connect setup writes",
        )
        await asyncio.sleep(0.02)
        assert session.state.brightness == 100

        original_write = mock.write
        release = asyncio.Event()
        brightness_writes = 0

        async def write(uuid: str, data: bytes, response: bool) -> None:
            nonlocal brightness_writes
            if uuid == CHAR_BRIGHTNESS_LM:
                brightness_writes += 1
                if brightness_writes == 1:
                    await release.wait()
                    raise RuntimeError("injected older write failure")
            await original_write(uuid, data, response)

        mock.write = write  # type: ignore[method-assign]

        older = asyncio.create_task(session.set_brightness(20))
        await _wait_for(lambda: brightness_writes >= 1, 0.5, "older write started")
        newer = asyncio.create_task(session.set_brightness(60))
        await _wait_for(lambda: session.state.brightness == 60, 0.5, "optimistic newer value")
        release.set()
        with pytest.raises(LampConnectionError, match="injected older write failure"):
            await older
        assert session.state.brightness == 60
        await newer
        assert session.state.brightness == 60
        assert mock.state.lumens == percent_to_lumens(60)
        mock.write = original_write  # type: ignore[method-assign]

    # ------------------------------------------------------------ additions

    async def test_set_auto_brightness_and_set_movement_commands(self):
        mock, session = _setup(
            mock={"initial": {"on": True, "auto_brightness": False, "movement": False}}
        )
        session.start()
        await _wait_connected(session)

        before = len(mock.writes)
        await session.set_auto_brightness(True)
        assert session.state.auto_brightness is True
        assert mock.state.auto_brightness is True
        await session.set_movement(True)
        assert session.state.movement is True
        assert mock.state.movement is True

        new_writes = mock.writes[before:]
        auto_write = next(w for w in new_writes if w.uuid == CHAR_AUTO_BRIGHTNESS)
        move_write = next(w for w in new_writes if w.uuid == CHAR_MOVEMENT)
        assert auto_write.data == b"\x01"
        assert move_write.data == b"\x01"
        assert auto_write.response is False
        assert move_write.response is False

        await session.set_auto_brightness(False)
        await session.set_movement(False)
        assert session.state.auto_brightness is False
        assert session.state.movement is False
        assert mock.state.auto_brightness is False
        assert mock.state.movement is False

    async def test_auto_brightness_and_movement_are_optimistic_and_roll_back(self):
        mock, session = _setup(
            mock={"initial": {"on": True, "auto_brightness": False, "movement": False}}
        )
        session.start()
        await _wait_connected(session)

        original_write = mock.write
        release = asyncio.Event()
        held: list[str] = []

        async def write(uuid: str, data: bytes, response: bool) -> None:
            if uuid in (CHAR_AUTO_BRIGHTNESS, CHAR_MOVEMENT):
                held.append(uuid)
                await release.wait()
                raise RuntimeError("injected toggle failure")
            await original_write(uuid, data, response)

        mock.write = write  # type: ignore[method-assign]

        auto_task = asyncio.create_task(session.set_auto_brightness(True))
        await _wait_for(
            lambda: session.state.auto_brightness is True,
            0.5,
            "optimistic auto brightness",
        )
        release.set()
        with pytest.raises(LampConnectionError, match="injected toggle failure"):
            await auto_task
        assert session.state.auto_brightness is False

        release.clear()
        held.clear()
        move_task = asyncio.create_task(session.set_movement(True))
        await _wait_for(lambda: session.state.movement is True, 0.5, "optimistic movement")
        release.set()
        with pytest.raises(LampConnectionError, match="injected toggle failure"):
            await move_task
        assert session.state.movement is False
        assert mock.state.auto_brightness is False
        assert mock.state.movement is False
        mock.write = original_write  # type: ignore[method-assign]

        await session.set_auto_brightness(True)
        await session.set_movement(True)
        assert session.state.auto_brightness is True
        assert session.state.movement is True
        assert mock.state.auto_brightness is True
        assert mock.state.movement is True

    async def test_wrong_ltk_raises_lamp_auth_error_and_keeps_retrying(self):
        mock, session = _setup(
            ltk="ffffffffffffffffffffffffffffffff",
            timing={
                "handshake_timeout": 0.05,
                "connect_attempts": 1,
                "reconnect_backoff": (0.02, 0.02),
            },
        )
        session.start()
        with pytest.raises(LampAuthError):
            await session.wait_connected(1.0)
        assert isinstance(session.last_error, LampAuthError)
        assert session.connected is False
        await _wait_for(lambda: mock.connect_count >= 2, 1.0, "auth retry after backoff")

    async def test_wrong_account_raises_lamp_auth_error(self):
        _mock, session = _setup(
            mock={"account_id": "00000000-0000-4000-8000-000000000002"},
            timing={
                "handshake_timeout": 0.05,
                "connect_attempts": 1,
                "reconnect_backoff": (0.02, 0.02),
            },
        )
        session.start()
        with pytest.raises(LampAuthError, match="did not answer"):
            await session.wait_connected(1.0)
        assert isinstance(session.last_error, LampAuthError)

    async def test_tampered_reply_b_raises_lamp_auth_error(self):
        _mock, session = _setup(
            mock={"tamper_reply_b": True},
            timing={
                "handshake_timeout": 0.4,
                "connect_attempts": 1,
                "reconnect_backoff": (0.02, 0.02),
            },
        )
        session.start()
        with pytest.raises(LampAuthError, match="HMAC"):
            await session.wait_connected(1.0)
        assert isinstance(session.last_error, LampAuthError)

    async def test_silent_handshake_with_link_up_raises_lamp_auth_error(self):
        _mock, session = _setup(
            mock={"silent_auth": True},
            timing={
                "handshake_timeout": 0.08,
                "connect_attempts": 1,
                "reconnect_backoff": (0.02, 0.02),
            },
        )
        session.start()
        with pytest.raises(LampAuthError, match="did not answer"):
            await session.wait_connected(1.0)
        assert isinstance(session.last_error, LampAuthError)

    async def test_wait_connected_times_out_with_connection_error(self):
        _mock, session = _setup()
        with pytest.raises(LampConnectionError, match="timed out"):
            await session.wait_connected(0.05)

    async def test_wait_connected_returns_once_connected(self):
        mock, session = _setup()
        assert session.last_error is None
        session.start()
        await session.wait_connected(2.0)
        assert session.connected is True
        assert mock.is_connected is True
        assert session.last_error is None

    async def test_last_error_tracks_failure_then_clears_on_connect(self):
        mock, session = _setup(
            mock={"fail_connects": 1},
            timing={"connect_attempts": 1, "reconnect_backoff": (0.15, 0.15)},
        )
        session.start()
        await _wait_for(lambda: session.last_error is not None, 0.5, "connection error")
        assert isinstance(session.last_error, LampConnectionError)
        await _wait_for(lambda: session.connected, 1.0, "connect after first failure")
        assert session.last_error is None
        assert mock.is_connected is True

    async def test_listeners_notified_once_per_distinct_error(self):
        mock, session = _setup(
            mock={"fail_connects": 1000},
            timing={"connect_attempts": 1, "reconnect_backoff": (0.1, 0.1)},
        )
        seen: list[LampError | None] = []
        session.add_listener(lambda: seen.append(session.last_error))
        session.start()
        await _wait_for(lambda: session.last_error is not None, 0.5, "first error")
        first = session.last_error
        await asyncio.sleep(0.05)
        # Recording the same error object again (cycle end) must not notify.
        assert [err for err in seen if err is first] == [first]
        await _wait_for(lambda: session.last_error is not first, 0.5, "second error")
        second = session.last_error
        await asyncio.sleep(0.05)
        errors = [err for err in seen if err is not None]
        assert errors.count(first) == 1
        assert errors.count(second) == 1
        assert len({id(err) for err in errors}) == len(errors)
        assert mock.connect_count >= 2

    async def test_write_that_never_returns_does_not_wedge_write_queue(self):
        mock, session = _setup(
            mock={"initial": {"on": False, "lumens": 1000}},
            timing={"operation_timeout": 0.05, "min_write_gap": 0.0},
        )
        session.start()
        await _wait_connected(session)
        await _wait_for(lambda: mock.clock is not None, 1.0, "post-connect setup")
        await asyncio.sleep(0.02)

        original_write = mock.write
        brightness_writes = 0

        async def write(uuid: str, data: bytes, response: bool) -> None:
            nonlocal brightness_writes
            if uuid == CHAR_BRIGHTNESS_LM:
                brightness_writes += 1
                if brightness_writes == 1:
                    await asyncio.Future()  # never returns
            await original_write(uuid, data, response)

        mock.write = write  # type: ignore[method-assign]
        with pytest.raises(LampConnectionError, match="timed out"):
            await session.set_brightness(20)

        await session.set_brightness(30)
        assert mock.state.lumens == percent_to_lumens(30)
        assert session.state.brightness == 30

    async def test_stop_leaves_no_background_tasks_or_timers(self):
        mock, session = _setup(
            mock={"initial": {"on": True, "lumens": 1000}},
            timing={"poll_interval": 0.02, "ramp_settle": 0.0},
        )
        session.start()
        await _wait_connected(session)
        await _wait_for(lambda: mock.clock is not None, 1.0, "post-connect setup")
        await asyncio.sleep(0.03)
        mock.press_brightness(50)  # arms the brightness hold timer
        await asyncio.sleep(0.01)

        await session.stop()
        assert session.connected is False
        assert mock.is_connected is False
        leftover = [
            task for task in asyncio.all_tasks() if task.get_name().startswith("dyson-lightcycle")
        ]
        assert leftover == []

    # -------------------------------------------------------- review regressions

    async def test_silence_without_product_info_is_connection_error_not_auth(self):
        mock, session = _setup(
            timing={
                "product_info_timeout": 0.03,
                "handshake_timeout": 0.04,
                "connect_attempts": 1,
                "reconnect_backoff": (0.005,),
            }
        )
        original_write = mock.write
        request_fragment = fragment_message(MsgType.REQUEST_PRODUCT_INFO)[0]

        async def write(uuid: str, data: bytes, response: bool) -> None:
            if uuid == CHAR_AUTH and data == request_fragment:
                return  # drop the product-info request
            await original_write(uuid, data, response)

        mock.write = write  # type: ignore[method-assign]
        session.start()
        with pytest.raises(LampConnectionError, match="timed out"):
            await session.wait_connected(0.3)
        assert isinstance(session.last_error, LampConnectionError)
        assert not isinstance(session.last_error, LampAuthError)

    async def test_short_reply_b_counts_as_strike_until_three(self):
        mock, session = _setup(
            timing={
                "handshake_timeout": 0.05,
                "connect_attempts": 1,
                "reconnect_backoff": (0.02, 0.02),
            }
        )

        def short_reply(payload: bytes) -> None:
            mock._notify_message(CHAR_AUTH, MsgType.REAUTH_PAYLOAD_B, b"\x00\x00\x01")

        mock._on_reauth_a = short_reply  # type: ignore[method-assign]
        session.start()
        await _wait_for(lambda: mock.connect_count >= 2, 1.0, "second auth attempt")
        assert isinstance(session.last_error, LampConnectionError)
        assert not isinstance(session.last_error, LampAuthError)
        with pytest.raises(LampAuthError, match="too short"):
            await session.wait_connected(1.0)

    async def test_later_connection_error_clears_stale_auth_failure(self):
        mock, session = _setup(
            mock={"tamper_reply_b": True},
            timing={
                "handshake_timeout": 0.3,
                "connect_attempts": 1,
                "reconnect_backoff": (0.08, 0.08),
            },
        )
        session.start()
        await _wait_for(
            lambda: isinstance(session.last_error, LampAuthError),
            1.0,
            "immediate auth error",
        )

        async def fail_connect() -> None:
            raise LampConnectionError("injected connect failure")

        mock.connect = fail_connect  # type: ignore[method-assign]
        await _wait_for(
            lambda: (
                isinstance(session.last_error, LampConnectionError)
                and not isinstance(session.last_error, LampAuthError)
            ),
            1.0,
            "later connection error",
        )
        with pytest.raises(LampConnectionError, match="timed out"):
            await session.wait_connected(0.05)

    async def test_disconnect_reported_during_connect_does_not_condemn_link(self):
        mock, session = _setup(
            mock={"disconnect_during_connect": True},
            timing={"connect_attempts": 1, "reconnect_backoff": (0.02, 0.02)},
        )
        session.start()
        await _wait_connected(session, 1.0)
        assert session.connected is True
        assert mock.is_connected is True

    async def test_stray_cancelled_error_from_subscribe_does_not_kill_supervisor(
        self,
    ):
        mock, session = _setup(
            timing={
                "connect_attempts": 2,
                "connect_retry_delay": 0.005,
                "reconnect_backoff": (0.02,),
            }
        )
        original_subscribe = mock.subscribe
        cancels = 0

        async def subscribe(uuid: str, callback: Callable[[bytes], None]) -> None:
            nonlocal cancels
            if uuid == CHAR_AUTH and cancels == 0:
                cancels += 1
                raise asyncio.CancelledError("stack glitch")
            await original_subscribe(uuid, callback)

        mock.subscribe = subscribe  # type: ignore[method-assign]
        session.start()
        await _wait_connected(session, 1.0)
        assert cancels == 1
        assert mock.connect_count == 1
        assert session.connected is True

    async def test_stray_cancelled_error_from_write_does_not_kill_drain(self):
        mock, session = _setup(mock={"initial": {"on": True, "lumens": 1000}})
        session.start()
        await _wait_connected(session)
        await _wait_for(lambda: mock.clock is not None, 1.0, "post-connect setup")
        original_write = mock.write
        failed = False

        async def write(uuid: str, data: bytes, response: bool) -> None:
            nonlocal failed
            if uuid == CHAR_BRIGHTNESS_LM and not failed:
                failed = True
                raise asyncio.CancelledError("stack glitch")
            await original_write(uuid, data, response)

        mock.write = write  # type: ignore[method-assign]
        with pytest.raises(LampConnectionError, match="stack glitch"):
            await session.set_brightness(20)
        await session.set_brightness(30)
        assert mock.state.lumens == percent_to_lumens(30)
        assert session.state.brightness == 30

    async def test_stop_survives_stray_cancelled_disconnect(self):
        mock, session = _setup()
        session.start()
        await _wait_connected(session)

        async def disconnect() -> None:
            raise asyncio.CancelledError("stack glitch")

        mock.disconnect = disconnect  # type: ignore[method-assign]
        await session.stop()
        assert session.connected is False

    async def test_initial_state_read_does_not_overwrite_newer_notification(self):
        mock, session = _setup(mock={"initial": {"on": False, "lumens": 1000, "kelvin": 2700}})
        original_read = mock.read
        injected = False

        async def read(uuid: str) -> bytes:
            nonlocal injected
            if uuid == CHAR_POWER and not injected:
                injected = True
                mock.press_power(True)
                await asyncio.sleep(0.01)
                return b"\x00"
            return await original_read(uuid)

        mock.read = read  # type: ignore[method-assign]
        session.start()
        await _wait_connected(session)
        assert injected is True
        assert session.state.on is True

    async def test_poll_does_not_overwrite_value_notified_after_read_began(self):
        mock, session = _setup(mock={"initial": {"on": False, "lumens": 1000, "kelvin": 2700}})
        session.start()
        await _wait_connected(session)
        await _wait_for(
            lambda: (
                sum(1 for write in mock.writes if write.uuid == CHAR_WRITE_ATTR) >= 6
                and not session._has_pending_commands()
            ),
            1.0,
            "post-connect setup",
        )
        await asyncio.sleep(0.02)
        original_read = mock.read
        stale = True

        async def read(uuid: str) -> bytes:
            if uuid == CHAR_POWER and stale:
                mock.press_power(True)
                await asyncio.sleep(0.01)
                return b"\x00"
            return await original_read(uuid)

        mock.read = read  # type: ignore[method-assign]
        await session._poll_once()
        assert session.state.on is True

    async def test_stop_cancels_all_background_tasks_before_awaiting_any(self):
        mock, session = _setup(mock={"initial": {"on": True, "lumens": 1000}})
        session.start()
        await _wait_connected(session)
        await _wait_for(lambda: mock.clock is not None, 1.0, "post-connect setup")
        original_write = mock.write

        async def write(uuid: str, data: bytes, response: bool) -> None:
            if uuid == CHAR_BRIGHTNESS_LM:
                await asyncio.Future()  # blocks until the drain is cancelled
            await original_write(uuid, data, response)

        mock.write = write  # type: ignore[method-assign]
        command = asyncio.create_task(session.set_brightness(50))
        await _wait_for(
            lambda: any(
                task.get_name().endswith(":writes") and not task.done()
                for task in asyncio.all_tasks()
            ),
            0.5,
            "write drain task",
        )
        await asyncio.sleep(0.01)
        observed_uncancelled: list[bool] = []
        original_wait = session._wait_cancelled_task

        async def hook(task: Any, what: str) -> None:
            if what == "supervisor":
                drain_tasks = [
                    t
                    for t in asyncio.all_tasks()
                    if t.get_name().endswith(":writes") and not t.done()
                ]
                observed_uncancelled.append(any(t.cancelling() == 0 for t in drain_tasks))
            await original_wait(task, what)

        session._wait_cancelled_task = hook  # type: ignore[method-assign]
        try:
            await session.stop()
        finally:
            if not command.done():
                command.cancel()
            await asyncio.gather(command, return_exceptions=True)
            session._wait_cancelled_task = original_wait  # type: ignore[method-assign]
        assert observed_uncancelled == [False]

    async def test_stop_cancelled_still_reaches_transport_disconnect(self):
        mock, session = _setup()
        session.start()
        await _wait_connected(session)
        disconnect_calls = 0
        original_disconnect = mock.disconnect

        async def disconnect() -> None:
            nonlocal disconnect_calls
            disconnect_calls += 1
            await original_disconnect()

        mock.disconnect = disconnect  # type: ignore[method-assign]

        async def hang_wait(task: Any, what: str) -> None:
            await asyncio.Future()

        original_wait = session._wait_cancelled_task
        session._wait_cancelled_task = hang_wait  # type: ignore[method-assign]
        try:
            stop_task = asyncio.create_task(session.stop())
            await asyncio.sleep(0.01)
            stop_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await stop_task
        finally:
            session._wait_cancelled_task = original_wait  # type: ignore[method-assign]
        assert disconnect_calls >= 1

    async def test_verification_poll_corrects_lost_write_without_slow_poll(self):
        mock, session = _setup(
            mock={"drop_state_writes": 1, "initial": {"on": False}},
            timing={
                "poll_interval": 0.0,
                "verify_delay": 0.05,
                "ramp_settle": 0.0,
            },
        )
        session.start()
        await _wait_connected(session)
        await _wait_for(lambda: mock.clock is not None, 1.0, "post-connect setup")

        await session.set_power(True)
        assert session.state.on is True
        assert mock.state.on is False

        await _wait_for(lambda: session.state.on is False, 1.0, "verification poll")
        assert mock.state.on is False

    async def test_verification_poll_is_disabled_when_verify_delay_zero(self):
        mock, session = _setup(
            mock={"drop_state_writes": 1, "initial": {"on": False}},
            timing={"poll_interval": 0.0, "verify_delay": 0.0, "ramp_settle": 0.0},
        )
        session.start()
        await _wait_connected(session)
        await _wait_for(lambda: mock.clock is not None, 1.0, "post-connect setup")

        await session.set_power(True)
        await asyncio.sleep(0.15)
        assert session.state.on is True
        assert mock.state.on is False

    async def test_verification_poll_coalesces_to_one_after_last_command(self):
        mock, session = _setup(
            mock={"initial": {"on": True, "lumens": 1000}},
            timing={
                "poll_interval": 0.0,
                "verify_delay": 0.08,
                "ramp_settle": 0.0,
            },
        )
        session.start()
        await _wait_connected(session)
        await _wait_for(lambda: mock.clock is not None, 1.0, "post-connect setup")
        original_read = mock.read
        power_reads = 0

        async def read(uuid: str) -> bytes:
            nonlocal power_reads
            if uuid == CHAR_POWER:
                power_reads += 1
            return await original_read(uuid)

        mock.read = read  # type: ignore[method-assign]
        await session.set_kelvin(3000)
        await session.set_kelvin(4000)
        await session.set_kelvin(5000)
        await _wait_for(lambda: power_reads >= 1, 1.0, "verification poll")
        await asyncio.sleep(0.12)
        assert power_reads == 1

    async def test_failed_subscription_is_retried_once(self):
        mock, session = _setup()
        original_subscribe = mock.subscribe
        power_subscribes = 0

        async def subscribe(uuid: str, callback: Callable[[bytes], None]) -> None:
            nonlocal power_subscribes
            if uuid == CHAR_POWER:
                power_subscribes += 1
                if power_subscribes == 1:
                    raise LampConnectionError("injected subscribe failure")
            await original_subscribe(uuid, callback)

        mock.subscribe = subscribe  # type: ignore[method-assign]
        session.start()
        await _wait_connected(session)
        assert power_subscribes == 2
        assert session.connected is True

    async def test_setup_stops_subscribing_and_reading_when_link_is_lost(self):
        mock, session = _setup(timing={"connect_attempts": 1, "reconnect_backoff": (5.0,)})
        original_subscribe = mock.subscribe
        subscribed: list[str] = []

        async def subscribe(uuid: str, callback: Callable[[bytes], None]) -> None:
            await original_subscribe(uuid, callback)
            subscribed.append(uuid)
            if uuid == CHAR_POWER:
                mock.simulate_disconnect()

        mock.subscribe = subscribe  # type: ignore[method-assign]
        session.start()
        await _wait_for(lambda: session.last_error is not None, 1.0, "setup failure")
        assert subscribed == [CHAR_AUTH, CHAR_POWER]
        assert session.connected is False
        assert mock.connect_count == 1

    async def test_listener_exception_is_logged_with_traceback(self, caplog):
        mock, session = _setup(mock={"initial": {"on": False}})
        called: list[bool] = []

        def bad_listener() -> None:
            raise RuntimeError("listener boom")

        session.add_listener(bad_listener)
        session.add_listener(lambda: called.append(True))
        with caplog.at_level(
            logging.ERROR,
            logger="custom_components.dyson_lightcycle.lib.session",
        ):
            session.start()
            await _wait_connected(session)
        assert called
        records = [record for record in caplog.records if record.message.startswith("Listener for")]
        assert records
        assert records[0].exc_info is not None
        assert mock.is_connected is True
