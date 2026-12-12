"""Feishu / Lark Open Platform directory calls for enterprise identity, over plain HTTPS.

Three calls answer everything I4 asks: a tenant access token for the
installation (Auth V3 internal), which organisation that token belongs to
(Tenant V2), and one person's directory record (Contact V3). They need no
request signing, only a bearer token, so they use httpx directly instead of
``lark-oapi``: importing that SDK loads about ten thousand modules (15-20 s
and some 150 MiB on a Windows host, see larksuite/oapi-sdk-python#175) and
installs a process-global event loop, which the API process must not pay for
three REST calls (EIM-ADR-30). The SDK stays in the Channel worker, which
needs its long connection.

Responses are parsed strictly and only approved fields leave this module.
Secrets, tokens, identifiers and response bodies never reach a log line or an
exception message.
"""

from __future__ import annotations

import json
import math
from typing import Any, Final
from urllib.parse import quote

import httpx

from api.identity.providers.contracts import (
    FeishuClientFailure,
    FeishuDirectoryClientError,
    FeishuDirectoryUser,
    FeishuDomain,
    FeishuGetUserResponse,
    FeishuProviderCredential,
    FeishuTenantResponse,
    FeishuTenantTokenResponse,
)

_OPEN_HOSTS: Final[dict[FeishuDomain, str]] = {
    FeishuDomain.FEISHU: "https://open.feishu.cn",
    FeishuDomain.LARK: "https://open.larksuite.com",
}
_TENANT_TOKEN_PATH: Final = "/open-apis/auth/v3/tenant_access_token/internal"
_TENANT_PATH: Final = "/open-apis/tenant/v2/tenant/query"
_USER_PATH: Final = "/open-apis/contact/v3/users/"
_USER_AGENT: Final = "multirag-eim-i4"
_MAX_TOKEN_LENGTH: Final = 16_384
_MAX_IDENTIFIER_LENGTH: Final = 255
_MAX_PROVIDER_VALUE_LENGTH: Final = 512
_MAX_TOKEN_LIFETIME_SECONDS: Final = 86_400
_STATUS_FLAGS: Final = ("is_frozen", "is_resigned", "is_activated", "is_exited", "is_unjoin")


