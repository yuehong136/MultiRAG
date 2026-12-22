"""Private Studio render contract. Only Spec and reviewed package files enter the job."""

import hashlib
from typing import Annotated, Literal, Self

from pydantic import Field, model_validator

from api.media.studio_protocol import Format, Id, Pivot, Strict
from api.skills.usage import Hash, Pin, checksum

Profile = Literal["python", "remotion"]
Palette = Literal["brass", "jade"]
ImageId = Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")]
ToolVersion = Annotated[str, Field(pattern=r"^[A-Za-z0-9_.+~-]{1,64}$")]
ENTRY: dict[Profile, str] = {"python": "scripts/run.py", "remotion": "scripts/index.tsx"}
MEDIA: dict[Profile, str] = {"python": "image/png", "remotion": "video/mp4"}
LIMIT = 8 * 1024 * 1024
TIME_LIMIT = 150
PREVIEW_SECONDS = 300
RETENTION = 3600
MAX_REQUEST = 256 * 1024


class Toolchain(Strict):
    python: ToolVersion
    pillow: ToolVersion
    node: ToolVersion
    remotion: ToolVersion
    react: ToolVersion
    three: ToolVersion
    chromium: ToolVersion
    ffmpeg: ToolVersion
    lock: Hash


class Environment(Strict):
    protocol: Literal["studio-render/1"] = "studio-render/1"
    registry: Id
    image: ImageId
    tools: Toolchain

    def fingerprint(self) -> str:
        return checksum(self.model_dump())


class Permit(Strict):
    digest: Hash
    profile: Profile


class Provider(Strict):
    environment: Environment
    allowed: list[Permit] = Field(min_length=1, max_length=32)

    def profile(self, digest: str) -> Profile | None:
        matches = [grant.profile for grant in self.allowed if grant.digest == digest]
        return matches[0] if len(matches) == 1 else None


class Tile(Strict):
    x: int = Field(ge=-1000, le=1000)
    y: int = Field(ge=-1000, le=1000)
    width: int = Field(ge=1, le=2000)
    height: int = Field(ge=1, le=2000)
    pivot: Pivot


class Spec(Strict):
    format: Format
    palette: Palette
    focus: int = Field(ge=0, le=47)
    layers: list[Tile] = Field(min_length=1, max_length=48)

    @model_validator(mode="after")
    def focused(self) -> Self:
        if self.focus >= len(self.layers):
            raise ValueError("Missing focus")
        return self


class Case(Strict):
    application: Literal["studio"] = "studio"
    profile: Profile
    pin: Pin
    revision_id: Id
    layer_id: Id
    environment: Hash
    input_digest: Hash
    palette: Palette

    @model_validator(mode="after")
    def installed(self) -> Self:
        if self.pin.provider != "assets" or len(self.pin.version_id) != 32:
            raise ValueError("Expected a pinned asset version")
        return self


class Approval(Strict):
    scope: Hash
    run_id: Id
    case: Case
    expires: int = Field(gt=0)

    def proof(self) -> str:
        return checksum(self.model_dump())


def package_digest(profile: Profile, files: dict[str, str]) -> str:
    if set(files) != {"SKILL.md", ENTRY[profile]}:
        raise ValueError("Only the reviewed pair of files is supported")
    manifest = []
    for name in sorted(files):
        data = files[name].encode("utf-8")
        if not 0 < len(data) <= 65536 or b"\x00" in data:
            raise ValueError("Invalid source file")
        manifest.append(f"{name}\0{hashlib.sha256(data).hexdigest()}\0{len(data)}\n")
    return hashlib.sha256("".join(manifest).encode()).hexdigest()


class Launch(Strict):
    approval: Approval
    confirmation: Hash
    spec: Spec
    files: dict[str, str] = Field(min_length=2, max_length=2, repr=False)

    @model_validator(mode="after")
    def bound(self) -> Self:
        case = self.approval.case
        if self.approval.proof() != self.confirmation:
            raise ValueError("Approval changed")
        if case.input_digest != checksum(self.spec.model_dump()) or case.palette != self.spec.palette:
            raise ValueError("Input changed")
        if case.profile == "remotion" and len(self.spec.layers) != 1:
            raise ValueError("Only the chosen layer may enter this profile")
        if package_digest(case.profile, self.files) != case.pin.digest:
            raise ValueError("Package changed")
        return self


class Artifact(Strict):
    sha256: Hash
    size: int = Field(gt=0, le=LIMIT)

    @classmethod
    def of(cls, data: bytes) -> Self:
        return cls(sha256=hashlib.sha256(data).hexdigest(), size=len(data))


class ProviderError(Exception):
    """No package paths, credentials or runtime diagnostics cross this boundary."""

    def __init__(self, status: int) -> None:
        self.status = status
        super().__init__("Render provider unavailable")
