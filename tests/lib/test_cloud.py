"""Tests for the Dyson cloud sign-in client (ported from cloud.test.ts)."""

import asyncio
import contextlib
import inspect
import json
import os
import uuid
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import Any

import pytest
import pytest_socket
from aiohttp import ClientSession, UnixConnector, web

from custom_components.dyson_lightcycle.lib import cloud as cloud_module
from custom_components.dyson_lightcycle.lib.cloud import (
    CloudDevice,
    DysonCloud,
    LoginResult,
    default_culture,
    normalize_serial,
)
from custom_components.dyson_lightcycle.lib.errors import (
    CloudAuthError,
    CloudDeviceNotFoundError,
    CloudError,
    CloudRateLimitError,
)


@pytest.fixture(autouse=True)
def _allow_unix_sockets():
    pytest_socket.socket_allow_hosts(["127.0.0.1"], allow_unix_socket=True)


PROVISION_PATH = "/v1/provisioningservice/application/Android/version"
USERSTATUS_PATH = "/v3/userregistration/email/userstatus"
AUTH_PATH = "/v3/userregistration/email/auth"
VERIFY_PATH = "/v3/userregistration/email/verify"
MANIFEST_PATH = "/v3/manifest"
EMAIL = "fake-user@example.invalid"
PASSWORD = "fake-password-secret"
CODE = "123456"
TOKEN = "fake-bearer-token-secret"
CHALLENGE = "fake-challenge-id"
LTK_HEX = "00112233445566778899aabbccddeeff"


@dataclass
class _Request:
    method: str
    host: str
    path: str
    raw_path: str
    query: dict[str, str]
    headers: Any
    body: str


class _FakeCloud:
    def __init__(self, cloud: DysonCloud, requests: list[_Request]) -> None:
        self.cloud = cloud
        self.requests = requests


@contextlib.asynccontextmanager
async def _fake_cloud(
    monkeypatch: pytest.MonkeyPatch,
    responder: Callable[[_Request], Any],
    *,
    country: str = "GB",
) -> AsyncIterator[_FakeCloud]:
    requests: list[_Request] = []

    async def handle(request: web.Request) -> web.StreamResponse:
        body = await request.text()
        record = _Request(
            method=request.method,
            host=request.host,
            path=request.path,
            raw_path=str(request.rel_url.raw_path),
            query=dict(request.query),
            headers=request.headers.copy(),
            body=body,
        )
        requests.append(record)
        result = responder(record)
        if inspect.isawaitable(result):
            result = await result
        return result

    monkeypatch.setattr(cloud_module, "_API_HOST_COM", "http://appapi.cp.dyson.com")
    monkeypatch.setattr(cloud_module, "_API_HOST_CN", "http://appapi.cp.dyson.cn")
    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", handle)
    runner = web.AppRunner(app)
    await runner.setup()
    sock_path = f"/tmp/dlha-cloud-{uuid.uuid4().hex[:8]}.sock"
    site = web.UnixSite(runner, sock_path)
    await site.start()
    session = ClientSession(connector=UnixConnector(path=sock_path))
    try:
        yield _FakeCloud(DysonCloud(session, country), requests)
    finally:
        await session.close()
        await runner.cleanup()
        with contextlib.suppress(FileNotFoundError):
            os.unlink(sock_path)


def _json(data: Any, *, status: int = 200, headers: dict[str, str] | None = None) -> web.Response:
    return web.json_response(data, status=status, headers=headers)


def _text(text: str, *, status: int = 200, headers: dict[str, str] | None = None) -> web.Response:
    return web.Response(text=text, status=status, headers=headers)


def _default_responder(request: _Request) -> web.Response:
    if request.path == AUTH_PATH:
        return _json({"challengeId": CHALLENGE})
    if request.path == VERIFY_PATH:
        return _json({"token": TOKEN, "account": "fake-account-id"})
    if request.path == MANIFEST_PATH:
        return _json([])
    if request.path.startswith("/v1/lec/") and request.path.endswith("/ltk"):
        return _json({"ltk": LTK_HEX})
    return _json({})


