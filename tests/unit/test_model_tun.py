"""Only fixed catalog HTTPS destinations may use a verified local TUN mapping."""

import json
import socket
from types import SimpleNamespace
from typing import Any

import httpx
import httpx2
import pytest
import requests

from common import model_http, ssrf_guard

BASE = "https://api.openai.com/v1"
CHAT = BASE + "/chat/completions"
FAKE = "198.18.0.25"


def _dns(monkeypatch: pytest.MonkeyPatch, *answers: str) -> list[str]:
    calls: list[str] = []

    def lookup(host: str, *args: Any, **kwargs: Any) -> list[Any]:
        calls.append(host)
        return [(socket.AF_INET6 if ":" in ip else socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 0)) for ip in answers]

    monkeypatch.setattr(ssrf_guard, "_ORIGINAL_GETADDRINFO", lookup)
    return calls


@pytest.mark.parametrize("module", [httpx, httpx2])
@pytest.mark.parametrize(("provider", "base"), [("OpenAI", BASE), ("DeepSeek", "https://api.deepseek.com/v1")])
async def test_catalog_request_pins_tls_and_stream_after_one_lookup(monkeypatch: pytest.MonkeyPatch, module: Any, provider: str, base: str) -> None:
    calls = _dns(monkeypatch, FAKE, FAKE)
    probes: list[str] = []
    host = httpx.URL(base).host
    endpoint = base + "/chat/completions"

    def route(ip: str) -> bool:
        probes.append(ip)
        return ip == FAKE

    async def serve(transport: Any, request: Any) -> Any:
        assert request.url.host == FAKE and request.url.scheme == "https"
        assert request.headers["host"] == request.extensions["sni_hostname"] == host
        assert json.loads(b"".join([chunk async for chunk in request.stream])) == {"stream": True}
        return module.Response(302, headers={"location": "https://redirect.invalid/"})

    monkeypatch.setattr(model_http, "_tun_route", route)
    monkeypatch.setattr(module.AsyncHTTPTransport, "handle_async_request", serve)
    client = model_http.async_sdk_client(provider, base) if module is httpx2 else httpx.AsyncClient(transport=model_http.AsyncModelTransport(provider=provider, base_url=base))
    async with client:
        response = await client.post(endpoint, json={"stream": True})
    assert response.status_code == 302 and str(response.request.url) == endpoint
    assert calls == [host] and probes == [FAKE]


@pytest.mark.parametrize(
    ("provider", "base", "target"),
    [
        ("OpenAI", "https://proxy.example/v1", "https://proxy.example/v1/chat/completions"),
        ("OpenAI", BASE + "/proxy", CHAT),
        ("OpenAI-API-Compatible", BASE, CHAT),
        ("DeepSeek", BASE, CHAT),
        ("", "", CHAT),
        ("OpenAI", BASE, "http://api.openai.com/v1/chat/completions"),
        ("OpenAI", BASE, "https://api.openai.com:8443/v1/chat/completions"),
        ("OpenAI", BASE, "https://api.openai.com.other.example/v1/models"),
        ("OpenAI", BASE, "https://api.openai.com/v10/models"),
        ("OpenAI", BASE, "https://api.openai.com@other.example/v1/models"),
        ("OpenAI", BASE, "https://198.18.0.25/v1/models"),
    ],
)
def test_custom_target_cannot_inherit_tun_policy(monkeypatch: pytest.MonkeyPatch, provider: str, base: str, target: str) -> None:
    _dns(monkeypatch, FAKE)
    monkeypatch.setattr(model_http, "_tun_route", lambda ip: pytest.fail("non-catalog destination"))
    with model_http.sdk_client(provider, base) as client, pytest.raises(ValueError, match="not permitted"):
        client.get(target)


@pytest.mark.parametrize("answers", [(), (FAKE, "8.8.8.8"), ("8.8.8.8", FAKE), (FAKE, "127.0.0.1"), (FAKE, "169.254.169.254"), ("::ffff:198.18.0.25",), ("64:ff9b::c612:19",), ("fd00::1",)])
def test_catalog_rejects_non_public_and_mixed_answers(monkeypatch: pytest.MonkeyPatch, answers: tuple[str, ...]) -> None:
    calls = _dns(monkeypatch, *answers)
    monkeypatch.setattr(model_http, "_tun_route", lambda ip: pytest.fail("invalid DNS set"))
    with model_http.sdk_client("OpenAI", BASE) as client, pytest.raises(ValueError, match="not permitted"):
        client.get(CHAT)
    assert calls == ["api.openai.com"]


