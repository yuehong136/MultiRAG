"""Private chunk storage shared by imports and delivery jobs. Never expose physical keys."""

import asyncio
import hashlib
import logging
from pathlib import Path
from typing import Any
from uuid import uuid4

from starlette.responses import Response

from api.media.studio_protocol import StudioError
from api.media.video_content import _CHUNK, VideoContent, namespace
from common.asyncio_utils import finish_owned_work

Blob = dict[str, Any]
_log = logging.getLogger(__name__)


def bucket(tenant_id: str, owner_id: str) -> str:
    return namespace("creative", tenant_id, owner_id)


def _ref(space: str, meta: Blob) -> VideoContent:
    return VideoContent(space, meta["key"], meta["bytes"])


def put(space: str, source: Path, mime: str, staged: list[Blob]) -> Blob:
    size = source.stat().st_size
    if not size:
        raise StudioError("invalid_media")
    meta = {"key": uuid4().hex, "mime": mime, "bytes": size}
    staged.append(meta)
    file = _ref(space, meta)
    digest = hashlib.sha256()
    with source.open("rb") as src:
        for i in range((size + _CHUNK - 1) // _CHUNK):
            data = src.read(_CHUNK)
            file._write(i, data)
            if file._read(i) != data:
                raise StudioError("storage_failed", 503)
            digest.update(data)
    meta["sha256"] = digest.hexdigest()
    return meta


async def discard(space: str, files: list[Blob]) -> None:
    for meta in files:
        try:
            await _ref(space, meta).remove()
        except Exception as e:
            _log.error("Staged media cleanup unconfirmed object=%s kind=%s", meta["key"], type(e).__name__)


def restore(space: str, meta: Blob, dest: Path) -> None:
    file = _ref(space, meta)
    check = hashlib.sha256()
    try:
        with dest.open("wb") as out:
            for i in range((file.size + _CHUNK - 1) // _CHUNK):
                data = file._read(i)
                check.update(data)
                out.write(data)
        if check.hexdigest() != meta["sha256"]:
            raise StudioError("media_offline", 409)
    except Exception:
        raise StudioError("media_offline", 409) from None


async def content(space: str, meta: Blob, header: str | None, head: bool, name: str | None = None) -> Response:
    file = _ref(space, meta)
    response = file.response(header, head=head)
    if response.status_code != 416:
        try:
            await finish_owned_work(asyncio.to_thread(file._read, 0))
        except Exception:
            raise StudioError("media_offline", 409) from None
        response.headers["Content-Type"] = meta["mime"] if name is None or meta["mime"] in ("application/zip", "video/mp4", "image/png") else "application/octet-stream"
        response.headers["Content-Disposition"] = f'attachment; filename="{name}"' if name else "inline"
        response.headers["ETag"] = '"' + meta["sha256"] + '"'
    return response