class TestHelpers:
    def test_default_culture(self):
        assert default_culture("GB") == "en-GB"
        assert default_culture("UK") == "en-GB"
        assert default_culture("US") == "en-US"
        assert default_culture("DE") == "de-DE"
        assert default_culture("cn") == "zh-CN"
        assert default_culture("ZZ") == "en-ZZ"

    def test_hosts_and_serial_normalization(self):
        assert cloud_module._api_hostname("GB") == "https://appapi.cp.dyson.com"
        assert cloud_module._api_hostname("UK") == "https://appapi.cp.dyson.com"
        assert cloud_module._api_hostname("CN") == "https://appapi.cp.dyson.cn"
        assert cloud_module._api_hostname("cn") == "https://appapi.cp.dyson.cn"
        assert normalize_serial("  abc123 ") == "ABC123"
        assert normalize_serial("") == ""

    def test_login_result_repr_hides_token_and_account(self):
        result = LoginResult(token="super-secret-token", account_id="acc-1")
        assert result.token == "super-secret-token"
        assert "super-secret-token" not in repr(result)
        assert "super-secret-token" not in str(result)
        assert "acc-1" not in repr(result)
        assert "acc-1" not in str(result)

    def test_timeout_is_twenty_seconds(self):
        assert cloud_module._TIMEOUT_SECONDS == 20.0


