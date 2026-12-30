import asyncio
import json
import socket
from functools import partial
from io import BytesIO
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock
from urllib.parse import urlsplit

import pytest
import requests

from agent.canvas import Graph
from agent.component import invoke as module
from agent.component.invoke import Invoke, InvokeParam
from common import ssrf_guard


def _make_invoke(*, variables: list[dict[str, Any]] | None = None, variable_values: dict[str, Any] | None = None, datatype: str = "formdata") -> Invoke:
    variable_values = variable_values or {}
    canvas = MagicMock(spec=Graph)
    canvas.get_variable_value = MagicMock(side_effect=lambda key: variable_values.get(key))
    canvas.is_canceled = MagicMock(return_value=False)
    param = InvokeParam()
    param.url = "http://example.com/token"
    param.method = "post"
    param.variables = variables or []
    param.datatype = datatype
    param.delay_after_error = 0
    return Invoke(canvas, "invoke_test", param)


@pytest.fixture(autouse=True)
def _offline(monkeypatch: pytest.MonkeyPatch) -> None:
    def resolve(host: str, *_args: Any, **_kwargs: Any) -> list[Any]:
        addresses = {"example.com": "93.184.216.34", "example.test": "93.184.216.34", "xn--bcher-kva.test": "93.184.216.34", "proxy.test": "8.8.8.8"}
        address = addresses.get(host, host)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 0))]

    monkeypatch.setattr(ssrf_guard, "_ORIGINAL_GETADDRINFO", resolve)
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", lambda *_a, **_kw: pytest.fail("Unexpected HTTP request"))


def test_invoke_input_form_exposes_variable_refs() -> None:
    invoke = _make_invoke(
        variables=[
            {"key": "username", "ref": "begin@username", "value": ""},
            {"key": "login", "ref": "begin@username", "value": ""},
            {"key": "literal", "ref": "", "value": "fixed"},
        ],
    )
    invoke.get_input_elements_from_text = lambda _text: {"begin@username": {"name": "Username"}}

    assert invoke.get_input_form() == {"begin@username": {"type": "line", "name": "Username"}}


def test_invoke_uses_runtime_kwargs_for_ref_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    invoke = _make_invoke(
        variables=[
            {"key": "grant_type", "ref": "", "value": "password"},
            {"key": "username", "ref": "begin@username", "value": ""},
            {"key": "password", "ref": "begin@password", "value": ""},
        ],
    )
    mock_post = MagicMock(return_value=SimpleNamespace(text="ok"))
    monkeypatch.setattr(requests.Session, "request", mock_post)

    invoke._invoke(**{"begin@username": "admin@datav.com", "begin@password": "admin"})

    assert mock_post.call_args[1]["data"] == {
        "grant_type": "password",
        "username": "admin@datav.com",
        "password": "admin",
    }
    assert invoke._param.inputs["begin@username"]["value"] == "admin@datav.com"
    assert invoke._param.inputs["begin@password"]["value"] == "admin"
    invoke._canvas.get_variable_value.assert_not_called()


def test_invoke_falls_back_to_canvas_for_ref_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    invoke = _make_invoke(
        variables=[{"key": "username", "ref": "begin@username", "value": ""}],
        variable_values={"begin@username": "from-canvas"},
    )
    mock_post = MagicMock(return_value=SimpleNamespace(text="ok"))
    monkeypatch.setattr(requests.Session, "request", mock_post)

    invoke._invoke()

    assert mock_post.call_args[1]["data"] == {"username": "from-canvas"}
    assert invoke._param.inputs["begin@username"]["value"] == "from-canvas"


def test_invoke_falls_back_to_literal_value_for_missing_ref(monkeypatch: pytest.MonkeyPatch) -> None:
    invoke = _make_invoke(
        variables=[{"key": "content", "ref": "begin@content", "value": "fallback document"}],
    )
    mock_post = MagicMock(return_value=SimpleNamespace(text="ok"))
    monkeypatch.setattr(requests.Session, "request", mock_post)

    invoke._invoke()

    assert mock_post.call_args[1]["data"] == {"content": "fallback document"}


