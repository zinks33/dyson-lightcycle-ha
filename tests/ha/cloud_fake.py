"""In-memory fake of the Dyson cloud client, patched through one factory.

``config_flow.async_create_cloud`` is replaced in tests so every flow gets a
``FakeDysonCloud`` backed by one shared controller. No network is touched.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any

from custom_components.dyson_lightcycle.lib.cloud import (
    CloudDevice,
    LoginResult,
    normalize_serial,
)
from custom_components.dyson_lightcycle.lib.errors import (
    CloudAuthError,
    CloudDeviceNotFoundError,
)

VALID_CODE = "123456"


@dataclass
class FakeAccount:
    """A Dyson account known to the fake cloud."""

    password: str
    account_id: str
    devices: list[CloudDevice] = field(default_factory=list)
    ltks: dict[str, str] = field(default_factory=dict)


class FakeCloudController:
    """Shared state and call log for every FakeDysonCloud created in a test."""

    def __init__(self) -> None:
        self.accounts: dict[str, FakeAccount] = {}
        self.expected_code = VALID_CODE
        self.begin_error: BaseException | None = None
        self.complete_error: BaseException | None = None
        self.devices_error: BaseException | None = None
        self.ltk_errors: dict[str, BaseException] = {}
        self.begin_gate: asyncio.Event | None = None
        self.begin_started = asyncio.Event()
        self.complete_gate: asyncio.Event | None = None
        self.complete_started = asyncio.Event()
        self.challenge_counter = 0
        self.challenges: dict[str, str] = {}
        self.token_counter = 0
        self.tokens: dict[str, str] = {}
        self.begin_calls: list[str] = []
        # Never stores the password: only what the flow sent, without secrets.
        self.complete_calls: list[dict[str, str]] = []
        self.device_calls = 0
        self.fetch_calls: list[str] = []
        self.countries: list[str] = []
        self.sessions: list[Any] = []

    def add_account(
        self,
        email: str,
        password: str,
        account_id: str,
        lamps: dict[str, str],
        *,
        other_devices: list[CloudDevice] | None = None,
        extra_ltks: dict[str, str] | None = None,
    ) -> FakeAccount:
        """Register an account.

        ``lamps`` maps a Bluetooth light's serial to its LTK. ``extra_ltks``
        can add keys for serials that are not listed as devices.
        """
        devices = [
            CloudDevice(serial=serial, name=f"Lamp {serial}", is_bluetooth_light=True)
            for serial in lamps
        ]
        if other_devices:
            devices.extend(other_devices)
        ltks = {normalize_serial(serial): ltk for serial, ltk in lamps.items()}
        if extra_ltks:
            ltks.update({normalize_serial(serial): ltk for serial, ltk in extra_ltks.items()})
        account = FakeAccount(password=password, account_id=account_id, devices=devices, ltks=ltks)
        self.accounts[email] = account
        return account


class FakeDysonCloud:
    """Stands in for ``lib.cloud.DysonCloud``."""

    def __init__(self, controller: FakeCloudController, session: Any, country: str) -> None:
        self._controller = controller
        self.session = session
        self.country = country
        controller.countries.append(country)
        controller.sessions.append(session)

    async def begin_login(self, email: str) -> str:
        controller = self._controller
        controller.begin_calls.append(email)
        controller.begin_started.set()
        if controller.begin_gate is not None:
            await controller.begin_gate.wait()
        if controller.begin_error is not None:
            raise controller.begin_error
        if email not in controller.accounts:
            raise CloudAuthError("email not registered")
        controller.challenge_counter += 1
        challenge = f"challenge-{controller.challenge_counter}"
        controller.challenges[challenge] = email
        return challenge

    async def complete_login(
        self, email: str, password: str, challenge_id: str, code: str
    ) -> LoginResult:
        controller = self._controller
        controller.complete_calls.append({"email": email, "challenge": challenge_id, "code": code})
        controller.complete_started.set()
        if controller.complete_gate is not None:
            await controller.complete_gate.wait()
        if controller.complete_error is not None:
            raise controller.complete_error
        if controller.challenges.get(challenge_id) != email:
            raise CloudAuthError("unknown challenge")
        account = controller.accounts.get(email)
        if account is None or account.password != password or code != controller.expected_code:
            raise CloudAuthError("email, password or code rejected")
        controller.token_counter += 1
        token = f"fake-token-{controller.token_counter}"
        controller.tokens[token] = email
        return LoginResult(token=token, account_id=account.account_id)

    async def get_devices(self, token: str) -> list[CloudDevice]:
        controller = self._controller
        controller.device_calls += 1
        if controller.devices_error is not None:
            raise controller.devices_error
        email = controller.tokens.get(token)
        if email is None or email not in controller.accounts:
            raise CloudAuthError("bad token")
        return list(controller.accounts[email].devices)

    async def fetch_ltk(self, serial: str, token: str) -> str:
        controller = self._controller
        controller.fetch_calls.append(serial)
        if serial in controller.ltk_errors:
            raise controller.ltk_errors[serial]
        email = controller.tokens.get(token)
        if email is None or email not in controller.accounts:
            raise CloudAuthError("bad token")
        account = controller.accounts[email]
        key = normalize_serial(serial)
        if key not in account.ltks:
            raise CloudDeviceNotFoundError("not registered to this account")
        return account.ltks[key]
