"""Feishu / Lark OAuth client for web sign-in (authorization code + PKCE).

Runs in the API process, so it must not import lark-oapi: the SDK installs a
process-global event loop and its import is slow (see
``api/channels/feishu/verify.py``). Two plain HTTPS calls answer the only
questions asked: which app-scoped account authorized us, and its display
profile. Authorization codes, verifiers and tokens never reach a log line or
an exception message.
"""

from __future__ import annotations

import base64
import hashlib
import logging
import secrets
import ssl
from dataclasses import dataclass, field
from enum import StrEnum
from functools import lru_cache
from typing import Any, Final
from urllib.parse import urlencode, urlsplit

import httpx

from api.web_login.feishu_settings import FeishuDomain, FeishuLoginSettings
from common.app_config import AppConfigError
from common.tls_trust import extended_default_context

LOGGER = logging.getLogger(__name__)

_ACCOUNTS_HOSTS: Final[dict[FeishuDomain, str]] = {
    FeishuDomain.FEISHU: "https://accounts.feishu.cn",
    FeishuDomain.LARK: "https://accounts.larksuite.com",
}
_OPEN_HOSTS: Final[dict[FeishuDomain, str]] = {
    FeishuDomain.FEISHU: "https://open.feishu.cn",
    FeishuDomain.LARK: "https://open.larksuite.com",
}
_AUTHORIZE_PATH: Final = "/open-apis/authen/v1/authorize"
_TOKEN_V3_PATH: Final = "/oauth/v3/token"
_TOKEN_V2_PATH: Final = "/open-apis/authen/v2/oauth/token"
_USER_INFO_PATH: Final = "/open-apis/authen/v1/user_info"
_TIMEOUT_SECONDS: Final = 10.0
_MAX_IDENTIFIER = 128
_MAX_NAME = 255
_MAX_AVATAR_URL = 1024

# Error codes from the official token (v2/v3) and user_info references.
_EXPIRED_CODES: Final = frozenset({20003, 20004, 20065})
_NOT_IN_SCOPE_CODES: Final = frozenset({20010})
_ACCOUNT_UNAVAILABLE_CODES: Final = frozenset({20008, 20021, 20022, 20023, 20066})
_UNAVAILABLE_CODES: Final = frozenset({20005, 20050, 20072})


class FeishuOAuthFailure(StrEnum):
    """Why an exchange failed, in terms the sign-in page can explain."""

    EXPIRED = "expired"
    NOT_IN_APP_SCOPE = "not_in_app_scope"
    ACCOUNT_UNAVAILABLE = "provider_account_unavailable"
    UNAVAILABLE = "unavailable"
    MISCONFIGURED = "misconfigured"


class FeishuOAuthError(Exception):
    """A failed exchange; carries the provider code but no request data."""

    def __init__(self, failure: FeishuOAuthFailure, *, stage: str, code: int | None = None) -> None:
        super().__init__(f"feishu {stage} failed: {failure.value}" + ("" if code is None else f" (code {code})"))
        self.failure = failure
        self.stage = stage
        self.code = code


@dataclass(frozen=True, slots=True)
class PkcePair:
    """An RFC 7636 verifier and its S256 challenge."""

    verifier: str = field(repr=False)
    challenge: str


@dataclass(frozen=True, slots=True)
class FeishuProfile:
    """The app-scoped account and its display profile."""

    open_id: str
    union_id: str | None
    tenant_key: str | None
    name: str | None
    avatar_url: str | None


def new_pkce_pair() -> PkcePair:
    """Return a fresh 86-character verifier and its S256 challenge."""

    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    return PkcePair(verifier=verifier, challenge=challenge)


def authorize_url(settings: FeishuLoginSettings, *, state: str, code_challenge: str) -> str:
    """Build the consent URL; no scope is requested beyond the basic profile."""

    query = urlencode(
        {
            "client_id": settings.app_id,
            "response_type": "code",
            "redirect_uri": settings.redirect_uri,
            "state": state,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
        }
    )
    return f"{_ACCOUNTS_HOSTS[settings.domain]}{_AUTHORIZE_PATH}?{query}"


def _failure_for(code: int | None) -> FeishuOAuthFailure:
    if code in _EXPIRED_CODES:
        return FeishuOAuthFailure.EXPIRED
    if code in _NOT_IN_SCOPE_CODES:
        return FeishuOAuthFailure.NOT_IN_APP_SCOPE
    if code in _ACCOUNT_UNAVAILABLE_CODES:
        return FeishuOAuthFailure.ACCOUNT_UNAVAILABLE
    if code in _UNAVAILABLE_CODES:
        return FeishuOAuthFailure.UNAVAILABLE
    return FeishuOAuthFailure.MISCONFIGURED


def _provider_code(payload: Any) -> int | None:
    if isinstance(payload, dict):
        code = payload.get("code")
        if isinstance(code, int) and not isinstance(code, bool):
            return code
    return None


def _bounded(value: Any, limit: int) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value if value and len(value) <= limit else None


def _avatar(value: Any) -> str | None:
    url = _bounded(value, _MAX_AVATAR_URL)
    if url is None or urlsplit(url).scheme != "https":
        return None
    return url


