"""Cairvo Studio v1. An edit addresses a use, never a mutable file or a provider URL."""

from collections import Counter
from dataclasses import dataclass
from typing import Annotated, Any, Literal, Self

from pydantic import Field, model_validator

from api.media.studio_blocking import Performance, Rehearsal
from api.media.studio_moves import Movement
from api.media.studio_script import FPS as FPS
from api.media.studio_script import MAX_FRAMES as MAX_FRAMES
from api.media.studio_script import TICK, Book, Script
from api.media.studio_script import Id as Id
from api.media.studio_script import Name as Name
from api.media.studio_script import Strict as Strict
from api.media.studio_script import StudioError as StudioError
from api.skills.usage import Hash, Pin

Key = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]{8,96}$")]
Color = Annotated[str, Field(pattern=r"^#[0-9a-fA-F]{6}$")]
Coord = Annotated[int, Field(ge=0, le=1000)]
Format = Literal["wide", "square", "tall"]
Fit = Literal["cover", "contain"]
SIZES = {"wide": (1280, 720), "square": (1080, 1080), "tall": (720, 1280)}
Frame = Annotated[int, Field(ge=0, le=MAX_FRAMES)]
Span = Annotated[int, Field(ge=1, le=MAX_FRAMES)]
MAX_ITEMS = 2048


class Pivot(Strict):
    """Fixed registration point within the unrotated tile, in thousandths. Clockwise degrees."""

    x: Coord
    y: Coord
    angle: int = Field(ge=-180, le=180)


class Layer(Strict):
    """Back to front. Coordinates are thousandths of the artboard. Font and pen sizes are pixels."""

    id: Id
    kind: Literal["image", "text", "rect", "ink"]
    asset_id: Id | None = None
    text: str = Field(default="", max_length=280, pattern=r"^[^\x00\r]*$")
    color: Color = "#ffffff"
    font: str = Field(default="", max_length=64, pattern=r"^[a-zA-Z0-9_]*$")
    size: int = Field(default=60, ge=1, le=300)
    x: int = Field(default=0, ge=-1000, le=1000)
    y: int = Field(default=0, ge=-1000, le=1000)
    width: int = Field(default=1000, ge=1, le=2000)
    height: int = Field(default=1000, ge=1, le=2000)
    fit: Fit = "contain"
    visible: bool = True
    opacity: int = Field(default=100, ge=0, le=100)
    locked: bool = False
    pivot: Pivot | None = Field(default=None, exclude_if=lambda v: v is None)
    points: list[list[Coord]] = Field(default_factory=list, max_length=800)

    @model_validator(mode="after")
    def shape(self) -> Self:
        if bool(self.asset_id) != (self.kind == "image"):
            raise ValueError("image source")
        if self.pivot is not None and self.kind != "image":
            raise ValueError("unexpected pivot")
        if self.kind == "text" and (not self.font or not self.text.strip() or self.text.count("\n") > 10):
            raise ValueError("caption")
        if self.kind == "ink":
            if len(self.points) < 2 or any(len(p) != 2 for p in self.points):
                raise ValueError("stroke")
        elif self.points:
            raise ValueError("unexpected path")
        return self


class Board(Strict):
    format: Format = "wide"
    color: Color = "#141718"
    layers: list[Layer] = Field(default_factory=list, max_length=48)


class Take(Strict):
    id: Id
    asset_id: Id


class Shot(Strict):
    id: Id
    title: Name
    scene: str = Field(default="", max_length=64, pattern=r"^[^\x00-\x1f]*$")
    note: str = Field(default="", max_length=1000, pattern=r"^[^\x00]*$")
    takes: list[Take] = Field(default_factory=list, max_length=32)


class Clip(Strict):
    id: Id
    shot_id: Id
    take_id: Id | None = None
    in_frame: Frame = 0
    frames: Span
    fit: Fit = "contain"
    locked: bool = False
    script: Script | None = Field(default=None, exclude_if=lambda v: v is None)
    performance: Performance | None = Field(default=None, exclude_if=lambda v: v is None)


class Audio(Strict):
    id: Id
    asset_id: Id
    track: Literal["a1", "a2"]
    start: Frame
    in_frame: Frame = 0
    frames: Span
    volume: int = Field(default=100, ge=0, le=200)
    locked: bool = False