class TestBeginLogin:
    async def test_uk_account_sends_country_gb_culture_en_gb_and_user_agent(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        async with _fake_cloud(monkeypatch, _default_responder, country="UK") as fake:
            result = await fake.cloud.begin_login(EMAIL)

        assert result == CHALLENGE
        requests = fake.requests
        assert len(requests) == 3
        provision, status, auth = requests
        assert provision.method == "GET"
        assert provision.path == PROVISION_PATH
        assert "Authorization" not in provision.headers
        assert status.method == "POST"
        assert status.path == USERSTATUS_PATH
        assert status.query == {"country": "GB"}
        assert json.loads(status.body) == {"email": EMAIL}
        assert auth.method == "POST"
        assert auth.path == AUTH_PATH
        assert auth.query == {"country": "GB", "culture": "en-GB"}
        assert json.loads(auth.body) == {"email": EMAIL}
        assert auth.headers["Content-Type"] == "application/json"
        for request in requests:
            assert request.host == "appapi.cp.dyson.com"
            assert request.headers["User-Agent"] == "dyson-lightcycle-ha/1.0"
            assert request.headers["Accept"] == "application/json"

    async def test_cn_account_uses_cn_host_and_zh_cn_culture(self, monkeypatch: pytest.MonkeyPatch):
        async with _fake_cloud(monkeypatch, _default_responder, country="cn") as fake:
            assert await fake.cloud.begin_login(EMAIL) == CHALLENGE

        assert all(request.host == "appapi.cp.dyson.cn" for request in fake.requests)
        assert fake.requests[1].query == {"country": "CN"}
        assert fake.requests[2].query == {
            "country": "CN",
            "culture": "zh-CN",
        }

    @pytest.mark.parametrize(
        "auth_body",
        [
            {},
            {"challengeId": ""},
            {"challengeId": None},
            {"challengeId": 12},
        ],
    )
    async def test_unknown_email_missing_challenge_is_auth_error(
        self, monkeypatch: pytest.MonkeyPatch, auth_body: dict[str, Any]
    ):
        def responder(request: _Request) -> web.Response:
            if request.path == AUTH_PATH:
                return _json(auth_body)
            return _default_responder(request)

        async with _fake_cloud(monkeypatch, responder) as fake:
            with pytest.raises(CloudAuthError) as excinfo:
                await fake.cloud.begin_login(EMAIL)
        assert EMAIL not in str(excinfo.value)

    @pytest.mark.parametrize("status", [400, 401, 403, 404, 422])
    @pytest.mark.parametrize("path", [AUTH_PATH, USERSTATUS_PATH])
    async def test_begin_login_4xx_is_auth_error_without_body_or_email(
        self,
        monkeypatch: pytest.MonkeyPatch,
        status: int,
        path: str,
    ):
        body_marker = "response-body-secret"

        def responder(request: _Request) -> web.Response:
            if request.path == path:
                return _text(body_marker, status=status)
            return _default_responder(request)

        async with _fake_cloud(monkeypatch, responder) as fake:
            with pytest.raises(CloudAuthError) as excinfo:
                await fake.cloud.begin_login(EMAIL)
        message = str(excinfo.value)
        assert str(status) in message
        assert path in message
        assert "POST" in message
        assert EMAIL not in message
        assert body_marker not in message

    async def test_provision_4xx_during_begin_login_is_plain_cloud_error(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        def responder(request: _Request) -> web.Response:
            return _text("provision-body-secret", status=403)

        async with _fake_cloud(monkeypatch, responder) as fake:
            with pytest.raises(CloudError) as excinfo:
                await fake.cloud.begin_login(EMAIL)
        assert not isinstance(excinfo.value, CloudAuthError)
        assert str(excinfo.value) == f"Dyson API GET {PROVISION_PATH} failed with HTTP 403"
        assert "provision-body-secret" not in str(excinfo.value)
        # The provisioning failure stopped begin_login before any email request.
        assert len(fake.requests) == 1

    async def test_bad_json_is_cloud_error_without_body(self, monkeypatch: pytest.MonkeyPatch):
        body_marker = "not-json-body-secret"

        def responder(request: _Request) -> web.Response:
            if request.path == AUTH_PATH:
                return _text(body_marker)
            return _default_responder(request)

        async with _fake_cloud(monkeypatch, responder) as fake:
            with pytest.raises(CloudError) as excinfo:
                await fake.cloud.begin_login(EMAIL)
        message = str(excinfo.value)
        assert message == f"Dyson API POST {AUTH_PATH} failed"
        assert body_marker not in message
        assert EMAIL not in message


class TestRateLimit:
    @pytest.mark.parametrize(
        ("headers", "body", "expected"),
        [
            ({"Retry-After": "120"}, "{}", 120),
            ({}, '{"title":"Error 1015","retry_after":900}', 900),
            ({"Retry-After": "not-a-number"}, '{"retry_after":45}', 45),
            ({"Retry-After": "12.2"}, "{}", 13),
            ({}, "<html></html>", None),
            ({"Retry-After": "0"}, '{"retry_after":30}', None),
        ],
    )
    async def test_rate_limit_retry_after_and_no_retry(
        self,
        monkeypatch: pytest.MonkeyPatch,
        headers: dict[str, str],
        body: str,
        expected: int | None,
    ):
        def responder(request: _Request) -> web.Response:
            return _text(body, status=429, headers=headers)

        async with _fake_cloud(monkeypatch, responder) as fake:
            with pytest.raises(CloudRateLimitError) as excinfo:
                await fake.cloud.begin_login(EMAIL)
        assert excinfo.value.retry_after == expected
        assert len(fake.requests) == 1
        assert "429" in str(excinfo.value)
        assert EMAIL not in str(excinfo.value)
        assert body not in str(excinfo.value)

    async def test_429_on_manifest_anywhere_is_rate_limit(self, monkeypatch: pytest.MonkeyPatch):
        def responder(request: _Request) -> web.Response:
            return _text(
                "manifest-body-secret",
                status=429,
                headers={"Retry-After": "60"},
            )

        async with _fake_cloud(monkeypatch, responder) as fake:
            with pytest.raises(CloudRateLimitError) as excinfo:
                await fake.cloud.get_devices(TOKEN)
        assert excinfo.value.retry_after == 60
        assert TOKEN not in str(excinfo.value)
        assert "manifest-body-secret" not in str(excinfo.value)


class TestCompleteLogin:
    async def test_complete_login_sends_fields_and_returns_result(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        async with _fake_cloud(monkeypatch, _default_responder) as fake:
            result = await fake.cloud.complete_login(EMAIL, PASSWORD, CHALLENGE, CODE)

        assert isinstance(result, LoginResult)
        assert result.token == TOKEN
        assert result.account_id == "fake-account-id"
        assert len(fake.requests) == 1
        request = fake.requests[0]
        assert request.method == "POST"
        assert request.path == VERIFY_PATH
        assert request.query == {"country": "GB", "culture": "en-GB"}
        assert json.loads(request.body) == {
            "challengeId": CHALLENGE,
            "email": EMAIL,
            "otpCode": CODE,
            "password": PASSWORD,
        }
        assert request.headers["Content-Type"] == "application/json"
        assert "Authorization" not in request.headers

    @pytest.mark.parametrize("status", [400, 401, 403])
    async def test_verify_400_401_403_are_auth_errors(
        self, monkeypatch: pytest.MonkeyPatch, status: int
    ):
        body_marker = "verify-body-secret"

        def responder(request: _Request) -> web.Response:
            return _text(body_marker, status=status)

        async with _fake_cloud(monkeypatch, responder) as fake:
            with pytest.raises(CloudAuthError) as excinfo:
                await fake.cloud.complete_login(EMAIL, PASSWORD, CHALLENGE, CODE)
        message = str(excinfo.value)
        assert str(status) in message
        assert VERIFY_PATH in message
        for secret in (EMAIL, PASSWORD, CODE, body_marker):
            assert secret not in message

    @pytest.mark.parametrize("status", [404, 500])
    async def test_verify_other_statuses_are_plain_cloud_errors(
        self, monkeypatch: pytest.MonkeyPatch, status: int
    ):
        def responder(request: _Request) -> web.Response:
            return _text("verify-body-secret", status=status)

        async with _fake_cloud(monkeypatch, responder) as fake:
            with pytest.raises(CloudError) as excinfo:
                await fake.cloud.complete_login(EMAIL, PASSWORD, CHALLENGE, CODE)
        assert not isinstance(excinfo.value, CloudAuthError)
        assert str(status) in str(excinfo.value)
        for secret in (EMAIL, PASSWORD, CODE, "verify-body-secret"):
            assert secret not in str(excinfo.value)

    @pytest.mark.parametrize(
        "response_body",
        [
            {},
            {"token": TOKEN},
            {"account": "acc"},
            {"token": "", "account": "acc"},
            {"token": TOKEN, "account": ""},
        ],
    )
    async def test_verify_missing_token_or_account_is_cloud_error(
        self, monkeypatch: pytest.MonkeyPatch, response_body: dict[str, Any]
    ):
        def responder(request: _Request) -> web.Response:
            return _json(response_body)

        async with _fake_cloud(monkeypatch, responder) as fake:
            with pytest.raises(CloudError) as excinfo:
                await fake.cloud.complete_login(EMAIL, PASSWORD, CHALLENGE, CODE)
        assert not isinstance(excinfo.value, CloudAuthError)
        assert str(excinfo.value) == f"Dyson API POST {VERIFY_PATH} failed"
        for secret in (EMAIL, PASSWORD, CODE):
            assert secret not in str(excinfo.value)

    async def test_verify_bad_json_is_cloud_error(self, monkeypatch: pytest.MonkeyPatch):
        def responder(request: _Request) -> web.Response:
            return _text("verify-json-secret")

        async with _fake_cloud(monkeypatch, responder) as fake:
            with pytest.raises(CloudError) as excinfo:
                await fake.cloud.complete_login(EMAIL, PASSWORD, CHALLENGE, CODE)
        assert str(excinfo.value) == f"Dyson API POST {VERIFY_PATH} failed"
        assert "verify-json-secret" not in str(excinfo.value)
        for secret in (EMAIL, PASSWORD, CODE):
            assert secret not in str(excinfo.value)


class TestGetDevices:
    async def test_lists_devices_and_marks_bluetooth_lights(self, monkeypatch: pytest.MonkeyPatch):
        devices = [
            {
                "serialNumber": "SER1",
                "name": "Desk Lamp",
                "category": "light",
                "connectionCategory": "wifiOnly",
            },
            {
                "serialNumber": "SER2",
                "name": "Floor Lamp",
                "category": "light",
                "connectionCategory": "bluetooth",
            },
            {
                "serialNumber": "SER3",
                "name": "Light Without Connection Category",
                "category": "light",
            },
            {
                "serialNumber": "SER4",
                "name": "Vacuum",
                "category": "vacuum",
                "connectionCategory": "wifiOnly",
            },
        ]

        def responder(request: _Request) -> web.Response:
            if request.path == MANIFEST_PATH:
                return _json(devices)
            return _default_responder(request)

        async with _fake_cloud(monkeypatch, responder) as fake:
            result = await fake.cloud.get_devices(TOKEN)

        assert result == [
            CloudDevice("SER1", "Desk Lamp", False),
            CloudDevice("SER2", "Floor Lamp", True),
            CloudDevice("SER3", "Light Without Connection Category", True),
            CloudDevice("SER4", "Vacuum", False),
        ]
        assert len(fake.requests) == 1
        request = fake.requests[0]
        assert request.method == "GET"
        assert request.path == MANIFEST_PATH
        assert request.headers["Authorization"] == f"Bearer {TOKEN}"
        assert request.query == {}

    @pytest.mark.parametrize("manifest", [{}, {"devices": []}, "nope", None])
    async def test_non_list_manifest_returns_empty_list(
        self, monkeypatch: pytest.MonkeyPatch, manifest: Any
    ):
        def responder(request: _Request) -> web.Response:
            return _json(manifest)

        async with _fake_cloud(monkeypatch, responder) as fake:
            assert await fake.cloud.get_devices(TOKEN) == []

    @pytest.mark.parametrize(
        "entry",
        [
            "not-an-object",
            {"name": "No Serial"},
            {"serialNumber": ""},
            {"serialNumber": "   ", "name": "Blank Serial"},
            {"serialNumber": 123, "name": "Bad Serial"},
            {"serialNumber": None},
        ],
    )
    async def test_entries_without_a_serial_are_skipped(
        self, monkeypatch: pytest.MonkeyPatch, entry: Any
    ):
        good = {"serialNumber": "SER1", "name": "Desk Lamp", "category": "light"}

        def responder(request: _Request) -> web.Response:
            return _json([entry, good])

        async with _fake_cloud(monkeypatch, responder) as fake:
            result = await fake.cloud.get_devices(TOKEN)

        assert result == [CloudDevice("SER1", "Desk Lamp", True)]

    @pytest.mark.parametrize("name", [None, "", 12, {"nested": "value"}])
    async def test_device_name_is_optional(self, monkeypatch: pytest.MonkeyPatch, name: Any):
        item: dict[str, Any] = {
            "serialNumber": "SER1",
            "category": "light",
            "connectionCategory": "bluetooth",
        }
        if name is not None:
            item["name"] = name

        def responder(request: _Request) -> web.Response:
            return _json([item])

        async with _fake_cloud(monkeypatch, responder) as fake:
            result = await fake.cloud.get_devices(TOKEN)

        assert result == [CloudDevice("SER1", "", True)]

    @pytest.mark.parametrize("status", [401, 403, 500])
    async def test_manifest_non_auth_statuses_are_plain_cloud_errors(
        self, monkeypatch: pytest.MonkeyPatch, status: int
    ):
        def responder(request: _Request) -> web.Response:
            return _text("manifest-body-secret", status=status)

        async with _fake_cloud(monkeypatch, responder) as fake:
            with pytest.raises(CloudError) as excinfo:
                await fake.cloud.get_devices(TOKEN)
        assert not isinstance(excinfo.value, CloudAuthError)
        assert str(status) in str(excinfo.value)
        assert TOKEN not in str(excinfo.value)
        assert "manifest-body-secret" not in str(excinfo.value)


class TestFetchLtk:
    async def test_provisions_then_fetches_key_with_encoded_serial(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        serial = "AB C/1+2"

        async with _fake_cloud(monkeypatch, _default_responder) as fake:
            ltk = await fake.cloud.fetch_ltk(serial, TOKEN)

        assert ltk == LTK_HEX
        assert len(fake.requests) == 2
        provision, key_request = fake.requests
        assert provision.method == "GET"
        assert provision.path == PROVISION_PATH
        assert "Authorization" not in provision.headers
        assert key_request.method == "GET"
        assert key_request.raw_path == "/v1/lec/AB%20C%2F1%2B2/ltk"
        assert key_request.query == {}
        assert key_request.body == ""
        assert key_request.headers["Authorization"] == f"Bearer {TOKEN}"
        assert key_request.headers["X-Dyson-ApiAuthCode"] == "80541406"
        assert key_request.headers["User-Agent"] == "dyson-lightcycle-ha/1.0"

    async def test_key_is_validated_and_lowercased(self, monkeypatch: pytest.MonkeyPatch):
        def responder(request: _Request) -> web.Response:
            return _json({"ltk": LTK_HEX.upper()})

        async with _fake_cloud(monkeypatch, responder) as fake:
            assert await fake.cloud.fetch_ltk("SERIAL1", TOKEN) == LTK_HEX

    @pytest.mark.parametrize(
        "response_body",
        [{}, {"ltk": ""}, {"ltk": None}, {"ltk": "not-a-key"}],
    )
    async def test_missing_or_invalid_key_is_cloud_error(
        self, monkeypatch: pytest.MonkeyPatch, response_body: dict[str, Any]
    ):
        secret_serial = "SECRET-SERIAL-123"

        def responder(request: _Request) -> web.Response:
            if request.path.startswith("/v1/lec/"):
                return _json(response_body)
            return _default_responder(request)

        async with _fake_cloud(monkeypatch, responder) as fake:
            with pytest.raises(CloudError) as excinfo:
                await fake.cloud.fetch_ltk(secret_serial, TOKEN)
        assert not isinstance(excinfo.value, CloudAuthError)
        assert str(excinfo.value) == "Dyson API GET /v1/lec/<serial>/ltk failed"
        assert secret_serial not in str(excinfo.value)
        assert TOKEN not in str(excinfo.value)

    async def test_key_404_is_device_not_found_without_serial_or_body(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        secret_serial = "SECRET/SERIAL"

        def responder(request: _Request) -> web.Response:
            if request.path.startswith("/v1/lec/"):
                return _text("key-body-secret", status=404)
            return _default_responder(request)

        async with _fake_cloud(monkeypatch, responder) as fake:
            with pytest.raises(CloudDeviceNotFoundError) as excinfo:
                await fake.cloud.fetch_ltk(secret_serial, TOKEN)
        message = str(excinfo.value)
        assert "404" in message
        assert "/v1/lec/<serial>/ltk" in message
        assert "SECRET" not in message
        assert "key-body-secret" not in message
        assert TOKEN not in message

    @pytest.mark.parametrize("status", [400, 401, 403, 500])
    async def test_key_other_statuses_are_plain_cloud_errors(
        self, monkeypatch: pytest.MonkeyPatch, status: int
    ):
        def responder(request: _Request) -> web.Response:
            if request.path.startswith("/v1/lec/"):
                return _text("key-body-secret", status=status)
            return _default_responder(request)

        async with _fake_cloud(monkeypatch, responder) as fake:
            with pytest.raises(CloudError) as excinfo:
                await fake.cloud.fetch_ltk("SERIAL1", TOKEN)
        assert not isinstance(excinfo.value, CloudDeviceNotFoundError)
        assert not isinstance(excinfo.value, CloudAuthError)
        assert str(status) in str(excinfo.value)
        assert "SERIAL1" not in str(excinfo.value)
        assert "key-body-secret" not in str(excinfo.value)

    async def test_provision_429_during_key_request_is_rate_limit(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        def responder(request: _Request) -> web.Response:
            if request.path == PROVISION_PATH:
                return _text(
                    "provision-rate-body",
                    status=429,
                    headers={"Retry-After": "30"},
                )
            return _default_responder(request)

        async with _fake_cloud(monkeypatch, responder) as fake:
            with pytest.raises(CloudRateLimitError) as excinfo:
                await fake.cloud.fetch_ltk("SERIAL1", TOKEN)
        assert excinfo.value.retry_after == 30
        assert len(fake.requests) == 1
        assert "provision-rate-body" not in str(excinfo.value)


class TestFailuresAndSecurity:
    async def test_network_error_is_cloud_error_without_secrets(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(cloud_module, "_API_HOST_COM", "http://appapi.cp.dyson.com")
        sock_path = f"/tmp/dlha-missing-{uuid.uuid4().hex[:8]}.sock"
        connector = UnixConnector(path=sock_path)
        async with ClientSession(connector=connector) as session:
            cloud = DysonCloud(session, "GB")
            with pytest.raises(CloudError) as excinfo:
                await cloud.begin_login(EMAIL)
        message = str(excinfo.value)
        assert not isinstance(excinfo.value, CloudAuthError)
        # Only method, path template and status may appear in the message.
        assert message == f"Dyson API GET {PROVISION_PATH} failed"
        assert "Error" not in message
        assert EMAIL not in message

    async def test_timeout_is_cloud_error_without_secrets(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(cloud_module, "_TIMEOUT_SECONDS", 0.05)

        async def responder(request: _Request) -> web.Response:
            await asyncio.sleep(0.2)
            return _json({})

        async with _fake_cloud(monkeypatch, responder) as fake:
            with pytest.raises(CloudError) as excinfo:
                await fake.cloud.complete_login(EMAIL, PASSWORD, CHALLENGE, CODE)
        message = str(excinfo.value)
        assert not isinstance(excinfo.value, CloudAuthError)
        assert message == f"Dyson API POST {VERIFY_PATH} failed"
        for secret in (EMAIL, PASSWORD, CODE):
            assert secret not in message

    async def test_redirects_are_not_followed_and_authorization_not_forwarded(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        def responder(request: _Request) -> web.Response:
            return _text(
                "redirect-body-secret",
                status=302,
                headers={"Location": "https://example.invalid/steal"},
            )

        async with _fake_cloud(monkeypatch, responder) as fake:
            with pytest.raises(CloudError) as excinfo:
                await fake.cloud.get_devices(TOKEN)
        message = str(excinfo.value)
        assert len(fake.requests) == 1
        assert "302" in message
        assert TOKEN not in message
        assert "redirect-body-secret" not in message
        assert "Location" not in message

    async def test_error_messages_do_not_include_response_body_or_status_text(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        def responder(request: _Request) -> web.Response:
            return _text("super-secret-body", status=500, reason="Secret Reason")

        async with _fake_cloud(monkeypatch, responder) as fake:
            with pytest.raises(CloudError) as excinfo:
                await fake.cloud.get_devices(TOKEN)
        message = str(excinfo.value)
        assert "500" in message
        assert "super-secret-body" not in message
        assert "Secret Reason" not in message