@lru_cache(maxsize=4)
def _tls_verify(extra_ca_bundle_file: str) -> ssl.SSLContext | bool:
    """httpx's default trust, plus the deployment's extra CA bundle if any.

    Read once per path; replacing the file takes a restart, like any other
    deployment setting. A bad bundle raises every time (errors are not cached).
    """

    if not extra_ca_bundle_file:
        return True
    return extended_default_context(extra_ca_bundle_file, label="authentication.feishu.extra_ca_bundle_file")


class FeishuOAuthClient:
    """Exchange one authorization code and read the signed-in profile."""

    def __init__(self, *, transport: httpx.AsyncBaseTransport | None = None, timeout: float = _TIMEOUT_SECONDS) -> None:
        # ``transport`` is only a test seam; ``None`` is httpx's own default.
        self._transport = transport
        self._timeout = timeout

    async def _send(self, settings: FeishuLoginSettings, stage: str, method: str, url: str, **kwargs: Any) -> httpx.Response:
        try:
            verify = _tls_verify(settings.extra_ca_bundle_file)
        except AppConfigError as error:
            # The message names the config key, never the path.
            LOGGER.warning("web_login_event=tls_ca_invalid provider=feishu stage=%s reason=%s", stage, error)
            raise FeishuOAuthError(FeishuOAuthFailure.MISCONFIGURED, stage=stage) from None
        try:
            async with httpx.AsyncClient(timeout=self._timeout, transport=self._transport, verify=verify) as client:
                return await client.request(method, url, **kwargs)
        except httpx.HTTPError as error:
            # httpx puts the request URL (and so the query) into str(error);
            # log the type only.
            LOGGER.warning("web_login_event=provider_unreachable provider=feishu stage=%s error_type=%s", stage, type(error).__name__)
            raise FeishuOAuthError(FeishuOAuthFailure.UNAVAILABLE, stage=stage) from None

    @staticmethod
    def _payload(stage: str, response: httpx.Response) -> dict[str, Any]:
        try:
            payload = response.json()
        except ValueError:
            payload = None
        code = _provider_code(payload)
        if code not in (None, 0):
            raise FeishuOAuthError(_failure_for(code), stage=stage, code=code)
        if response.status_code >= 500:
            raise FeishuOAuthError(FeishuOAuthFailure.UNAVAILABLE, stage=stage)
        if response.status_code >= 400 or not isinstance(payload, dict):
            raise FeishuOAuthError(FeishuOAuthFailure.MISCONFIGURED, stage=stage)
        return payload

    async def exchange_code(self, settings: FeishuLoginSettings, *, code: str, code_verifier: str | None) -> str:
        """Return a user access token for ``code``; the token is not kept.

        ``code_verifier`` is ``None`` for a code from ``tt.requestAccess``
        inside the Feishu client: that code came without a redirect or PKCE,
        so the body carries neither (as in Feishu's in-client guide).
        """

        body = {
            "grant_type": "authorization_code",
            "client_id": settings.app_id,
            "client_secret": settings.app_secret,
            "code": code,
        }
        if code_verifier is not None:
            body |= {"redirect_uri": settings.redirect_uri, "code_verifier": code_verifier}
        if settings.token_endpoint_version == "v2":
            # v2 accepts JSON only.
            response = await self._send(settings, "token", "POST", f"{_OPEN_HOSTS[settings.domain]}{_TOKEN_V2_PATH}", json=body)
        else:
            # v3 recommends a form body; client credentials stay in the body
            # because sending Basic auth as well is rejected (20070).
            response = await self._send(settings, "token", "POST", f"{_ACCOUNTS_HOSTS[settings.domain]}{_TOKEN_V3_PATH}", data=body)
        payload = self._payload("token", response)
        token = payload.get("access_token")
        if not isinstance(token, str) or not token:
            raise FeishuOAuthError(FeishuOAuthFailure.MISCONFIGURED, stage="token")
        return token

    async def fetch_profile(self, settings: FeishuLoginSettings, access_token: str) -> FeishuProfile:
        """Read the app-scoped open_id and display profile behind a token."""

        response = await self._send(
            settings,
            "profile",
            "GET",
            f"{_OPEN_HOSTS[settings.domain]}{_USER_INFO_PATH}",
            headers={"Authorization": f"Bearer {access_token}"},
        )
        data = self._payload("profile", response).get("data")
        if not isinstance(data, dict):
            raise FeishuOAuthError(FeishuOAuthFailure.MISCONFIGURED, stage="profile")
        open_id = _bounded(data.get("open_id"), _MAX_IDENTIFIER)
        if open_id is None:
            raise FeishuOAuthError(FeishuOAuthFailure.MISCONFIGURED, stage="profile")
        return FeishuProfile(
            open_id=open_id,
            union_id=_bounded(data.get("union_id"), _MAX_IDENTIFIER),
            tenant_key=_bounded(data.get("tenant_key"), _MAX_IDENTIFIER),
            name=_bounded(data.get("name"), _MAX_NAME) or _bounded(data.get("en_name"), _MAX_NAME),
            avatar_url=_avatar(data.get("avatar_url")) or _avatar(data.get("avatar_middle")),
        )
