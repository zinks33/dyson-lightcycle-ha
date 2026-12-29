"""Minimal Dyson cloud client used to obtain a lamp's long-term key (LTK).

The endpoints are the ones the MyDyson app uses. This is an unofficial client
and Dyson may change the API at any time.
"""

import json
import math
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, urlencode

import aiohttp
from yarl import URL

from .crypto import format_ltk, parse_ltk
from .errors import (
    CloudAuthError,
    CloudDeviceNotFoundError,
    CloudError,
    CloudRateLimitError,
)

_API_HOST_COM = "https://appapi.cp.dyson.com"
_API_HOST_CN = "https://appapi.cp.dyson.cn"
_LTK_AUTH_CODE = "80541406"
_USER_AGENT = "dyson-lightcycle-ha/1.0"
_TIMEOUT_SECONDS = 20.0

_PROVISION_PATH = "/v1/provisioningservice/application/Android/version"
_USERSTATUS_PATH = "/v3/userregistration/email/userstatus"
_AUTH_PATH = "/v3/userregistration/email/auth"
_VERIFY_PATH = "/v3/userregistration/email/verify"
_MANIFEST_PATH = "/v3/manifest"
_LTK_PATH_TEMPLATE = "/v1/lec/{serial}/ltk"
_LTK_DISPLAY_PATH = "/v1/lec/<serial>/ltk"


def _error_message(method: str, display_path: str, status: int | None = None) -> str:
    """Error text that may contain only the method, path template and status."""
    if status is None:
        return f"Dyson API {method} {display_path} failed"
    return f"Dyson API {method} {display_path} failed with HTTP {status}"


_COUNTRY_LANGUAGE = {
    "AE": "ar",
    "AR": "es",
    "AT": "de",
    "AU": "en",
    "BE": "fr",
    "BR": "pt",
    "CA": "en",
    "CH": "de",
    "CL": "es",
    "CN": "zh",
    "CO": "es",
    "CZ": "cs",
    "DE": "de",
    "DK": "da",
    "ES": "es",
    "FI": "fi",
    "FR": "fr",
    "GB": "en",
    "GR": "el",
    "HK": "zh",
    "HU": "hu",
    "IE": "en",
    "IL": "he",
    "IN": "en",
    "IT": "it",
    "JP": "ja",
    "KR": "ko",
    "MX": "es",
    "MY": "ms",
    "NL": "nl",
    "NO": "nb",
    "NZ": "en",
    "PE": "es",
    "PH": "en",
    "PL": "pl",
    "PT": "pt",
    "RO": "ro",
    "RU": "ru",
    "SA": "ar",
    "SE": "sv",
    "SG": "en",
    "TH": "th",
    "TR": "tr",
    "TW": "zh",
    "US": "en",
    "VN": "vi",
    "ZA": "en",
}


def _normalize_country(country: str) -> str:
    code = country.strip().upper()
    return "GB" if code == "UK" else code


def _api_hostname(country: str) -> str:
    if _normalize_country(country) == "CN":
        return _API_HOST_CN
    return _API_HOST_COM


def default_culture(country: str) -> str:
    """Most likely BCP 47 culture for a country, e.g. GB -> en-GB."""
    code = _normalize_country(country)
    if not code:
        return "en"
    language = _COUNTRY_LANGUAGE.get(code, "en")
    return f"{language}-{code}"


def normalize_serial(serial: str) -> str:
    """Normalized form used only for serial matching."""
    return serial.strip().upper()


@dataclass(frozen=True)
class LoginResult:
    token: str
    account_id: str

    def __repr__(self) -> str:
        return "LoginResult(token=<hidden>, account_id=<hidden>)"


@dataclass(frozen=True)
class CloudDevice:
    serial: str
    name: str
    is_bluetooth_light: bool


def _js_number(value: Any) -> float | None:
    if isinstance(value, bool):
        return 1.0 if value else 0.0
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return 0.0
        try:
            number = float(stripped)
        except ValueError:
            return None
    else:
        return None
    if not math.isfinite(number):
        return None
    return number


def _retry_after_seconds(header: str | None, body: str) -> int | None:
    value: float | None = None
    if header is not None:
        value = _js_number(header)
    if value is None:
        try:
            data = json.loads(body)
        except ValueError:
            return None
        if isinstance(data, dict):
            value = _js_number(data.get("retry_after"))
    if value is None or value <= 0:
        return None
    return math.ceil(value)


