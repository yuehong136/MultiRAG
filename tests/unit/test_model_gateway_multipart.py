"""A caller's multipart form as the gateway reads it and writes it again."""

import asyncio

import httpx
import pytest
from starlette.datastructures import UploadFile
from starlette.requests import Request

from api.model_gateway.errors import GatewayError
from api.model_gateway.multipart import Field, Form, read_form

# Every byte value, line ends and something that looks like a boundary: what a picture may hold.
_PICTURE = b"\x89PNG\r\n\x1a\n" + bytes(range(256)) + b"\r\n--not-a-boundary\r\n" + bytes(reversed(range(256)))
_NAMES = ["plain.png", 'quo"te.png', "back\\slash.png", "new\nline.png", "中文 图.png", "per%22cent.png", "semi;colon=.png"]


def _request(body: bytes, content_type: str, *, chunks: int = 1, declared: bool = True) -> Request:
    step = max(len(body) // chunks, 1)
    pieces = [body[index : index + step] for index in range(0, len(body), step)] or [b""]

    async def receive() -> dict:
        if not pieces:
            return {"type": "http.disconnect"}
        piece = pieces.pop(0)
        return {"type": "http.request", "body": piece, "more_body": bool(pieces)}

    headers = [(b"content-type", content_type.encode())] + ([(b"content-length", str(len(body)).encode())] if declared else [])
    return Request({"type": "http", "method": "POST", "path": "/", "headers": headers}, receive)


def _written(*, data: dict[str, str] | None = None, files: list | None = None) -> tuple[bytes, str]:
    """A form as httpx writes it, which is how OpenAI's SDK sends one."""
    request = httpx.Request("POST", "http://caller.test/", data=data, files=files)
    return request.read(), request.headers["content-type"]


async def _again(form: Form, replacing: dict[str, str]) -> tuple[str, int, bytes]:
    content_type, length, body = form.encoded(replacing)
    return content_type, length, b"".join([chunk async for chunk in body])


def _boundary(content_type: str) -> bytes:
    return content_type.partition("boundary=")[2].encode()


def test_a_form_goes_out_as_it_came_in_but_for_the_boundary_and_the_model():
    files = [("image[]", (name, _PICTURE + bytes([index]), "image/png")) for index, name in enumerate(_NAMES)]
    files.append(("mask", ("mask.png", b"MASK", None)))
    body, content_type = _written(data={"model": "public-name", "prompt": 'a 猫\r\nwith "quotes"', "stream": "true", "next_years[field]": "kept"}, files=files)

    async def run() -> tuple[Form, str, int, bytes]:
        form = await read_form(_request(body, content_type, chunks=7), 1 << 20)
        return form, *(await _again(form, {"model": "upstream-name"}))

    form, sent_type, length, sent = asyncio.run(run())

    # Names, order, file names with the characters that need escaping, content types and every byte of the files.
    assert sent == body.replace(_boundary(content_type), _boundary(sent_type)).replace(b"\r\n\r\npublic-name\r\n", b"\r\n\r\nupstream-name\r\n")
    assert length == len(sent)
    assert [name for name, _ in form.parts] == ["model", "prompt", "stream", "next_years[field]", *["image[]"] * len(_NAMES), "mask"]
    assert (form.text("model"), form.text("stream"), form.text("absent")) == ("public-name", "true", None)
    assert (form.files("image", "image[]"), form.files("mask"), form.files("markup")) == (len(_NAMES), 1, 0)


def test_a_part_without_a_file_name_keeps_its_bytes_and_its_type():
    # httpx leaves an empty file name out, as a hand-written client may: such a part is a field to the parser.
    body, content_type = _written(data={"model": "m"}, files=[("image", ("", _PICTURE, "image/png"))])

    async def run() -> tuple[Form, str, bytes]:
        form = await read_form(_request(body, content_type), 1 << 20)
        sent_type, _, sent = await _again(form, {})
        return form, sent_type, sent

    form, sent_type, sent = asyncio.run(run())

    assert form.parts[1] == ("image", Field(_PICTURE, "image/png"))
    # Decoded as text and written again, the picture would not be the picture any more.
    assert sent == body.replace(_boundary(content_type), _boundary(sent_type))
    # It is not counted as a file: the service decides what a part without a file name is.
    assert form.files("image") == 0


def test_a_file_larger_than_the_spool_is_kept_on_disk_and_can_be_sent_twice():
    large = _PICTURE * 4200  # A little over two megabytes.
    body, content_type = _written(data={"model": "m"}, files=[("image", ("large.png", large, "image/png"))])

    async def run() -> tuple[bool, bytes, bytes, bool]:
        form = await read_form(_request(body, content_type, chunks=40), 8 << 20)
        upload = form.parts[1][1]
        assert isinstance(upload, UploadFile)
        on_disk = bool(getattr(upload.file, "_rolled", False))
        first = (await _again(form, {"model": "one"}))[2]
        second = (await _again(form, {"model": "two"}))[2]
        await form.close()
        return on_disk, first, second, upload.file.closed

    on_disk, first, second, closed = asyncio.run(run())

    assert on_disk and closed
    assert first.count(large) == second.count(large) == 1
    assert (b"\r\n\r\none\r\n" in first, b"\r\n\r\ntwo\r\n" in second) == (True, True)


@pytest.mark.parametrize("declared", [True, False])
def test_a_body_over_the_limit_is_refused_by_its_length_or_as_it_is_read(declared: bool):
    body, content_type = _written(data={"model": "m"}, files=[("image", ("a.png", b"\0" * 4096, "image/png"))])

    with pytest.raises(GatewayError) as refused:
        asyncio.run(read_form(_request(body, content_type, chunks=8, declared=declared), 2048))

    assert (refused.value.status_code, refused.value.code) == (413, "request_too_large")


@pytest.mark.parametrize(
    ("content_type", "body", "status", "code"),
    [
        ("application/json", b'{"model": "m"}', 415, "unsupported_media_type"),
        ("", b"", 415, "unsupported_media_type"),
        ("multipart/form-data", b"--x\r\n", 400, "invalid_multipart"),
        ("multipart/form-data; boundary=x", b"--x\r\nContent-Disposition: form-data\r\n\r\nno name\r\n--x--\r\n", 400, "invalid_multipart"),
    ],
)
def test_a_body_that_is_not_a_readable_form_is_refused(content_type: str, body: bytes, status: int, code: str):
    with pytest.raises(GatewayError) as refused:
        asyncio.run(read_form(_request(body, content_type), 1 << 20))

    assert (refused.value.status_code, refused.value.code) == (status, code)