class Cut(Strict):
    schema_version: Literal["studio/1"] = "studio/1"
    format: Format = "wide"
    board: Board = Field(default_factory=Board)
    shots: list[Shot] = Field(default_factory=list, max_length=MAX_ITEMS)
    clips: list[Clip] = Field(default_factory=list, max_length=MAX_ITEMS)
    audio: list[Audio] = Field(default_factory=list, max_length=512)

    motions: list[Movement] = Field(default_factory=list, max_length=32, exclude_if=lambda v: not v)
    book: Book | None = Field(default=None, exclude_if=lambda v: v is None)

    def voices(self) -> set[str]:
        return {line.voice.asset_id for c in self.clips if c.script for line in c.script.lines if line.voice}

    def surfaces(self) -> set[str]:
        return {key for c in self.clips if c.performance for key in c.performance.look.pictures()}

    def duration(self) -> int:
        return max([sum(c.frames for c in self.clips), *(a.start + a.frames for a in self.audio)])

    def media(self) -> set[str]:
        return (
            self.voices()
            | self.surfaces()
            | (self.book.pictures() if self.book else set())
            | {t.asset_id for s in self.shots for t in s.takes}
            | {c.asset_id for c in self.audio}
            | {l.asset_id for l in self.board.layers if l.asset_id}
        )

    def selected(self) -> dict[str, str]:
        return {t.id: t.asset_id for s in self.shots for t in s.takes}

    @model_validator(mode="after")
    def graph(self) -> Self:
        ids = [s.id for s in self.shots] + [a.id for a in self.audio] + [c.id for c in self.clips] + [layer.id for layer in self.board.layers]
        takes = {s.id: {t.id for t in s.takes} for s in self.shots}
        ids.extend(t.id for s in self.shots for t in s.takes)
        ids.extend(m.id for m in self.motions)
        validate_script(self, ids)
        if len(set(ids)) != len(ids) or len(ids) > 10000:
            raise ValueError("duplicate or excessive objects")
        if sum(m.size() for m in self.motions) > 6000:
            raise ValueError("Duplicate or excessive motion library")
        points = 0
        for c in self.clips:
            if c.performance:
                points += sum(len(track) for track in c.performance.tracks.values())
                points += sum(len(track) for pickup in c.performance.pickups for track in pickup.tracks.values())
                if points > 16000:
                    raise ValueError("excessive motion data")
            if c.shot_id not in takes or (c.take_id and c.take_id not in takes[c.shot_id]) or (not c.take_id and c.in_frame):
                raise ValueError("invalid clip source")
        for track in ("a1", "a2"):
            end = 0
            for a in sorted((v for v in self.audio if v.track == track), key=lambda v: v.start):
                if a.start < end:
                    raise ValueError("overlap")
                end = a.start + a.frames
        if self.duration() > MAX_FRAMES:
            raise ValueError("sequence too long")
        return self


class Create(Strict):
    title: Name
    format: Format = "wide"


class Fork(Strict):
    revision_id: Id
    title: str = Field(min_length=1, max_length=80, pattern=r"^[^\x00-\x1f]+$")


class Edit(Strict):
    label: Name
    document: Cut


class Commit(Edit):
    proof: str = Field(pattern=r"^[a-f0-9]{64}$")


class Freeze(Strict):
    revision_id: Id
    name: Name


class Windward(Strict):
    index: int = Field(ge=0, le=2)
    name: Name


class ImportSource(Strict):
    kind: Literal["gallery", "video", "artwork"]
    source_id: Id
    file_id: Id
    name: Name


class Exchange(Strict):
    cameras: dict[Id, Id] = Field(default_factory=dict, max_length=MAX_ITEMS)


class SceneTitle(Strict):
    name: str = Field(min_length=1, max_length=16, pattern=r"^[^\x00-\x1f\x7f]+$")
    caption: str = Field(min_length=1, max_length=40, pattern=r"^[^\x00-\x1f\x7f]+$")

    @model_validator(mode="after")
    def printable(self) -> Self:
        if any(not s.strip() or not s.isprintable() for s in (self.name, self.caption)):
            raise ValueError("invalid title")
        return self