def test_invoke_coerces_stringified_json_arguments(monkeypatch: pytest.MonkeyPatch) -> None:
    invoke = _make_invoke(
        variables=[
            {"key": "payload", "ref": "begin@payload", "value": ""},
            {"key": "enabled", "ref": "", "value": False},
        ],
        datatype="json",
    )
    mock_post = MagicMock(return_value=SimpleNamespace(text="ok"))
    monkeypatch.setattr(requests.Session, "request", mock_post)

    invoke._invoke(**{"begin@payload": '{"items": [1, 2]}'})

    assert mock_post.call_args[1]["json"] == {
        "payload": {"items": [1, 2]},
        "enabled": False,
    }
    assert invoke._param.inputs["begin@payload"]["value"] == {"items": [1, 2]}


def test_invoke_keeps_non_json_strings_in_json_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    invoke = _make_invoke(
        variables=[{"key": "message", "ref": "", "value": "plain text"}],
        datatype="json",
    )
    mock_post = MagicMock(return_value=SimpleNamespace(text="ok"))
    monkeypatch.setattr(requests.Session, "request", mock_post)

    invoke._invoke()

    assert mock_post.call_args[1]["json"] == {"message": "plain text"}


def test_invoke_renders_templates_in_args_url_and_headers(monkeypatch: pytest.MonkeyPatch) -> None:
    invoke = _make_invoke(
        variables=[{"key": "message", "ref": "", "value": "Hello:{begin@name}"}],
    )
    invoke._param.url = "{begin@base_url}/token"
    invoke._param.headers = json.dumps(
        {
            "Authorization": "Bearer {token}",
            "X-Trace": "{begin@trace}",
        },
    )
    mock_post = MagicMock(return_value=SimpleNamespace(text="ok"))
    monkeypatch.setattr(requests.Session, "request", mock_post)

    result = invoke._invoke(
        **{
            "begin@name": "Ada",
            "begin@base_url": "https://example.test",
            "token": "secret",
            "begin@trace": "trace-1",
        },
    )

    assert result == "ok"
    assert mock_post.call_args.args == ("post",)
    assert mock_post.call_args[1] == {
        "url": "https://example.test/token",
        "headers": {"Authorization": "Bearer secret", "X-Trace": "trace-1"},
        "proxies": None,
        "timeout": 60,
        "allow_redirects": False,
        "stream": True,
        "hooks": {"response": invoke._read_response},
        "data": {"message": "Hello:Ada"},
    }
    invoke._canvas.get_variable_value.assert_not_called()


def test_invoke_materializes_streaming_ref_values(monkeypatch: pytest.MonkeyPatch) -> None:
    invoke = _make_invoke(
        variables=[{"key": "message", "ref": "begin@stream", "value": ""}],
        variable_values={"begin@stream": partial(lambda: iter(["hel", "lo"]))},
    )
    mock_post = MagicMock(return_value=SimpleNamespace(text="ok"))
    monkeypatch.setattr(requests.Session, "request", mock_post)

    invoke._invoke()

    assert mock_post.call_args[1]["data"] == {"message": "hello"}
    assert invoke._param.inputs["begin@stream"]["value"] == "hello"


@pytest.mark.parametrize(
    ("url", "proxy"),
    [
        ("http://127.0.0.1:8123/api", ""),
        ("127.0.0.1:9380", ""),
        ("http://169.254.169.254/latest/meta-data", ""),
        ("http://[::1]/", ""),
        ("http://224.0.0.1/", ""),
        ("file:///private", ""),
        ("http://[bad", ""),
        ("https://user:password@example.com/", ""),
        ("https://example.com/", "proxy.test"),
        ("https://93.184.216.34/", "127.0.0.1:8080"),
        ("https://93.184.216.34/", "https://169.254.169.254/"),
        ("https://93.184.216.34/", "http://224.0.0.1/"),
        ("https://93.184.216.34/", "socks5://proxy.test"),
    ],
)
def test_invoke_blocks_unsafe_rendered_url_or_proxy(url: str, proxy: str, caplog: pytest.LogCaptureFixture) -> None:
    invoke = _make_invoke()
    invoke._param.url = "{begin@base_url}/private?token=confidential"
    invoke._param.proxy = proxy
    invoke._param.max_retries = 2
    assert invoke._invoke(**{"begin@base_url": url}) == "Http request error: URL not valid"
    assert invoke.output("_ERROR") == "URL not valid"
    assert "confidential" not in caplog.text and "password" not in caplog.text
    assert "private" not in caplog.text


