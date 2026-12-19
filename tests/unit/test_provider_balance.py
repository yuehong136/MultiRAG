"""Balance protocols, credential confinement and DNS-pinned requests."""

import logging
from typing import Any

import httpx
import pytest

from api.db.services import provider_balance as service


@pytest.mark.parametrize(
    ("name", "payload", "result"),
    [
        ("GiteeAI", {"balance": 0, "code": 0}, {"currency": "CNY", "balance": 0}),
        ("Moonshot", {"data": {"available_balance": -1.5}}, {"currency": "CNY", "balance": -1.5}),
        ("NovitaAI", {"availableBalance": "12345"}, {"currency": "USD", "balance": 1.2345}),
        ("DeepInfra", {"stripe_balance": -20}, {"currency": "USD", "balance": -20}),
        ("OpenRouter", {"data": {"total_credits": 12, "total_usage": 5}}, {"currency": "USD", "total_credits": 12, "total_usage": 5, "balance": 7}),
        ("SILICONFLOW", {"code": 0, "status": True, "data": {"totalBalance": "0", "balance": "100"}}, {"currency": "CNY", "balance": 0}),
        ("SILICONFLOW", {"code": 0, "status": True, "data": {"balance": "100"}}, {"currency": "CNY", "balance": 100}),
        ("Fish Audio", {"credit": 456}, {"credit": 456}),
        ("CometAPI", {"total_quota": 8, "total_used_quota": 1, "request_count": 3}, {"total_quota": 8, "total_used_quota": 1, "request_count": 3}),
        (
            "DeepSeek",
            {"is_available": False, "balance_infos": [{"currency": "USD", "total_balance": "0", "granted_balance": "3"}, {"currency": "CNY", "total_balance": "2"}]},
            {"currency": "USD", "balance": 0, "is_available": False, "balance_infos": [{"currency": "USD", "total_balance": 0, "granted_balance": 3}, {"currency": "CNY", "total_balance": 2}]},
        ),
    ],
)
def test_account_units(name: str, payload: dict[str, Any], result: dict[str, Any]) -> None:
    assert service.supports_balance(name)
    assert service.parse_balance(name, {**payload, "debug": "private"}) == result


@pytest.mark.parametrize(
    ("name", "payload"),
    [
        ("GiteeAI", {"balance": True}),
        ("GiteeAI", {"balance": 1, "code": None}),
        ("GiteeAI", {"balance": "1"}),
        ("GiteeAI", {"balance": float("nan")}),
        ("Moonshot", {"data": {"available_balance": 1}, "error": "private"}),
        ("SILICONFLOW", {"code": 0, "status": False, "data": {"balance": "1"}}),
        ("DeepSeek", {"is_available": False, "balance_infos": []}),
        ("DeepSeek", {"is_available": True, "balance_infos": [{"currency": "private", "total_balance": "3"}]}),
        ("DeepInfra", {"stripe_balance": float("inf")}),
        ("OpenRouter", {"data": {"total_credits": 1}}),
        ("CometAPI", {"total_quota": 0, "request_count": 0.6}),
        ("Fish Audio", {"credit": None}),
        ("NovitaAI", {"availableBalance": "0.5"}),
        ("NovitaAI", {"availableBalance": "7", "code": False}),
    ],
)
def test_malformed_account(name: str, payload: dict[str, Any]) -> None:
    with pytest.raises(service.BalanceError):
        service.parse_balance(name, payload)


@pytest.mark.asyncio
async def test_balance_denies_nonpublic_endpoints_and_credential_retargeting() -> None:
    for name, base in [
        ("GiteeAI", "https://127.0.0.1"),
        ("Moonshot", "https://169.254.169.254"),
        ("DeepSeek", "https://10.0.0.1"),
        ("CometAPI", "https://wrong.invalid"),
        ("Fish Audio", "https://wrong.invalid"),
        ("OpenRouter", "https://wrong.invalid"),
    ]:
        with pytest.raises(ValueError):
            await service.read_balance(name, "private-key", base, "")
    with pytest.raises(NotImplementedError):
        await service.read_balance("OpenAI", "private-key", "", "")


@pytest.mark.asyncio
async def test_quota_uses_pinned_origin_without_request_logging(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    def resolve(url: str, **kwargs: Any) -> tuple[str, str]:
        assert url == "https://query.cometapi.com/user/quota" and kwargs["allowed_schemes"] == {"https"}
        return "query.cometapi.com", "203.0.113.42"

    async def send(self: httpx.AsyncHTTPTransport, request: httpx.Request) -> httpx.Response:
        assert request.url.host == "203.0.113.42" and request.url.params["key"] == "private-key"
        assert request.headers["Host"] == request.extensions["sni_hostname"] == "query.cometapi.com"
        assert "authorization" not in request.headers
        return httpx.Response(200, stream=httpx.ByteStream(b'{"total_quota":10,"other":"private-key"}'))

    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr(service, "assert_url_is_safe", resolve)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    assert await service.read_balance("CometAPI", "private-key", "", "") == {"total_quota": 10}
    assert "private-key" not in caplog.text
