import socket
from io import BytesIO
from typing import Any
from unittest.mock import Mock, call

import pytest
from PIL import Image
from urllib3 import HTTPConnectionPool, HTTPResponse

from common import ssrf_guard
from core.app.naive import MAX_IMAGE_REDIRECTS, Markdown

PUBLIC_IP = "93.184.215.14"


@pytest.fixture
def image_transport(monkeypatch: pytest.MonkeyPatch) -> tuple[Mock, Mock]:
    def resolve(host: str, port: int | None, **kwargs: Any) -> list[tuple[int, int, int, str, tuple[str, int]]]:
        ip = "192.0.2.15" if host == "nonpublic.example" else PUBLIC_IP
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, port or 0))]

    dns = Mock(side_effect=resolve)
    transport = Mock()
    monkeypatch.setattr(ssrf_guard, "_ORIGINAL_GETADDRINFO", dns)
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:8080")
    monkeypatch.setenv("NO_PROXY", "")

    def urlopen(pool: HTTPConnectionPool, *, method: str, url: str, **kwargs: Any) -> HTTPResponse:
        assert method == "GET"
        assert kwargs["redirect"] is False and kwargs["preload_content"] is False
        assert pool.proxy is None
        resolved = socket.getaddrinfo(pool.host, pool.port)
        return transport(pool.host, url, resolved[0][4][0])

    monkeypatch.setattr(HTTPConnectionPool, "urlopen", urlopen)
    return dns, transport


def _response(status: int, headers: dict[str, str] | None = None, body: bytes = b"") -> HTTPResponse:
    response = HTTPResponse(status=status, headers=headers, body=BytesIO(body), preload_content=False)
    response.stream = Mock(wraps=response.stream)
    response.close = Mock(wraps=response.close)
    response.release_conn = Mock(wraps=response.release_conn)
    return response


def test_blocked_markdown_image_is_never_requested(image_transport: tuple[Mock, Mock]) -> None:
    dns, transport = image_transport
    url = "https://nonpublic.example/logo.png"

    images, cache = Markdown(128).load_images_from_urls([url, url])

    assert images == [] and cache == {url: None}
    dns.assert_called_once_with("nonpublic.example", None)
    transport.assert_not_called()


def test_blocked_markdown_image_redirect_is_never_requested(image_transport: tuple[Mock, Mock]) -> None:
    dns, transport = image_transport
    redirect = _response(302, {"Location": "https://nonpublic.example/logo.png"})
    transport.return_value = redirect
    url = "https://public.example/logo.png"

    images, cache = Markdown(128).load_images_from_urls([url])

    assert images == [] and cache == {url: None}
    transport.assert_called_once_with("public.example", "/logo.png", PUBLIC_IP)
    assert dns.call_args_list == [call("public.example", None), call("nonpublic.example", None)]
    redirect.close.assert_called_once_with()
    redirect.stream.assert_not_called()


def test_markdown_image_redirects_are_validated_and_decoded(image_transport: tuple[Mock, Mock]) -> None:
    dns, transport = image_transport
    first = _response(302, {"Location": "/next.png"})
    second = _response(307, {"Location": "https://public.example/final.png"})
    with BytesIO() as png, Image.new("RGBA", (1, 1), (255, 0, 0, 128)) as image:
        image.save(png, format="PNG")
        final = _response(200, {"Content-Type": "image/png"}, png.getvalue())

    def send(host: str, path: str, ip: str) -> HTTPResponse:
        if path == "/next.png":
            first.close.assert_called_once_with()
            return second
        if path == "/final.png":
            second.close.assert_called_once_with()
            return final
        return first

    transport.side_effect = send
    url = "https://bücher.example/logo.png"

    images, cache = Markdown(128).load_images_from_urls([url, url])

    assert len(images) == 2 and images[0] is images[1] is cache[url]
    assert images[0].mode == "RGB" and images[0].getpixel((0, 0)) == (255, 0, 0)
    assert transport.call_args_list == [call("xn--bcher-kva.example", "/logo.png", PUBLIC_IP), call("xn--bcher-kva.example", "/next.png", PUBLIC_IP), call("public.example", "/final.png", PUBLIC_IP)]
    assert dns.call_args_list == [call("xn--bcher-kva.example", None), call("xn--bcher-kva.example", None), call("public.example", None)]
    first.stream.assert_not_called()
    second.stream.assert_not_called()
    final.release_conn.assert_called()


def test_markdown_image_redirect_limit_releases_each_response(image_transport: tuple[Mock, Mock]) -> None:
    dns, transport = image_transport
    responses = [_response(302, {"Location": f"/image-{hop + 1}.png"}) for hop in range(MAX_IMAGE_REDIRECTS + 1)]
    transport.side_effect = responses
    url = "https://public.example/image-0.png"

    images, cache = Markdown(128).load_images_from_urls([url])

    assert images == [] and cache == {url: None}
    assert transport.call_args_list == [call("public.example", f"/image-{hop}.png", PUBLIC_IP) for hop in range(MAX_IMAGE_REDIRECTS + 1)]
    assert dns.call_args_list == [call("public.example", None)] * (MAX_IMAGE_REDIRECTS + 1)
    for response in responses:
        response.close.assert_called_once_with()
        response.stream.assert_not_called()


@pytest.mark.parametrize(("status", "content_type"), [(302, "image/png"), (200, "text/plain"), (200, "image/png")])
def test_unusable_markdown_image_releases_response(image_transport: tuple[Mock, Mock], status: int, content_type: str) -> None:
    _, transport = image_transport
    response = _response(status, {"Content-Type": content_type}, b"invalid image data")
    transport.return_value = response
    url = "https://public.example/logo.png"

    images, cache = Markdown(128).load_images_from_urls([url])

    assert images == [] and cache == {url: None}
    transport.assert_called_once()
    response.release_conn.assert_called()
    if status != 200 or content_type != "image/png":
        response.close.assert_called_once_with()
        response.stream.assert_not_called()
