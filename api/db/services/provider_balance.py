"""Read-only provider account protocols. Never expose a raw supplier response."""

import asyncio
import json
import math
import re
from typing import Any
from urllib.parse import urlsplit

import httpx

from api.db.provider_catalog import provider_transport
from common.ssrf_guard import DNSResolutionError, assert_url_is_safe
from core.llm.model_meta import MAX_BODY_BYTES, authorization, endpoint, fish_access_token

# Python factory names differ from Go driver names. Inference and account
# paths may also differ, e.g. Novita bills outside its OpenAI-compatible API.
_ENDPOINTS = {
    "GiteeAI": ("https://ai.gitee.com/v1", "tokens/packages/balance"),
    "Moonshot": ("https://api.moonshot.cn/v1", "users/me/balance"),
    "DeepSeek": ("https://api.deepseek.com", "user/balance"),
    "SILICONFLOW": ("https://api.siliconflow.cn/v1", "user/info"),
    "NovitaAI": ("https://api.novita.ai", "openapi/v1/billing/balance/detail"),
    "DeepInfra": ("https://api.deepinfra.com", "payment/checklist"),
    "OpenRouter": ("https://openrouter.ai/api/v1", "credits"),
    "Fish Audio": ("https://api.fish.audio", "wallet/self/api-credit"),
    "CometAPI": ("https://api.cometapi.com", "user/quota"),
}


class BalanceError(Exception):
    """The upstream response was unavailable or invalid."""


def supports_balance(provider: str) -> bool:
    return provider in _ENDPOINTS


def _amount(value: object, *, text: bool = False) -> float:
    if text:
        if not isinstance(value, str) or not re.fullmatch(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[Ee][+-]?[0-9]+)?", value):
            raise BalanceError
    elif type(value) not in {int, float}:
        raise BalanceError
    try:
        amount = float(str(value))
    except (ValueError, OverflowError):
        raise BalanceError from None
    if not math.isfinite(amount):
        raise BalanceError
    return amount


def _deepseek(payload: dict[str, Any]) -> dict[str, Any]:
    available, items = payload.get("is_available"), payload.get("balance_infos")
    if not isinstance(available, bool) or not isinstance(items, list) or not items:
        raise BalanceError
    infos = []
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("currency"), str) or not re.fullmatch("[A-Z]{3}", item["currency"]):
            raise BalanceError
        info = {"currency": item["currency"], "total_balance": _amount(item.get("total_balance"), text=True)}
        for field in ("granted_balance", "topped_up_balance"):
            if field in item and item[field] != "":
                info[field] = _amount(item[field], text=True)
        infos.append(info)
    return {"is_available": available, "balance": infos[0]["total_balance"], "currency": infos[0]["currency"], "balance_infos": infos}


def parse_balance(provider: str, payload: object) -> dict[str, Any]:
    if not isinstance(payload, dict) or payload.get("error") is not None or payload.get("success", True) is not True:
        raise BalanceError
    code = payload.get("code", 0)
    if type(code) is not int or code != 0:
        raise BalanceError
    data = payload.get("data")
    if provider in {"Moonshot", "SILICONFLOW", "OpenRouter"} and not isinstance(data, dict):
        raise BalanceError
    match provider:
        case "DeepSeek":
            return _deepseek(payload)
        case "GiteeAI":
            return {"balance": _amount(payload.get("balance")), "currency": "CNY"}
        case "Moonshot":
            return {"balance": _amount(data.get("available_balance")), "currency": "CNY"}
        case "SILICONFLOW":
            if "code" not in payload or payload.get("status") is not True:
                raise BalanceError
            raw = data.get("totalBalance", "")
            return {"balance": _amount(data.get("balance") if raw == "" else raw, text=True), "currency": "CNY"}
        case "NovitaAI":
            raw = payload.get("availableBalance")
            if not isinstance(raw, str) or not re.fullmatch("-?[0-9]+", raw):
                raise BalanceError
            return {"balance": _amount(raw, text=True) / 10000, "currency": "USD"}
        case "DeepInfra":
            return {"balance": _amount(payload.get("stripe_balance")), "currency": "USD"}
        case "OpenRouter":
            credits = _amount(data.get("total_credits"))
            usage = _amount(data.get("total_usage"))
            return {"balance": _amount(credits - usage), "currency": "USD", "total_credits": credits, "total_usage": usage}
        case "Fish Audio":
            return {"credit": _amount(payload.get("credit"))}
        case "CometAPI":
            quota = {"total_quota": _amount(payload.get("total_quota"))}
            for field in ("total_used_quota", "request_count"):
                if field in payload:
                    quota[field] = _amount(payload[field])
            if min(quota.values()) < 0 or not quota.get("request_count", 0.0).is_integer():
                raise BalanceError
            return quota
        case _:
            raise NotImplementedError


