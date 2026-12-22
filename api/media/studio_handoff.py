"""Portable OTIO with local relative paths. No account ids, bucket coordinates or provider URLs."""

import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from zipfile import ZIP_STORED, ZipFile

from api.media import studio_exchange
from api.media import studio_storage as storage
from api.media.studio_board import paint
from api.media.studio_codec import sha
from api.media.studio_protocol import FPS, Cut, Exchange, StudioError
from api.media.studio_render import MAX_RESULT, render, slates
from api.media.studio_script import TICK
from api.media.studio_sequence import ranges
from api.media.studio_sound import captions, voice_track

Json = dict[str, Any]


@dataclass(frozen=True, slots=True)
class Media:
    info: Json
    files: dict[str, Json]


def selected(doc: Cut) -> set[str]:
    takes = doc.selected()
    return {takes[c.take_id] for c in doc.clips if c.take_id} | {a.asset_id for a in doc.audio} | doc.voices()


def budget(doc: Cut, kind: str, assets: dict[str, Media]) -> None:
    if not doc.duration():
        raise StudioError("empty_timeline")
    variants = ("proxy", "original") if kind == "package" else ("proxy",)
    size = sum(a.files[v]["bytes"] for a in assets.values() for v in variants)
    if size > MAX_RESULT:
        raise StudioError("delivery_limit", 413)


def edit_list(doc: Cut, title: str, paths: dict[str, str], cards: dict[str, Path], media: dict[str, Media], *, overlay: Json | None = None) -> str:
    import opentimelineio as otio

    def rt(frame: int) -> Any:
        return otio.opentime.RationalTime(frame, FPS)

    def span(start: int, duration: int) -> Any:
        return otio.opentime.TimeRange(rt(start), rt(duration))

    def ref(key: str | None, count: int, shot: str = "") -> Any:
        path = paths[key] if key else "media/" + cards[shot].name
        frames = media[key].info["properties"]["frames"] if key else count
        return otio.schema.ExternalReference(target_url=path, available_range=span(0, frames or count))

    timeline = otio.schema.Timeline(name=title, global_start_time=rt(0))
    video = otio.schema.Track(name="V1", kind=otio.schema.TrackKind.Video)
    timeline.tracks.append(video)
    shots = {s.id: s for s in doc.shots}
    takes = doc.selected()
    # Nested tracks preserve the source timing and placement identities under each scene.
    grouped = {r.index: r for r in ranges(doc).values()}
    ep_id = None
    parent = video
    for index, c in enumerate(doc.clips):
        if index in grouped:
            r = grouped[index]
            if ep_id != r.episode.id:
                ep_id = r.episode.id
                episode = otio.schema.Track(name=r.episode.title, kind=otio.schema.TrackKind.Video, metadata={"episode_id": ep_id})
                video.append(episode)
            parent = otio.schema.Track(name=r.scene.title, kind=otio.schema.TrackKind.Video, metadata={"scene_id": r.scene.id})
            episode.append(parent)
        elif not c.script or not c.script.scene_id:
            parent = video
        key = takes[c.take_id] if c.take_id else None
        parent.append(otio.schema.Clip(name=shots[c.shot_id].title, media_reference=ref(key, c.frames, c.shot_id), source_range=span(c.in_frame, c.frames), metadata={"cairvo": c.model_dump()}))
    tail = doc.duration() - sum(c.frames for c in doc.clips)
    if tail:
        video.append(otio.schema.Gap(duration=rt(tail)))
    if overlay:
        top = otio.schema.Track(name="V2", kind=otio.schema.TrackKind.Video)
        if overlay["start"]:
            top.append(otio.schema.Gap(duration=rt(overlay["start"])))
        available = span(0, overlay["frames"])
        title_ref = otio.schema.ExternalReference(target_url="Title.mov", available_range=available)
        top.append(otio.schema.Clip(name=overlay["name"], media_reference=title_ref, source_range=available, metadata={"cairvo_title": overlay}))
        timeline.tracks.append(top)
    for name in ("a1", "a2"):
        track = otio.schema.Track(name=name.upper(), kind=otio.schema.TrackKind.Audio)
        end = 0
        for a in sorted((audio for audio in doc.audio if audio.track == name), key=lambda a: a.start):
            if a.start > end:
                track.append(otio.schema.Gap(duration=rt(a.start - end)))
            track.append(otio.schema.Clip(name=media[a.asset_id].info["name"], media_reference=ref(a.asset_id, a.frames), source_range=span(a.in_frame, a.frames), metadata={"cairvo": a.model_dump()}))
            end = a.start + a.frames
        if len(track):
            timeline.tracks.append(track)
    voice_track(doc, timeline, paths, {k: a.info["properties"].get("audio_samples", a.info["properties"]["frames"] * TICK) for k, a in media.items()})
    result: str = otio.adapters.write_to_string(timeline, adapter_name="otio_json")
    decoded = otio.adapters.read_from_string(result, adapter_name="otio_json")
    if decoded.duration() != rt(doc.duration()):
        raise StudioError("frame_mismatch", 409)
    return result


