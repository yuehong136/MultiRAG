"""Private MP4 delivery with bounded storage and byte ranges, including encrypted stores."""

import asyncio
import hashlib
import logging
import re
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from uuid import uuid4

from starlette.responses import Response, StreamingResponse

from common import resources
from common.asyncio_utils import finish_owned_work
from common.video_protocol import MAX_VIDEO_BYTES, VideoError

_CHUNK = 2 * 1024 * 1024
_log = logging.getLogger(__name__)


async def require_video_storage() -> None:
    """A failed storage check must stop a new purchase before it reaches the provider."""

    def check() -> None:
        storage = resources.media_storage()
        if storage.health() is False:
            raise VideoError("video_storage_unavailable", 503)

    try:
        async with asyncio.timeout(10):
            await asyncio.to_thread(check)
    except Exception:
        raise VideoError("video_storage_unavailable", 503) from None


def namespace(scope: str, tenant_id: str, owner_id: str) -> str:
    identity = f"{scope}:{tenant_id}:{owner_id}".encode()
    return "video-" + hashlib.sha256(identity).hexdigest()[:40]


@dataclass(frozen=True, slots=True)
class VideoContent:
    bucket: str
    storage_id: str
    size: int

    def key(self, index: int) -> str:
        return f"{self.storage_id}/{index}.part"

    def _read(self, index: int) -> bytes:
        data = resources.media_storage().get_bytes(self.bucket, self.key(index))
        if not isinstance(data, bytes) or len(data) != min(self.size - index * _CHUNK, _CHUNK):
            raise VideoError("video_storage_error", 503)
        return data

    def _write(self, index: int, data: bytes) -> None:
        storage = resources.media_storage()
        key = self.key(index)
        receipt = storage.put(self.bucket, key, data)
        if receipt is False or (receipt is None and storage.get_bytes(self.bucket, key) != data):
            raise VideoError("video_storage_error", 503)

    def _remove(self, count: int) -> None:
        storage = resources.media_storage()
        for i in range(count):
            key = self.key(i)
            if storage.get_bytes(self.bucket, key) is None:
                continue
            if storage.rm(self.bucket, key) is False or storage.get_bytes(self.bucket, key) is not None:
                raise VideoError("video_storage_error", 503)

    async def remove(self) -> None:
        await finish_owned_work(asyncio.to_thread(self._remove, (self.size + _CHUNK - 1) // _CHUNK))

    async def read(self, start: int, end: int) -> AsyncIterator[bytes]:
        for index in range(start // _CHUNK, end // _CHUNK + 1):
            data = await asyncio.to_thread(self._read, index)
            offset = index * _CHUNK
            yield data[max(0, start - offset) : end - offset + 1]

    def response(self, header: str | None, *, head: bool = False, download: bool = False) -> Response:
        headers = {
            "Accept-Ranges": "bytes",
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
            "Content-Disposition": 'attachment; filename="video.mp4"' if download else 'inline; filename="video.mp4"',
        }
        try:
            start, end = _byte_range(header, self.size)
        except ValueError:
            return Response(status_code=416, headers={**headers, "Content-Range": f"bytes */{self.size}"})
        if header is not None:
            headers["Content-Range"] = f"bytes {start}-{end}/{self.size}"
        headers["Content-Length"] = str(end - start + 1)
        status = 206 if header is not None else 200
        if head:
            return Response(status_code=status, media_type="video/mp4", headers=headers)
        return StreamingResponse(self.read(start, end), status_code=status, media_type="video/mp4", headers=headers)


def _byte_range(header: str | None, size: int) -> tuple[int, int]:
    if header is None:
        return 0, size - 1
    match = re.fullmatch(r"bytes=(\d{0,20})-(\d{0,20})", header.strip(), flags=re.ASCII)
    if not match or not any(match.groups()):
        raise ValueError
    first, last = match.groups()
    start = int(first) if first else max(0, size - int(last))
    end = min(size - 1, int(last)) if first and last else size - 1
    if start > end:
        raise ValueError
    return start, end


async def transfer(bucket: str, stream: Callable[[], AsyncIterator[bytes]], *, storage_id: str | None = None) -> VideoContent:
    """A caller may reserve a fresh key durably before the first chunk is written."""
    item = VideoContent(bucket, storage_id or uuid4().hex, 0)
    pending = bytearray()
    total = count = 0
    header = bytearray()
    data = stream()
    try:
        try:
            async for block in data:
                total += len(block)
                if total > MAX_VIDEO_BYTES:
                    raise VideoError("video_too_large", 413)
                if len(header) < 12:
                    header.extend(block[: 12 - len(header)])
                if len(header) >= 12 and header[4:8] != b"ftyp":
                    raise VideoError("invalid_video", 502)
                for offset in range(0, len(block), _CHUNK):
                    pending.extend(block[offset : offset + _CHUNK])
                    if len(pending) >= _CHUNK:
                        count += 1
                        await finish_owned_work(asyncio.to_thread(item._write, count - 1, bytes(pending[:_CHUNK])))
                        del pending[:_CHUNK]
            if total < 16 or int.from_bytes(header[:4], "big") not in range(8, total + 1):
                raise VideoError("invalid_video", 502)
            if pending:
                count += 1
                await finish_owned_work(asyncio.to_thread(item._write, count - 1, bytes(pending)))
        finally:
            close = getattr(data, "aclose", None)
            if callable(close):
                await finish_owned_work(close())
        return VideoContent(bucket, item.storage_id, total)
    except BaseException:
        if count:
            try:
                await finish_owned_work(asyncio.to_thread(item._remove, count))
            except Exception as exc:
                _log.error("Unconfirmed video transfer cleanup storage_id=%s error=%s", item.storage_id, type(exc).__name__)
        raise