def test_all_fake_ips_need_tun_and_public_traffic_needs_no_route_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(model_http, "_tun_route", lambda ip: ip == FAKE)
    _dns(monkeypatch, FAKE, "198.18.0.26")
    with pytest.raises(ValueError, match="not permitted"):
        model_http._pinned(httpx2.Request("GET", CHAT), False, BASE)
    _dns(monkeypatch, FAKE)
    with pytest.raises(ValueError, match="not permitted"):
        model_http._pinned(httpx2.Request("GET", CHAT, headers={"Host": "other.example"}), False, BASE)
    with pytest.raises(ssrf_guard.NonPublicAddressError):
        ssrf_guard.assert_url_is_safe(CHAT)
    monkeypatch.setattr(model_http, "_tun_route", lambda ip: pytest.fail("public answer"))
    calls = _dns(monkeypatch, "8.8.8.8", "1.1.1.1")
    assert model_http._pinned(httpx2.Request("GET", CHAT), False, BASE).url.host == "8.8.8.8"
    assert calls == ["api.openai.com"]


@pytest.mark.parametrize(
    ("source", "up", "flags", "expected"),
    [
        ("198.18.0.1", True, "up,pointopoint", True),
        ("198.18.0.1", False, "pointopoint", False),
        ("198.18.0.1", True, "up,broadcast", False),
        ("10.0.0.1", True, "pointopoint", False),
        (FAKE, True, "pointopoint", False),
        ("198.18.0.2", True, "pointopoint", False),
    ],
)
def test_route_must_select_an_active_tunnel(monkeypatch: pytest.MonkeyPatch, source: str, up: bool, flags: str, expected: bool) -> None:
    from unittest.mock import MagicMock

    probe = MagicMock()
    monkeypatch.setattr(model_http.socket, "socket", probe)
    udp = probe.return_value.__enter__.return_value
    udp.getsockname.return_value = (source, 12345)
    iface = SimpleNamespace(family=socket.AF_INET, address="198.18.0.1", ptp=None)
    monkeypatch.setattr(model_http.psutil, "net_if_addrs", lambda: {"test": [iface]})
    monkeypatch.setattr(model_http.psutil, "net_if_stats", lambda: {"test": SimpleNamespace(isup=up, flags=flags)})
    assert model_http._tun_route(FAKE) is expected
    probe.assert_called_once_with(socket.AF_INET, socket.SOCK_DGRAM)
    udp.connect.assert_called_once_with((FAKE, 443))
    udp.send.assert_not_called()
    udp.sendto.assert_not_called()
    udp.connect.side_effect = OSError("no route")
    assert not model_http._tun_route(FAKE)


def test_speech_uses_scoped_pin_and_requires_tls_verification(monkeypatch: pytest.MonkeyPatch) -> None:
    _dns(monkeypatch, FAKE)
    monkeypatch.setattr(model_http, "_tun_route", lambda ip: True)
    sent: list[str] = []

    def send(session: requests.Session, request: requests.PreparedRequest, **kwargs: Any) -> requests.Response:
        assert not session.trust_env and not kwargs["allow_redirects"] and not kwargs["proxies"]
        sent.append(socket.getaddrinfo("api.openai.com", 443)[0][4][0])
        return requests.Response()

    monkeypatch.setattr(requests.Session, "send", send)
    model_http.post(BASE + "/audio/speech", provider="OpenAI", base_url=BASE)
    with pytest.raises(ValueError, match="not permitted"):
        model_http.post(BASE + "/audio/speech", provider="OpenAI", base_url=BASE, verify=False)
    assert sent == [FAKE]


@pytest.mark.parametrize("url", ["http://model.example/v1", "https://198.18.0.25/v1", "https://model.example:9443/v1", "https://name@model.example/v1"])
def test_catalog_must_name_an_https_dns_host(monkeypatch: pytest.MonkeyPatch, url: str) -> None:
    from common import app_config

    monkeypatch.setattr(app_config, "get_factory_llm_infos", lambda: [{"name": "Fixture", "url": url}])
    assert not model_http._catalog_base("Fixture", url)


def test_absent_route_information_never_authorizes_a_tunnel(monkeypatch: pytest.MonkeyPatch) -> None:
    _dns(monkeypatch, FAKE)
    monkeypatch.setattr(model_http, "_tun_route", lambda ip: False)
    with model_http.sdk_client("OpenAI", BASE) as client, pytest.raises(ValueError, match="not permitted"):
        client.get(CHAT)