def _target(provider: str, key: str, base: str, region: str) -> tuple[str, dict[str, str]]:
    if not supports_balance(provider):
        raise NotImplementedError
    key, base, _ = provider_transport(provider, key, base, region, stored=True)
    default, suffix = _ENDPOINTS[provider]
    base = (base or default).rstrip("/")
    root = endpoint(base)
    parsed = urlsplit(root)
    official = {"Fish Audio": {"", "/tts", "/v1/tts"}, "OpenRouter": {"", "/api"}, "CometAPI": {""}}
    if provider in official:
        if parsed.hostname != urlsplit(default).hostname or parsed.port not in {None, 443} or parsed.path not in official[provider] or parsed.scheme != "https":
            raise ValueError("Invalid account origin")
        base = default
    if provider == "Fish Audio":
        key = fish_access_token(key)
    if provider == "CometAPI":
        base = "https://query.cometapi.com"
    if provider in {"DeepSeek", "DeepInfra", "NovitaAI"}:
        base = root.removesuffix("/openai")
    headers = authorization(key, base, openrouter=provider == "OpenRouter")
    if not headers:
        raise ValueError("Missing credential")
    return f"{base}/{suffix}", headers


async def _fetch(provider: str, url: str, headers: dict[str, str]) -> bytes:
    # Validate every resolution, then use the checked address directly. Keep
    # Host and SNI for certificate verification. No redirect or proxy fallback.
    host, address = await asyncio.to_thread(assert_url_is_safe, url, allowed_schemes={"https"})
    target = httpx.URL(url)
    headers = {**headers, "Host": target.netloc.decode("ascii"), "Accept": "application/json", "Accept-Encoding": "identity"}
    if provider == "CometAPI":
        # This fixed vendor origin only accepts query authentication. Use the
        # transport directly so an HTTP client request log cannot include it.
        target = target.copy_set_param("key", headers.pop("Authorization").removeprefix("Bearer "))
    request = httpx.Request("GET", target.copy_with(host=address), headers=headers, extensions={"sni_hostname": host, "timeout": httpx.Timeout(10).as_dict()})
    async with httpx.AsyncHTTPTransport(retries=0, trust_env=False) as transport:
        response = await transport.handle_async_request(request)
        try:
            if response.status_code != 200 or response.headers.get("content-encoding", "identity") != "identity":
                raise BalanceError
            body = bytearray()
            async for chunk in response.aiter_raw():
                if len(body) + len(chunk) > MAX_BODY_BYTES:
                    raise BalanceError
                body.extend(chunk)
            return bytes(body)
        finally:
            await response.aclose()


async def read_balance(provider: str, key: str, base: str, region: str) -> dict[str, Any]:
    url, headers = _target(provider, key, base, region)
    try:
        async with asyncio.timeout(30):
            body = await _fetch(provider, url, headers)
        return parse_balance(provider, json.loads(body))
    except (httpx.HTTPError, DNSResolutionError, TimeoutError, RecursionError, json.JSONDecodeError, UnicodeError, OSError):
        raise BalanceError from None