class ScenePack(Strict):
    jobs: list[Id] = Field(min_length=1, max_length=8)
    title: SceneTitle | None = None

    @model_validator(mode="after")
    def unique(self) -> Self:
        if len(set(self.jobs)) != len(self.jobs):
            raise ValueError("duplicate take")
        return self


class Export(Strict):
    revision_id: Id
    kind: Literal["review", "package"]
    exchange: Exchange | None = Field(default=None, exclude_if=lambda v: v is None)

    scenes: ScenePack | None = Field(default=None, exclude_if=lambda v: v is None)

    @model_validator(mode="after")
    def package_only(self) -> Self:
        if self.scenes is not None and self.exchange is not None:
            raise ValueError("ambiguous export")
        if (self.exchange is not None or self.scenes is not None) and self.kind != "package":
            raise ValueError("not a package")
        return self


class Plan(Strict):
    revision_id: Id
    model_id: Id
    goal: str = Field(min_length=1, max_length=1800, pattern=r"^[^\x00]*$")
    clip_id: Id | None = None
    assets: list[Id] = Field(default_factory=list, max_length=24)
    language: Literal["zh", "en"]
    confirm_one_call: Literal[True]
    motion: Rehearsal | None = Field(default=None, exclude_if=lambda v: v is None)
    blender: Pin | None = Field(default=None, exclude_if=lambda v: v is None)

    asset: Hash | None = Field(default=None, exclude_if=lambda v: v is None)
    alternatives: list[Pin] = Field(default_factory=list, max_length=3, exclude_if=lambda v: not v)

    @model_validator(mode="after")
    def requires_motion(self) -> Self:
        if self.blender and (not self.motion or self.blender.provider != "assets" or not self.asset or any(item.provider != "assets" for item in self.alternatives)):
            raise ValueError("A performance needs a pinned skill and a motion scope")
        if not self.blender and (self.asset or self.alternatives or (self.motion and (self.motion.dolly or self.motion.intent))):
            raise ValueError("Unexpected performance asset")
        if self.motion and self.motion.cue and self.motion.cue.arrive is not None:
            raise ValueError("The stop belongs to the answer")
        return self


class Bake(Strict):
    revision_id: Id
    clip_id: Id
    pin: Pin
    asset: Hash
    source: Performance
    quality: Literal["review", "fine"]
    plan_id: Id | None = None
    approve: Literal[True]

    @model_validator(mode="after")
    def compatible(self) -> Self:
        if self.pin.provider != "assets":
            raise ValueError("Invalid pin")
        return self


@dataclass(frozen=True, slots=True)
class Source:
    kind: str
    frames: int
    sound: bool
    audio_samples: int | None = None


def validate_script(doc: Cut, ids: list[str]) -> None:
    book = doc.book or Book()
    scenes = {s.id: ep.id for ep in book.episodes for s in ep.scenes}
    versions = {r.id: {v.id for v in r.versions} for r in book.roles}
    ids.extend(ep.id for ep in book.episodes)
    ids.extend(s.id for ep in book.episodes for s in ep.scenes)
    ids.extend(r.id for r in book.roles)
    ids.extend(v.id for r in book.roles for v in r.versions)
    ids.extend(cam.id for cam in book.cameras)
    seen: set[str] = set()
    last: set[str] = set()
    for clip in doc.clips:
        script = clip.script
        this: set[str] = set()
        if script:
            if script.scene_id:
                if script.scene_id not in scenes:
                    raise ValueError("unknown scene")
                this = {script.scene_id, scenes[script.scene_id]}
            if any(p.version_id not in versions.get(p.role_id, set()) for p in script.pins):
                raise ValueError("invalid binding")
            if script.lines and script.lines[-1].end > clip.frames * TICK:
                raise ValueError("dialogue outside clip")
            ids.extend(line.id for line in script.lines)
        # A sequence has exactly one in and one out. No ambiguous scene edits.
        if (this - last) & seen:
            raise ValueError("discontinuous sequence")
        seen.update(this)
        last = this


def protect_looks(previous: Cut, proposal: Cut) -> None:
    """An existing pin must never silently resolve to a different spec."""
    old = {v.id: (r.id, r.kind, v) for r in (previous.book or Book()).roles for v in r.versions}
    for role in (proposal.book or Book()).roles:
        for v in role.versions:
            if v.id in old and old[v.id] != (role.id, role.kind, v):
                raise StudioError("look_changed", 409)


