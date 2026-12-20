"""Transport-neutral contract for paid, asynchronous video operations."""

from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Literal, Protocol, runtime_checkable

VIDEO_MODELS: dict[str, tuple[str, ...]] = {
    "VolcEngine": ("doubao-seedance-2-5-260628", "doubao-seedance-2-5-flash-261115"),
    "Google Cloud": ("gemini-omni-1.2-flash",),
}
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
    size: Literal["1280x720", "720x1280"] = "1280x720"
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
