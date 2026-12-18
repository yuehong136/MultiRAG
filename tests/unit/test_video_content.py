"""Video resources stay lazy, isolated, bounded and resumable without loading search infrastructure."""

from collections.abc import AsyncIterator
from io import BytesIO

import pytest
from PIL import Image

from api.media import video_content as files
from api.media.video_frames import video_frame
from common import resources
from common.video_protocol import VideoError


class ObjectStore:
    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], bytes] = {}
        self.ready = True

    def health(self) -> bool:
        return self.ready

    def get_bytes(self, bucket: str, key: str) -> bytes | None:
        return self.objects.get((bucket, key))

    def put(self, bucket: str, key: str, data: bytes) -> None:
        self.objects[bucket, key] = data

    def rm(self, bucket: str, key: str) -> None:
        self.objects.pop((bucket, key), None)


@pytest.fixture
def storage(monkeypatch: pytest.MonkeyPatch) -> ObjectStore:
    monkeypatch.delenv("MultiRAG_CRYPTO_ENABLED", raising=False)
    test_store = ObjectStore()
    monkeypatch.setattr(resources, "_state", {"storage": test_store})
    return test_store


def test_lightweight_storage_only_is_created_once_and_does_not_initialize_other_resources(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []

    def factory(*, require_crypto: bool) -> ObjectStore:
        calls.append(require_crypto)
        return ObjectStore()

    monkeypatch.delenv("MultiRAG_CRYPTO_ENABLED", raising=False)
    monkeypatch.setattr(resources, "_state", {})
    monkeypatch.setattr(resources, "_media_storage", None)
    monkeypatch.setattr(resources, "_create_storage", factory)
    assert resources.media_storage() is resources.media_storage()
    assert calls == [True] and not resources.is_initialized()
    with pytest.raises(resources.ResourcesNotInitialized):
        resources.doc_store()
    resources.reset_resources()
    resources.media_storage()
    assert calls == [True, True]


async def test_unavailable_or_unencrypted_configured_storage_stops_purchases(storage: ObjectStore, monkeypatch: pytest.MonkeyPatch) -> None:
    storage.ready = False
    with pytest.raises(VideoError, match="video_storage_unavailable"):
        await files.require_video_storage()
    storage.ready = True
    await files.require_video_storage()
    monkeypatch.setenv("MultiRAG_CRYPTO_ENABLED", "true")
    with pytest.raises(VideoError, match="video_storage_unavailable"):
        await files.require_video_storage()


@pytest.mark.parametrize(("value", "expected"), [(None, (0, 9)), ("bytes=0-0", (0, 0)), ("bytes=-2", (8, 9)), ("bytes=6-", (6, 9)), ("bytes=1-20", (1, 9)), ("bytes=-40", (0, 9))])
def test_ranges(value: str | None, expected: tuple[int, int]) -> None:
    assert files._byte_range(value, 10) == expected


@pytest.mark.parametrize("value", ["bytes=-0", "bytes=-", "bytes=4-2", "bytes=0-1,3-4", "units=1-2", "bytes=10-", "bytes=" + "9" * 10000 + "-"])
def test_reject_malformed_or_out_of_bounds_range(value: str) -> None:
    response = files.VideoContent("bucket", "object", 10).response(value)
    assert response.status_code == 416 and response.headers["content-range"] == "bytes */10"


def test_media_paths_are_owner_and_surface_scoped() -> None:
    buckets = {files.namespace(scope, tenant, owner) for scope in ("gateway", "platform") for tenant in ("alpha", "beta") for owner in ("first", "second")}
    assert len(buckets) == 8 and all("first" not in bucket for bucket in buckets)


async def test_transfer_checks_contents_reads_only_requested_range_and_deletes(storage: ObjectStore, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(files, "_CHUNK", 32)
    data = b"\x00\x00\x00\x18ftypisom" + b"TRAILER" * 23

    async def stream() -> AsyncIterator[bytes]:
        yield data[:5]
        yield data[5:17]
        yield data[17:]

    video = await files.transfer("private", stream)
    assert video.size == len(data) and len(storage.objects) == 6
    assert b"".join([chunk async for chunk in video.read(31, 70)]) == data[31:71]
    storage.objects["private", video.key(1)] = b"truncated"
    with pytest.raises(VideoError, match="video_storage_error"):
        _ = [chunk async for chunk in video.read(31, 70)]
    await video.remove()
    assert storage.objects == {}


async def test_reserved_prefix_can_be_reclaimed_after_an_interrupted_transfer(storage: ObjectStore, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(files, "_CHUNK", 32)
    monkeypatch.setattr(files, "MAX_VIDEO_BYTES", 128)
    data = b"\x00\x00\x00\x18ftypisom" + b"0" * 60

    async def stream() -> AsyncIterator[bytes]:
        yield data

    content = await files.transfer("private", stream, storage_id="staged")
    assert content.storage_id == "staged"
    published = await files.transfer("private", stream, storage_id="published")
    storage.objects.pop(("private", content.key(1)))
    for _ in range(2):
        await files.VideoContent("private", "staged", files.MAX_VIDEO_BYTES).remove()
    assert all(key.startswith("published/") for _, key in storage.objects)
    assert b"".join([block async for block in published.read(0, len(data) - 1)]) == data


@pytest.mark.parametrize("failure", ["empty", "invalid", "truncated", "overflow", "network"])
async def test_incomplete_or_invalid_stream_does_not_publish_or_leave_partial_objects(storage: ObjectStore, monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    monkeypatch.setattr(files, "_CHUNK", 32)
    monkeypatch.setattr(files, "MAX_VIDEO_BYTES", 128)

    async def stream() -> AsyncIterator[bytes]:
        if failure == "empty":
            return
        if failure == "invalid":
            yield b"not-video" * 20
            return
        yield b"\x00\x00\x00\x18ftypisom" + b"x" * (10 if failure == "truncated" else 64)
        if failure == "network":
            raise OSError("lost")
        if failure == "overflow":
            yield b"X" * 128

    with pytest.raises((VideoError, OSError)):
        await files.transfer("private", stream)
    assert storage.objects == {}


@pytest.mark.parametrize("format_name", ["PNG", "JPEG", "WEBP"])
def test_first_frame_is_still_and_display_oriented(format_name: str) -> None:
    source = Image.new("RGB", (20, 10))
    exif = Image.Exif()
    exif[274] = 6
    encoded = BytesIO()
    source.save(encoded, format=format_name, exif=exif)
    frame = video_frame(encoded.getvalue())
    assert frame.mime_type == "image/png"
    with Image.open(BytesIO(frame.data)) as normalized:
        assert normalized.size == (10, 20)


@pytest.mark.parametrize("bad_data", [b"", b"not an image", b"GIF89a"])
def test_invalid_first_frames_are_rejected(bad_data: bytes) -> None:
    with pytest.raises(VideoError, match="invalid_video_frame"):
        video_frame(bad_data)