def validate_script_media(doc: Cut, sources: dict[str, Source]) -> None:
    if doc.book and any(sources[key].kind != "image" for key in doc.book.pictures()):
        raise StudioError("invalid_source")
    for clip in doc.clips:
        for line in clip.script.lines if clip.script else ():
            voice = line.voice
            if voice:
                src = sources[voice.asset_id]
                if not src.sound or voice.in_sample + voice.samples > (src.audio_samples if src.audio_samples is not None else src.frames * TICK):
                    raise StudioError("invalid_sound")


def validate_sources(doc: Cut, sources: dict[str, Source]) -> None:
    if not doc.media() <= sources.keys():
        raise StudioError("source_missing", 404)
    validate_script_media(doc, sources)
    selected = doc.selected()
    if (
        any(sources[k].kind != "image" for k in doc.surfaces())
        or any(sources[k].kind == "audio" for k in selected.values())
        or any(l.asset_id and sources[l.asset_id].kind != "image" for l in doc.board.layers)
    ):
        raise StudioError("invalid_source")
    for clip in doc.clips:
        if clip.take_id:
            src = sources[selected[clip.take_id]]
            if (src.kind == "image" and clip.in_frame) or (src.kind == "video" and clip.in_frame + clip.frames > src.frames):
                raise StudioError("source_too_short")
    for sound in doc.audio:
        src = sources[sound.asset_id]
        if not src.sound or sound.in_frame + sound.frames > src.frames:
            raise StudioError("invalid_sound")


def uses(doc: Cut) -> list[dict[str, Any]]:
    selected = doc.selected()
    result: list[dict[str, Any]] = []
    start = 0
    for clip in doc.clips:
        result.append(dict(track="v1", start=start, asset_id=selected[clip.take_id] if clip.take_id else None, **clip.model_dump()))
        start += clip.frames
    result.extend(a.model_dump() for a in doc.audio)
    result.extend(dict(track="board", position=i, **l.model_dump()) for i, l in enumerate(doc.board.layers))
    return result


def impact(previous: Cut, proposal: Cut) -> dict[str, Any]:
    """Compare *resolved* placements. Moving a locked shot via an earlier ripple also fails."""
    protect_looks(previous, proposal)
    old_takes = previous.selected()
    new_takes = proposal.selected()
    if any(old_takes[t] != new_takes[t] for t in old_takes.keys() & new_takes.keys()):
        raise StudioError("take_changed", 409)
    before = {u["id"]: u for u in uses(previous)}
    after = {u["id"]: u for u in uses(proposal)}
    old_titles = {s.id: s.title for s in previous.shots}
    new_titles = {s.id: s.title for s in proposal.shots}
    result = []
    counts = Counter(u["asset_id"] for u in before.values() if u.get("asset_id"))
    for key in sorted(before.keys() | after.keys()):
        a, b = before.get(key), after.get(key)
        item = a or b
        assert item is not None
        video = item["track"] == "v1"
        shape_changed = video and previous.format != proposal.format
        canvas_changed = item["track"] == "board" and previous.board.format != proposal.board.format
        slate_changed = video and not item.get("take_id") and old_titles.get(item["shot_id"]) != new_titles.get(item["shot_id"])
        if a == b and not (shape_changed or canvas_changed or slate_changed):
            continue
        lock_only = bool(a and b and dict(a, locked=b["locked"]) == b and not (shape_changed or canvas_changed or slate_changed))
        if a and a["locked"] and not lock_only:
            raise StudioError("placement_locked", 409)
        result.append(
            {
                "id": key,
                "track": item["track"],
                "change": "added" if not a else "removed" if not b else "lock" if lock_only else "changed",
                "before": a.get("asset_id") if a else None,
                "after": b.get("asset_id") if b else None,
                "uses": counts[a.get("asset_id")] if a else 0,
                "start": item.get("start"),
                "frames": item.get("frames"),
            }
        )
    from api.media.studio_sequence import changes

    return {
        **changes(previous, proposal),
        "placements": result,
        "duration": proposal.duration(),
        "previous_duration": previous.duration(),
        "board": previous.board != proposal.board,
        "shots": previous.shots != proposal.shots,
    }