_MIME = {
    "image/jpeg": "jpg",
    "image/png": "png",
    "image/webp": "webp",
    "audio/flac": "flac",
    "audio/wav": "wav",
    "audio/mpeg": "mp3",
    "audio/ogg": "ogg",
    "audio/mp4": "m4a",
    "audio/webm": "webm",
    "video/mp4": "mp4",
    "video/webm": "webm",
}


def deliver(directory: Path, space: str, kind: str, revision: str, title: str, doc: Cut, assets: dict[str, Media], check: Callable[[], None], *, exchange: tuple[str, Exchange] | None = None) -> Path:
    requested = doc.media() if kind == "package" and not exchange else selected(doc)
    media = {k: assets[k] for k in sorted(requested)}
    budget(doc, "review" if exchange else kind, media)
    files = {}
    paths = {}
    archive = {}
    for k, a in media.items():
        check()
        meta = a.files["proxy"]
        filename = k + "." + _MIME[meta["mime"]]
        files[k] = directory / filename
        storage.restore(space, meta, files[k])
        paths[k] = "media/" + filename
        archive[paths[k]] = files[k]
    cards = slates(doc, directory)
    parts: list[Path] = []
    review = render(doc, directory, files, cards, check, parts=parts if exchange else None)
    if exchange:
        return studio_exchange.build(directory, exchange[0], revision, doc, exchange[1], review, parts, {k for k, a in media.items() if a.info["kind"] == "video"}, check)
    if kind == "review":
        return review

    archive["review.mp4"] = review
    if (directory / "captions.srt").exists():
        archive["captions.srt"] = directory / "captions.srt"
        vtt = directory / "captions.vtt"
        vtt.write_text(captions(doc, web=True), encoding="utf-8")
        archive[vtt.name] = vtt
    archive.update({"media/" + v.name: v for v in cards.values()})
    originals = {}
    items = []
    for k, a in media.items():
        check()
        meta = a.files["original"]
        filename = k + "." + _MIME[meta["mime"]]
        dest = directory / ("original-" + filename)
        storage.restore(space, meta, dest)
        originals[k] = dest
        path = "originals/" + filename
        archive[path] = dest
        items.append({"id": k, "kind": a.info["kind"], "name": a.info["name"], "properties": a.info["properties"], "original": path, "proxy": paths[k]})
    if doc.board.layers:
        board = directory / "board.png"
        paint(doc.board, originals, board)
        archive[board.name] = board
    otio_path = directory / "cut.otio"
    otio_path.write_text(edit_list(doc, title, paths, cards, media), encoding="utf-8")
    archive[otio_path.name] = otio_path
    manifest = {
        "schema_version": "studio-package/1",
        "title": title,
        "revision_id": revision,
        "fps": FPS,
        "frames": doc.duration(),
        "document": doc.model_dump(),
        "assets": items,
        "checksums": {path: sha(file) for path, file in archive.items()},
    }
    check()
    if sum(f.stat().st_size for f in archive.values()) > MAX_RESULT:
        raise StudioError("delivery_limit", 413)
    package = directory / "handoff.zip"
    with ZipFile(package, "w", compression=ZIP_STORED) as out:
        out.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
        for path, file in archive.items():
            check()
            out.write(file, path)
    if package.stat().st_size > MAX_RESULT:
        raise StudioError("delivery_limit", 413)
    return package
