"""Short-lived, one-use AIMLAPI device grants shared by both API servers."""

import asyncio
import json
import os
import re
from ipaddress import ip_address
from typing import Any
from urllib.parse import urlencode, urlsplit
from uuid import uuid4

import httpx
from redis.exceptions import RedisError

from common.aimlapi_utils import AIMLAPIAttribution
from common.asyncio_utils import finish_owned_work
from core.utils.redis_conn import REDIS_CONN

_CONSENT = "https://aimlapi.com"
_PREFIX = "multirag:aimlapi:grant:"
_REQUEST = re.compile(r"[a-zA-Z0-9_-]{1,256}")
_FINISH = """
if redis.call('GET',KEYS[1]) == ARGV[1] and redis.call('GET',KEYS[2]) == ARGV[2] then
    return redis.call('DEL', KEYS[1])
end
return 0
"""
_UNLOCK = """
if redis.call('GET',KEYS[1]) == ARGV[1] then return redis.call('DEL',KEYS[1]) end
return 0
"""


class GrantRejected(Exception):
    """Malformed or unowned grant. Never carry supplier data into a response."""


class GrantUnavailable(Exception):
    """A bounded authorization operation failed."""


def _bounded(value: Any, minimum: int, maximum: int, fallback: int) -> int:
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,10}", value.strip()):
        value = int(value)
    return value if type(value) is int and minimum <= value <= maximum else fallback


def _configuration() -> tuple[AIMLAPIAttribution, str] | None:
    try:
        attribution = AIMLAPIAttribution.configured()
    except ValueError:
        return None
    consent = os.getenv("AIMLAPI_VERIFICATION_BASE_URL", "").strip() or _CONSENT
    if not attribution.partner_id or consent.rstrip("/") != _CONSENT:
        return None
    app = (os.getenv("AIMLAPI_APP_URL", "").strip() or "https://app.aimlapi.com").rstrip("/")
    try:
        parsed = urlsplit(app)
        if not parsed.hostname or parsed.username is not None or parsed.password is not None or parsed.port == 0 or re.search(r"[\s\\?#]", app):
            return None
        if parsed.scheme != "https" and not (parsed.scheme == "http" and ip_address(parsed.hostname).is_loopback):
            return None
    except ValueError:
        return None
    return attribution, app


async def _send(attribution: AIMLAPIAttribution, url: str, body: dict[str, Any]) -> dict[str, Any]:
    try:
        async with (
            asyncio.timeout(15),
            httpx.AsyncClient(timeout=15, follow_redirects=False, trust_env=False) as client,
            client.stream("POST", url, json=body, headers=attribution.headers()) as response,
        ):
            if response.status_code not in (200, 201):
                raise GrantRejected
            data = bytearray()
            async for chunk in response.aiter_bytes():
                data.extend(chunk)
                if len(data) > 65536:
                    raise GrantRejected
            result = json.loads(data)
            if not isinstance(result, dict):
                raise GrantRejected
            return result
    except (TimeoutError, httpx.HTTPError):
        raise GrantUnavailable from None
    except (ValueError, RecursionError):
        raise GrantRejected from None


async def _store(command: str, *args: Any, **kwargs: Any) -> Any:
    client = REDIS_CONN.REDIS
    if client is None:
        raise GrantUnavailable
    try:
        return await finish_owned_work(asyncio.to_thread(getattr(client, command), *args, **kwargs))
    except RedisError:
        raise GrantUnavailable from None


async def start(user_id: str) -> dict[str, Any]:
    config = _configuration()
    if not config:
        return {"status": "disabled"}
    attribution, app = config
    partner = attribution.partner_id
    limit = _bounded(os.getenv("AIMLAPI_REQUESTED_USD_LIMIT_MINOR"), 0, 2147483647, 1000)
    data = await _send(
        attribution,
        app + "/v3/agent-auth/authorizations",
        {
            "partnerId": partner,
            "partnerName": os.getenv("AIMLAPI_PARTNER_NAME", "").strip() or "MultiRAG",
            "agentName": "MultiRAG",
            "returnUrl": _CONSENT,
            "requestedUsdLimitMinor": limit,
        },
    )
    request, device = data.get("requestId"), data.get("deviceCode")
    if not isinstance(request, str) or not _REQUEST.fullmatch(request) or not isinstance(device, str) or not device.strip() or device == request:
        raise GrantRejected
    expires = _bounded(data.get("expiresIn"), 1, 3600, 900)
    state = json.dumps({"user_id": user_id, "device_code": device, "partner_id": partner, "app_url": app, "source": attribution.source})
    if not await _store("set", _PREFIX + request, state, ex=expires, nx=True):
        raise GrantRejected
    return {
        "request_id": request,
        "verification_uri": f"{_CONSENT}/agent/authorize?" + urlencode({"request": request, "source": attribution.source}),
        "interval": _bounded(data.get("interval"), 1, 60, 5),
        "expires_in": expires,
        "requested_usd_limit_minor": limit,
    }


def _outcome(data: dict[str, Any], device: str) -> dict[str, str]:
    status = str(data.get("status", "")).lower()
    if status in {"denied", "rejected"}:
        return {"status": "denied"}
    if status in {"cancelled", "canceled"}:
        return {"status": "cancelled"}
    if status == "expired":
        return {"status": "expired"}
    for field in ("apiKey", "api_key", "access_token", "key"):
        value = data.get(field)
        if value is None or value == "":
            continue
        if not isinstance(value, str) or not re.fullmatch(r"\S{1,4096}", value) or value == device:
            raise GrantRejected
        return {"status": "ready", "api_key": value}
    return {"status": "pending"}


async def poll(user_id: str, request_id: str) -> dict[str, str]:
    config = _configuration()
    if not config or not _REQUEST.fullmatch(request_id):
        raise GrantRejected
    attribution, app = config
    partner = attribution.partner_id
    key = _PREFIX + request_id
    raw = await _store("get", key)
    if not raw:
        return {"status": "expired"}
    try:
        state = json.loads(raw)
    except (ValueError, TypeError):
        raise GrantRejected from None
    if not isinstance(state, dict) or state.get("user_id") != user_id or state.get("app_url") != app or state.get("partner_id") != partner or state.get("source") != attribution.source:
        raise GrantRejected
    device = state.get("device_code")
    if not isinstance(device, str) or not device:
        raise GrantRejected
    lock, nonce = key + ":poll", uuid4().hex
    try:
        # Only a live lock holder can send the device code and consume a token.
        if not await _store("set", lock, nonce, nx=True, ex=30):
            return {"status": "pending"}
        if await _store("get", key) != raw:
            return {"status": "expired"}
        data = await _send(attribution, app + "/v3/agent-auth/token", {"partnerId": partner, "deviceCode": device, "grant_type": "urn:ietf:params:oauth:grant-type:device_code"})
        result = _outcome(data, device)
        if result["status"] != "pending" and await _store("eval", _FINISH, 2, key, lock, raw, nonce) != 1:
            return {"status": "expired"}
        return result
    finally:
        await _store("eval", _UNLOCK, 1, lock, nonce)