class FeishuOpenApiDirectoryClient:
    """The I4 directory seam over the Open Platform REST API."""

    def __init__(
        self,
        *,
        timeout_seconds: float = 10.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if not isinstance(timeout_seconds, int | float) or isinstance(timeout_seconds, bool) or not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
            raise ValueError("provider timeout must be positive")
        self._timeout_seconds = float(timeout_seconds)
        # ``transport`` is a test seam; ``None`` is httpx's own default.
        self._transport = transport

    async def fetch_tenant_token(
        self,
        credential: FeishuProviderCredential,
    ) -> FeishuTenantTokenResponse:
        response = await self._send(
            credential,
            "POST",
            _TENANT_TOKEN_PATH,
            body={"app_id": credential.app_id, "app_secret": credential.app_secret},
        )
        http_status, code, payload = _envelope(response)
        if code != 0 or not 200 <= http_status < 300:
            return FeishuTenantTokenResponse(http_status=http_status, code=code)
        # Auth V3 answers at the top level, not under ``data``.
        token = _text(payload.get("tenant_access_token"), max_length=_MAX_TOKEN_LENGTH, required=True)
        expires_in = payload.get("expire")
        if token is None or type(expires_in) is not int or not 0 < expires_in <= _MAX_TOKEN_LIFETIME_SECONDS:
            raise FeishuDirectoryClientError(FeishuClientFailure.RESPONSE_INVALID)
        return FeishuTenantTokenResponse(
            http_status=http_status,
            code=code,
            tenant_access_token=token,
            expires_in_seconds=expires_in,
        )

    async def get_tenant(
        self,
        credential: FeishuProviderCredential,
        *,
        tenant_access_token: str,
    ) -> FeishuTenantResponse:
        response = await self._send(credential, "GET", _TENANT_PATH, tenant_access_token=tenant_access_token)
        http_status, code, payload = _envelope(response)
        if code != 0 or not 200 <= http_status < 300:
            return FeishuTenantResponse(http_status=http_status, code=code)
        tenant = _object(_object(payload.get("data")).get("tenant"))
        tenant_key = _text(tenant.get("tenant_key"), max_length=_MAX_IDENTIFIER_LENGTH, required=True)
        return FeishuTenantResponse(http_status=http_status, code=code, tenant_key=tenant_key)

    async def get_user(
        self,
        credential: FeishuProviderCredential,
        *,
        tenant_access_token: str,
        identifier_type: str,
        identifier_value: str,
    ) -> FeishuGetUserResponse:
        response = await self._send(
            credential,
            "GET",
            _USER_PATH + quote(identifier_value, safe=""),
            tenant_access_token=tenant_access_token,
            params={"user_id_type": identifier_type},
        )
        http_status, code, payload = _envelope(response)
        if code != 0 or not 200 <= http_status < 300:
            return FeishuGetUserResponse(http_status=http_status, code=code)
        user = _object(_object(payload.get("data")).get("user"))
        status = _object(user.get("status"))
        flags = [status.get(name) for name in _STATUS_FLAGS]
        if any(type(flag) is not bool for flag in flags):
            raise FeishuDirectoryClientError(FeishuClientFailure.RESPONSE_INVALID)
        user_id = _text(user.get("user_id"), max_length=_MAX_IDENTIFIER_LENGTH, required=True)
        if user_id is None:
            raise FeishuDirectoryClientError(FeishuClientFailure.RESPONSE_INVALID)
        is_frozen, is_resigned, is_activated, is_exited, is_unjoin = (bool(flag) for flag in flags)
        return FeishuGetUserResponse(
            http_status=http_status,
            code=code,
            user=FeishuDirectoryUser(
                user_id=user_id,
                open_id=_text(user.get("open_id"), max_length=_MAX_IDENTIFIER_LENGTH),
                union_id=_text(user.get("union_id"), max_length=_MAX_IDENTIFIER_LENGTH),
                employee_no=_text(user.get("employee_no"), max_length=_MAX_IDENTIFIER_LENGTH),
                display_name=_text(user.get("name"), max_length=_MAX_PROVIDER_VALUE_LENGTH),
                is_frozen=is_frozen,
                is_resigned=is_resigned,
                is_activated=is_activated,
                is_exited=is_exited,
                is_unjoin=is_unjoin,
            ),
        )

    async def _send(
        self,
        credential: FeishuProviderCredential,
        method: str,
        path: str,
        *,
        tenant_access_token: str | None = None,
        body: dict[str, str] | None = None,
        params: dict[str, str] | None = None,
    ) -> httpx.Response:
        headers = {"User-Agent": _USER_AGENT}
        if tenant_access_token is not None:
            headers["Authorization"] = f"Bearer {tenant_access_token}"
        try:
            async with httpx.AsyncClient(
                base_url=_OPEN_HOSTS[credential.domain],
                timeout=self._timeout_seconds,
                transport=self._transport,
            ) as client:
                return await client.request(method, path, headers=headers, json=body, params=params)
        except httpx.HTTPError:
            # str(error) can carry the URL, and so the person's identifier.
            raise FeishuDirectoryClientError(FeishuClientFailure.TRANSPORT) from None


def _envelope(response: httpx.Response) -> tuple[int, int, dict[str, Any]]:
    """The HTTP status, the business ``code`` and the JSON body."""

    http_status = response.status_code
    try:
        payload: object = json.loads(response.content)
    except (ValueError, RecursionError):
        # A gateway page instead of an API answer is an outage, not a bad answer.
        failure = FeishuClientFailure.TRANSPORT if http_status >= 500 else FeishuClientFailure.RESPONSE_INVALID
        raise FeishuDirectoryClientError(failure) from None
    if type(payload) is not dict or type(payload.get("code")) is not int:
        raise FeishuDirectoryClientError(FeishuClientFailure.RESPONSE_INVALID)
    return http_status, payload["code"], payload


def _object(value: object) -> dict[str, Any]:
    if type(value) is not dict:
        raise FeishuDirectoryClientError(FeishuClientFailure.RESPONSE_INVALID)
    return value


def _text(value: object, *, max_length: int, required: bool = False) -> str | None:
    if not required and (value is None or value == ""):
        return None
    if type(value) is not str or not value.strip() or len(value) > max_length:
        raise FeishuDirectoryClientError(FeishuClientFailure.RESPONSE_INVALID)
    return value
