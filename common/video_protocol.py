"""Transport-neutral contract for paid, asynchronous video operations."""

from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Literal, Protocol, TypeGuard, runtime_checkable

from common import kling

VIDEO_MODELS: dict[str, tuple[str, ...]] = {
    "VolcEngine": ("doubao-seedance-2-5-260628", "doubao-seedance-2-5-flash-261115"),
    "Kling": kling.VIDEO_MODELS,
    "Google Cloud": ("gemini-omni-1.2-flash",),
}
VideoSize = Literal["854x480", "480x854", "1280x720", "720x1280", "1920x1080", "1080x1920", "3840x2160", "2160x3840"]
VIDEO_RESOLUTIONS = {"854x480": "480p", "480x854": "480p", "1280x720": "720p", "720x1280": "720p", "1920x1080": "1080p", "1080x1920": "1080p", "3840x2160": "4k", "2160x3840": "4k"}


def is_video_size(value: object) -> TypeGuard[VideoSize]:
    return isinstance(value, str) and value in VIDEO_RESOLUTIONS


def default_video_size(target: "VideoTarget") -> VideoSize:
    # The preview has no 720p tier. Start at draft resolution unless the caller selects 1080p.
    return "854x480" if (target.provider, target.model) == ("Kling", kling.PREVIEW_MODEL) else "1280x720"


def valid_video_size(target: "VideoTarget", size: str) -> bool:
    resolution = VIDEO_RESOLUTIONS.get(size)
    if (target.provider, target.model) == ("Kling", kling.PREVIEW_MODEL):
        return resolution in ("480p", "1080p")
    if (target.provider, target.model) == ("Kling", "kling-4.0"):
        return resolution in ("720p", "1080p", "4k")
    return resolution == "720p"


MAX_VIDEO_BYTES = 128 * 1024 * 1024
MAX_FRAME_BYTES = 10 * 1024 * 1024
VideoState = Literal["queued", "running", "succeeded", "failed", "expired", "cancelled"]


class VideoError(Exception):
    """A stable application code. Never include a vendor body, prompt, secret or signed URL."""

    def __init__(self, code: str, status: int = 422) -> None:
        super().__init__(code)
        self.code = code
        self.status = status


@dataclass(frozen=True, slots=True)
class VideoTarget:
    provider: str
    model: str
    key: str = field(repr=False)
    base_url: str = field(default="", repr=False)


@dataclass(frozen=True, slots=True)
class FirstFrame:
    data: bytes = field(repr=False)
    mime_type: str


@dataclass(frozen=True, slots=True)
class VideoSpec:
    prompt: str = field(repr=False)
    seconds: int = 5
    size: VideoSize = "1280x720"
    first_frame: FirstFrame | None = None
    last_frame: FirstFrame | None = None
    references: tuple[FirstFrame, ...] = ()
    resolution: Literal["480p", "720p"] = "720p"
    generate_audio: bool | None = None


@dataclass(frozen=True, slots=True)
class VideoProgress:
    operation_id: str = field(repr=False)
    state: VideoState
    # A URL or inline response stays inside the caller's async boundary.
    stream: Callable[[], AsyncIterator[bytes]] | None = field(default=None, repr=False)
    total_tokens: int | None = None
    cost_usd: Decimal | None = None
    error_code: str | None = None


@runtime_checkable
class VideoClient(Protocol):
    async def submit(self, spec: VideoSpec) -> VideoProgress: ...
    async def poll(self, operation_id: str) -> VideoProgress: ...
    async def cancel(self, operation_id: str) -> VideoProgress: ...
    async def verify(self) -> None: ...
    async def aclose(self) -> None: ...