def test_invoke_proxy_cannot_override_destination_with_host_header() -> None:
    invoke = _make_invoke()
    invoke._param.url = "http://93.184.216.34/path"
    invoke._param.proxy = "proxy.test"
    invoke._param.headers = json.dumps({"hOst": "example.test"})
    assert asyncio.run(invoke.invoke_async())["_ERROR"] == "URL not valid"


def _http_response(request: requests.PreparedRequest, payload: bytes = b"ok") -> requests.Response:
    response = requests.Response()
    response.status_code = 302
    response.url = request.url
    response.headers["Location"] = "http://127.0.0.1/private"
    response.raw = BytesIO(payload)
    return response


@pytest.mark.parametrize(
    ("url", "proxy", "host", "pin"),
    [
        ("bücher.test", "", "xn--bcher-kva.test", "93.184.216.34"),
        ("https://93.184.216.34/", " proxy.test:3128 ", "proxy.test", "8.8.8.8"),
    ],
)
def test_invoke_pins_real_session_and_never_follows_redirects(monkeypatch: pytest.MonkeyPatch, url: str, proxy: str, host: str, pin: str) -> None:
    invoke = _make_invoke()
    invoke._param.method = "get"
    invoke._param.url = url
    invoke._param.proxy = proxy
    calls: list[tuple[str, Any, str]] = []
    dns: list[str] = []
    resolve = ssrf_guard._ORIGINAL_GETADDRINFO

    def lookup(name: str, *args: Any, **kwargs: Any) -> list[Any]:
        dns.append(name)
        return resolve(name, *args, **kwargs)

    def send(_adapter: Any, request: requests.PreparedRequest, **kwargs: Any) -> requests.Response:
        calls.append((urlsplit(request.url).hostname, kwargs["proxies"], socket.getaddrinfo(host, 443)[0][4][0]))
        return _http_response(request)

    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:8888")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:8888")
    monkeypatch.setattr(ssrf_guard, "_ORIGINAL_GETADDRINFO", lookup)
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    assert asyncio.run(invoke.invoke_async())["result"] == "ok"
    proxies = {"https": "http://proxy.test:3128", "http": "http://proxy.test:3128"} if proxy else {}
    assert calls == [("93.184.216.34" if proxy else host, proxies, pin)]
    assert dns.count(host) == 1


def test_invoke_rechecks_dns_on_retry_and_sanitizes_failure(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    invoke = _make_invoke()
    invoke._param.max_retries = 1
    answers = iter(["93.184.216.34", "10.0.0.2"])
    monkeypatch.setattr(ssrf_guard, "_ORIGINAL_GETADDRINFO", lambda *_a, **_kw: [(2, 1, 6, "", (next(answers), 0))])
    request = MagicMock(side_effect=requests.Timeout("https://example.com?key=confidential"))
    monkeypatch.setattr(requests.Session, "request", request)
    assert asyncio.run(invoke.invoke_async())["_ERROR"] == "URL not valid"
    request.assert_called_once()
    assert "confidential" not in caplog.text


def test_invoke_rejects_oversized_redirect_before_buffering(monkeypatch: pytest.MonkeyPatch) -> None:
    invoke = _make_invoke()
    response = _http_response(requests.Request("GET", invoke._param.url).prepare(), b"X" * (module._MAX_RESPONSE_BYTES + 1))
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", MagicMock(return_value=response))
    assert asyncio.run(invoke.invoke_async())["_ERROR"] == "Response exceeds 8 MiB"
    assert response.raw.closed
