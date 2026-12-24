"""A multipart form taken from a caller and sent on to the model's service.

OpenAI's ``images/edits`` takes the images to work from, and its
``audio/transcriptions`` the recording to transcribe, as files of a
``multipart/form-data`` body. The gateway reads such a body with Starlette's
parser, which keeps a file larger than a megabyte in a temporary file, and
sends the same parts on: their names and order, the names and types of the
files, and every field, known here or not, with the bytes the caller sent.
Only the value of ``model`` is another. Nothing is renamed, sorted or left
out, so a field the service adds later passes without a change here.

The files stay readable after they were sent, so the request can be sent
again to another deployment.
"""

import re
import uuid
from collections.abc import AsyncGenerator, AsyncIterator, Mapping, Sequence
from dataclasses import dataclass
from typing import cast

from fastapi import Request
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser

from api.model_gateway import errors

MULTIPART = "multipart/form-data"
_CHUNK_BYTES = 64 * 1024
# The fields the gateway acts on. A part that names a file, even an empty name, is a file to Starlette and a plain
# value to servers written with Go or aiohttp: under one of these names the two would read different requests.
_READ_HERE = frozenset({"model", "n", "response_format", "stream", "user"})
# How a name is written between the quotes of Content-Disposition, as browsers and httpx write it; OpenAI's SDK
# sends with httpx. Starlette's parser gives back the name these escapes were made from, except the percent
# escapes, which it leaves as they are.
_ESCAPES = {'"': "%22", "\\": "\\\\", **{chr(code): f"%{code:02X}" for code in range(0x20) if code != 0x1B}}
_ESCAPED = re.compile("|".join(re.escape(char) for char in _ESCAPES))


def _quoted(value: str) -> str:
    return _ESCAPED.sub(lambda found: _ESCAPES[found.group(0)], value)


@dataclass(frozen=True, slots=True)
class Field:
    """A part that is not a file: its bytes as they came, and the type it was sent with, if it named one."""

    data: bytes
    content_type: str | None = None


class _Parser(MultiPartParser):
    """Starlette's parser, except that a part without a file name keeps its bytes.

    Starlette decodes such a part as text. A caller may send an image that way, and bytes that are not text do
    not come out of a decoding the way they went in.
    """

    def on_part_end(self) -> None:
        part = self._current_part
        if part.file is not None:
            super().on_part_end()
            return
        content_type = next((value.decode("latin-1") for name, value in part.item_headers if name.lower() == b"content-type"), None)
        self.items.append((part.field_name, Field(bytes(part.data), content_type)))  # type: ignore[arg-type]


def _size(upload: UploadFile) -> int:
    if upload.size is not None:
        return upload.size
    end = upload.file.seek(0, 2)
    upload.file.seek(0)
    return end


async def _body(pieces: Sequence[bytes | UploadFile]) -> AsyncIterator[bytes]:
    for piece in pieces:
        if isinstance(piece, bytes):
            yield piece
            continue
        await piece.seek(0)
        while chunk := await piece.read(_CHUNK_BYTES):
            yield chunk


@dataclass(frozen=True, slots=True)
class Form:
    """The parts of a multipart body in the order they came: a field, or a file that can be read again."""

    parts: tuple[tuple[str, Field | UploadFile], ...]

    def text(self, name: str) -> str | None:
        """What the first field of that name says."""
        return next((value.data.decode("utf-8", "replace") for field, value in self.parts if field == name and isinstance(value, Field)), None)

    def files(self, *names: str) -> int:
        """How many files came under these names."""
        return sum(1 for field, value in self.parts if field in names and isinstance(value, UploadFile))

    def bytes_of(self, name: str) -> int:
        """How large the files under this name are together."""
        return sum(_size(value) for field, value in self.parts if field == name and isinstance(value, UploadFile))

    def encoded(self, replacing: Mapping[str, str]) -> tuple[str, int, AsyncIterator[bytes]]:
        """The form as a request body: its content type, its length, and its bytes, read from the files as they go out.

        ``replacing`` gives the fields of those names another value. Every call reads the files from their start.
        """
        boundary = uuid.uuid4().hex
        pieces: list[bytes | UploadFile] = []
        for name, value in self.parts:
            head = f'--{boundary}\r\nContent-Disposition: form-data; name="{_quoted(name)}"'
            if isinstance(value, UploadFile):
                head += f'; filename="{_quoted(value.filename or "")}"'
            if value.content_type:
                head += f"\r\nContent-Type: {value.content_type}"
            pieces.append(f"{head}\r\n\r\n".encode("utf-8", "surrogateescape"))
            if isinstance(value, UploadFile):
                pieces.append(value)
            else:
                pieces.append(replacing[name].encode() if name in replacing else value.data)
            pieces.append(b"\r\n")
        pieces.append(f"--{boundary}--\r\n".encode())
        length = sum(len(piece) if isinstance(piece, bytes) else _size(piece) for piece in pieces)
        return f"{MULTIPART}; boundary={boundary}", length, _body(pieces)

    async def close(self) -> None:
        """Give the temporary files back."""
        for _, value in self.parts:
            if isinstance(value, UploadFile):
                await value.close()


async def read_form(request: Request, limit: int, *, field_limit: int = 1 << 20) -> Form:
    """Read a caller's multipart body; one over ``limit`` bytes is refused, by its declared length or as it is read.

    A part that is not a file is kept in memory and may be ``field_limit`` bytes long.
    """
    if request.headers.get("content-type", "").partition(";")[0].strip().lower() != MULTIPART:
        raise errors.unsupported_media_type(MULTIPART)
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > limit:
        raise errors.request_too_large(limit)

    async def counted() -> AsyncGenerator[bytes, None]:
        received = 0
        async for chunk in request.stream():
            received += len(chunk)
            if received > limit:
                raise errors.request_too_large(limit)
            yield chunk

    try:
        # The parser closes the files it opened when reading fails, whatever the failure.
        form = await _Parser(request.headers, counted(), max_part_size=field_limit).parse()
    except MultiPartException as error:
        raise errors.invalid_request(f"The request body is not a multipart form the gateway can read: {error.message}", code="invalid_multipart") from None
    # Starlette's types say a field is text; this parser's fields are ``Field``.
    parts = Form(cast("tuple[tuple[str, Field | UploadFile], ...]", tuple(form.multi_items())))
    disguised = next((name for name, value in parts.parts if name in _READ_HERE and isinstance(value, UploadFile)), None)
    if disguised is not None:
        await parts.close()
        raise errors.invalid_request(f"Send '{disguised}' as a plain form field, without a file name.", param=disguised, code="invalid_multipart")
    return parts
