"""Picture turnover. Export rendered apertures only and conform edits against trusted media."""

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal
from zipfile import ZIP_STORED, ZipFile

from pydantic import Field, ValidationError

from api.media.studio_codec import ffmpeg, local_input, sha
from api.media.studio_protocol import FPS, MAX_ITEMS, SIZES, Cut, Exchange, Frame, Id, Source, Span, Strict, StudioError, impact, validate_sources
from api.media.studio_render import MAX_RESULT
from api.media.studio_script import TICK, Book, Camera
from api.media.studio_sound import sounds
from api.media.studio_stage import fingerprint, samples, stage

Json = dict[str, Any]


class Placement(Strict):
    id: Id
    start: Frame
    frames: Span
    in_frame: Frame


class ReturnCut(Strict):
    schema_version: Literal["studio-return/1"]
    package_id: Id
    revision_id: Id
    fps: int = Field(ge=FPS, le=FPS)
    exchange_sha256: str = Field(pattern="^[a-f0-9]{64}$")
    clips: list[Placement] = Field(min_length=1, max_length=MAX_ITEMS)


def check_map(doc: Cut, options: Exchange) -> dict[str, Camera]:
    cameras = {c.id: c for c in (doc.book or Book()).cameras}
    if not doc.clips:
        raise StudioError("empty_timeline")
    if not options.cameras.keys() <= {c.id for c in doc.clips} or not set(options.cameras.values()) <= cameras.keys():
        raise StudioError("exchange_camera")
    return cameras


def build(root: Path, package_id: str, revision: str, doc: Cut, options: Exchange, review: Path, parts: list[Path], movies: set[str], check: Callable[[], None]) -> Path:
    """Keep the private full project ZIP distinct. No originals or handles in this one."""
    cameras = check_map(doc, options)
    takes = doc.selected()
    titles = {s.id: s.title for s in doc.shots}
    width, height = SIZES[doc.format]
    rows = []
    archive = {"review.mp4": review}
    known: dict[Path, str] = {}
    start = 0
    size = review.stat().st_size
    for c, path in zip(doc.clips, parts, strict=True):
        check()
        movie = bool(c.take_id and takes[c.take_id] in movies)
        if path not in known:
            # Use the same already trimmed and framed video as the MP4 review.
            # Stills stay freely extendable without exposing pixels outside the crop.
            dest = path
            if not movie:
                dest = path.with_suffix(".png")
                ffmpeg([*local_input(path, "mov"), "-frames:v", "1", str(dest)])
            size += dest.stat().st_size
            if size > MAX_RESULT:
                raise StudioError("delivery_limit", 413)
            name = f"media/{len(known)}{dest.suffix}"
            archive[name] = dest
            known[path] = name
        rig = cameras.get(options.cameras.get(c.id, ""))
        last = c.script.lines[-1].end if c.script and c.script.lines else 0
        rows.append(
            {
                "id": c.id,
                "shot_id": c.shot_id,
                "take_id": c.take_id,
                "title": titles[c.shot_id],
                "start": start,
                "frames": c.frames,
                "in_frame": c.in_frame,
                "locked": c.locked,
                "camera": {**rig.model_dump(), "version": fingerprint(rig), "samples": samples(rig, c.frames, width / height)} if rig else None,
                "scene_id": c.script.scene_id if c.script else None,
                "minimum": max(1, (last + TICK - 1) // TICK),
                "media": known[path],
            }
        )
        start += c.frames
    sheet: Json = {
        "schema_version": "studio-exchange/1",
        "package_id": package_id,
        "revision_id": revision,
        "fps": FPS,
        "width": width,
        "height": height,
        "frames": doc.duration(),
        "mix": bool(sounds(doc)),
        "clips": rows,
    }
    usd = root / "shots.usda"
    usd.write_text(stage(sheet, cameras), encoding="utf-8")
    archive[usd.name] = usd
    sheet["checksums"] = {k: sha(v) for k, v in archive.items()}
    manifest = root / "exchange.json"
    manifest.write_text(json.dumps(sheet, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    archive[manifest.name] = manifest
    dest = root / "edit.zip"
    with ZipFile(dest, "w", compression=ZIP_STORED) as out:
        for name, member in archive.items():
            check()
            out.write(member, name)
    if dest.stat().st_size > MAX_RESULT:
        raise StudioError("delivery_limit", 413)
    return dest


def conform(doc: Cut, returned: ReturnCut, sources: dict[str, Source]) -> Cut:
    current = {clip.id: clip for clip in doc.clips}
    proposed = []
    start = 0
    selected = doc.selected()
    for edit in returned.clips:
        clip = current.pop(edit.id, None)
        if not clip:
            raise StudioError("exchange_identity")
        if edit.start != start:
            raise StudioError("exchange_gap")
        if clip.script and clip.script.lines and clip.script.lines[-1].end > edit.frames * TICK:
            raise StudioError("exchange_dialogue")
        src = sources.get(selected[clip.take_id]) if clip.take_id else None
        if src and src.kind == "video":
            if edit.in_frame < clip.in_frame or edit.in_frame + edit.frames > clip.in_frame + clip.frames:
                raise StudioError("exchange_handles")
        elif edit.in_frame:
            raise StudioError("exchange_handles")
        proposed.append({**clip.model_dump(), "frames": edit.frames, "in_frame": edit.in_frame})
        start += edit.frames
    if current:
        raise StudioError("exchange_identity")
    try:
        cut = Cut.model_validate({**doc.model_dump(), "clips": proposed})
    except ValidationError:
        raise StudioError("exchange_sequence") from None
    validate_sources(cut, sources)
    impact(doc, cut)
    return cut