class DysonCloud:
    """Async client for the subset of Dyson's cloud API used by pairing."""

    def __init__(self, session: aiohttp.ClientSession, country: str) -> None:
        self._session = session
        self._country = _normalize_country(country)
        self._culture = default_culture(self._country)
        self._timeout = aiohttp.ClientTimeout(total=_TIMEOUT_SECONDS)

    async def _provision(self) -> None:
        await self._request("GET", _PROVISION_PATH)

    async def begin_login(self, email: str) -> str:
        """Trigger the login email / OTP and return the challenge id."""
        await self._provision()
        await self._request(
            "POST",
            _USERSTATUS_PATH,
            query={"country": self._country},
            body={"email": email},
            auth_4xx=True,
        )
        data = await self._request(
            "POST",
            _AUTH_PATH,
            query={"country": self._country, "culture": self._culture},
            body={"email": email},
            auth_4xx=True,
        )
        if not isinstance(data, dict):
            raise CloudError(_error_message("POST", _AUTH_PATH))
        challenge_id = data.get("challengeId")
        if not isinstance(challenge_id, str) or not challenge_id:
            raise CloudAuthError(_error_message("POST", _AUTH_PATH))
        return challenge_id

    async def complete_login(
        self,
        email: str,
        password: str,
        challenge_id: str,
        code: str,
    ) -> LoginResult:
        """Exchange the emailed one-time code for a bearer token and account id."""
        data = await self._request(
            "POST",
            _VERIFY_PATH,
            query={"country": self._country, "culture": self._culture},
            body={
                "challengeId": challenge_id,
                "email": email,
                "otpCode": code,
                "password": password,
            },
            verify_auth=True,
        )
        if not isinstance(data, dict):
            raise CloudError(_error_message("POST", _VERIFY_PATH))
        token = data.get("token")
        account = data.get("account")
        if not isinstance(token, str) or not token or not isinstance(account, str) or not account:
            raise CloudError(_error_message("POST", _VERIFY_PATH))
        return LoginResult(token=token, account_id=account)

    async def get_devices(self, token: str) -> list[CloudDevice]:
        """List the devices registered to the account."""
        data = await self._request(
            "GET",
            _MANIFEST_PATH,
            headers={"Authorization": f"Bearer {token}"},
        )
        if not isinstance(data, list):
            return []
        devices: list[CloudDevice] = []
        for item in data:
            if not isinstance(item, dict):
                continue
            serial = item.get("serialNumber")
            if not isinstance(serial, str) or not serial.strip():
                continue
            name = item.get("name")
            is_bluetooth_light = (
                item.get("category") == "light" and item.get("connectionCategory") != "wifiOnly"
            )
            devices.append(
                CloudDevice(
                    serial=serial,
                    name=name if isinstance(name, str) else "",
                    is_bluetooth_light=is_bluetooth_light,
                )
            )
        return devices

    async def fetch_ltk(self, serial: str, token: str) -> str:
        """Fetch a lamp's long-term key; the lamp must be on this account."""
        await self._provision()
        encoded_serial = quote(serial, safe="-_.!~*'()")
        path = _LTK_PATH_TEMPLATE.format(serial=encoded_serial)
        data = await self._request(
            "GET",
            path,
            display_path=_LTK_DISPLAY_PATH,
            headers={
                "Authorization": f"Bearer {token}",
                "X-Dyson-ApiAuthCode": _LTK_AUTH_CODE,
            },
            device_key=True,
        )
        ltk = data.get("ltk") if isinstance(data, dict) else None
        if not isinstance(ltk, str) or not ltk:
            raise CloudError(_error_message("GET", _LTK_DISPLAY_PATH))
        try:
            parsed = parse_ltk(ltk)
        except ValueError:
            raise CloudError(_error_message("GET", _LTK_DISPLAY_PATH)) from None
        return format_ltk(parsed)

    def _status_error(
        self,
        status: int,
        method: str,
        display_path: str,
        *,
        auth_4xx: bool,
        verify_auth: bool,
        device_key: bool,
    ) -> CloudError:
        message = _error_message(method, display_path, status)
        if device_key and status == 404:
            return CloudDeviceNotFoundError(message)
        if auth_4xx and 400 <= status < 500:
            return CloudAuthError(message)
        if verify_auth and status in (400, 401, 403):
            return CloudAuthError(message)
        return CloudError(message)

    async def _request(
        self,
        method: str,
        path: str,
        *,
        display_path: str | None = None,
        query: dict[str, str] | None = None,
        body: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        auth_4xx: bool = False,
        verify_auth: bool = False,
        device_key: bool = False,
    ) -> Any:
        display = display_path if display_path is not None else path
        url_text = f"{_api_hostname(self._country)}{path}"
        if query:
            url_text += "?" + urlencode(query)
        url = URL(url_text, encoded=True)
        request_headers = {
            "User-Agent": _USER_AGENT,
            "Accept": "application/json",
        }
        if headers:
            request_headers.update(headers)
        request_kwargs: dict[str, Any] = {
            "headers": request_headers,
            "timeout": self._timeout,
            "allow_redirects": False,
        }
        if body is not None:
            request_headers["Content-Type"] = "application/json"
            request_kwargs["json"] = body
        try:
            async with self._session.request(method, url, **request_kwargs) as response:
                status = response.status
                if status == 429:
                    text = await response.text()
                    retry_after = _retry_after_seconds(response.headers.get("Retry-After"), text)
                    raise CloudRateLimitError(retry_after, _error_message(method, display, 429))
                if not 200 <= status < 300:
                    await response.read()
                    raise self._status_error(
                        status,
                        method,
                        display,
                        auth_4xx=auth_4xx,
                        verify_auth=verify_auth,
                        device_key=device_key,
                    )
                text = await response.text()
                if not text:
                    return {}
                try:
                    return json.loads(text)
                except json.JSONDecodeError, UnicodeDecodeError:
                    raise CloudError(_error_message(method, display)) from None
        except TimeoutError:
            raise CloudError(_error_message(method, display)) from None
        except aiohttp.ClientError, OSError:
            raise CloudError(_error_message(method, display)) from None
