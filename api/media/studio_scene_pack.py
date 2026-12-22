"""Accept only original, integrity-checked Blender take bundles. All paths are generated here."""

import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from zipfile import ZIP_STORED, ZipFile

from api.media import studio_codec as codec
from api.media import studio_handoff as handoff
from api.media import studio_render as render
from api.media import studio_storage as storage
from api.media import studio_title
from api.media.studio_protocol import FPS, Cut, ScenePack, StudioError

Json = dict[str, Any]
Check = Callable[[], None]
BASE = {"Scene.blend", "Scene.mp4", "Scene.glb", "Camera.jpg", "performance.json"}
SCENE = BASE | {"Shot.usdc", "Scene.usda", "Validation.json"}


@dataclass(frozen=True, slots=True)
class Take:
    job: str
    clip: str
    asset: str
    source: Json
    movie: str
    archive: Json
    provenance: Json
    steps: Json
    revision: str


def write(file: Path, body: Json) -> None:
    file.write_text(json.dumps(body, allow_nan=False, sort_keys=True, indent=2, ensure_ascii=False), encoding="utf-8")


def check_file(item: Path, limit: int) -> None:
    if item.is_symlink() or not item.is_file() or not 0 < item.stat().st_size <= limit:
        raise StudioError("invalid_scene_bundle", 409)


def restore(root: Path, space: str, take: Take, layout: str) -> None:
    root.mkdir(mode=0o700)
    original = root / "received.zip"
    storage.restore(space, take.archive, original)
    # No extractall, paths, links, archives supplied by the caller, or deflate.
    with ZipFile(original) as z:
        if len(z.infolist()) != len(BASE) or set(z.namelist()) != BASE:
            raise StudioError("invalid_scene_bundle", 409)
        for info in z.infolist():
            limit = 1 << 20 if info.filename == "performance.json" else codec.MAX_UPLOAD
            if info.compress_type != ZIP_STORED or not 0 < info.file_size <= limit or info.compress_size != info.file_size:
                raise StudioError("invalid_scene_bundle", 409)
            with z.open(info) as source, (root / info.filename).open("xb") as dest:
                while block := source.read(1048576):
                    dest.write(block)
    original.unlink()
    meta = json.loads((root / "performance.json").read_bytes())
    checksums = {n: codec.sha(root / n) for n in BASE - {"performance.json"}}
    if not (
        meta["schema_version"] == "studio-performance/1"
        and meta["job"] == take.job
        and meta["clip"] == take.clip
        and meta["revision"] == take.revision
        and meta["source"] == take.source
        and meta["format"] == layout
        and meta["mcp"] == take.provenance
        and meta["steps"] == take.steps
        and meta["frames"] == take.source["frames"]
        and meta["fps"] == FPS
        and checksums == meta["checksums"]
        and checksums["Scene.mp4"] == take.movie
        and checksums["Scene.blend"] == take.steps["animate_scene"]["digest"]
        and checksums["Scene.glb"] == take.steps["export_scene"]["digest"]
    ):
        raise StudioError("invalid_scene_bundle", 409)


def picture(root: Path, doc: Cut, files: dict[str, Path], check: Check) -> Path:
    take = doc.selected()
    clips = [files[take[c.take_id]] for c in doc.clips if c.take_id]
    sizes = set()
    whole = True
    for clip, path in zip(doc.clips, clips, strict=True):
        check()
        stream = codec.probe(path, "mov")["streams"][0]
        sizes.add((stream["width"], stream["height"]))
        whole = whole and clip.in_frame == 0 and int(stream["nb_frames"]) == clip.frames and stream["avg_frame_rate"] == f"{FPS}/1"
    if not whole or len(sizes) != 1 or doc.duration() != sum(c.frames for c in doc.clips):
        return render.visuals(doc, root, files, {}, check)
    # Avoid recompressing each direct cut in a native-resolution sequence.
    target = root / "Picture.mp4"
    listing = root / "Parts.txt"
    listing.write_text("".join(f"file {path.relative_to(root).as_posix()}\n" for path in clips), encoding="ascii")
    codec.ffmpeg(["-safe", "1", *codec.local_input(listing, "concat"), "-map", "0:v", "-c:v", "copy", "-movflags", "+faststart", str(target)])
    return target


def prepare(root: Path, space: str, doc: Cut, name: str, rev: str, request: ScenePack, takes: list[Take], media: dict[str, handoff.Media], check: Check) -> set[str]:
    files = {}
    shots = []
    start = 0
    names = {"Cut.json", "Edit.otio", "Film.mp4", "Sequence.usda", "Readback.json"}
    for i, (take, clip) in enumerate(zip(takes, doc.clips, strict=True), 1):
        folder = f"S{i:02d}"
        names.update(f"{folder}/{key}" for key in SCENE)
        playback = json.loads((root / folder / "Validation.json").read_bytes())["projection"]["file"]
        if playback == "Playback.glb":
            names.add(f"{folder}/Playback.glb")
        elif playback != "Scene.glb":
            raise StudioError("invalid_scene_bundle", 409)
        files[take.asset] = root / folder / "Scene.mp4"
        shots.append(
            {
                "job": take.job,
                "playback": playback,
                "clip": clip.id,
                "folder": folder,
                "start": start,
                "in_frame": clip.in_frame,
                "frames": clip.frames,
                "source_frames": take.source["frames"],
                "archive_sha256": take.archive["sha256"],
            }
        )
        start += clip.frames
    for index, asset in enumerate(sorted(media.keys() - files.keys()), 1):
        check()
        item = media[asset]
        if item.info["kind"] != "audio":
            raise StudioError("invalid_scene_bundle", 409)
        file = f"Sound{index:02d}.m4a"
        files[asset] = root / file
        storage.restore(space, item.files["proxy"], files[asset])
        names.add(file)
    silent = picture(root, doc, files, check)
    card = None
    if request.title:
        check()
        silent, card = studio_title.composite(root, silent, doc.duration(), min(78, doc.clips[-1].frames), request.title)
        names.update({"Title.png", "Title.mov"})
    render.finish_audio(doc, root, files, check, silent).replace(root / "Film.mp4")
    if (root / "captions.srt").exists():
        names.add("captions.srt")
    paths = {k: path.relative_to(root).as_posix() for k, path in files.items()}
    edit = handoff.edit_list(doc, name, paths, {}, media, overlay=card)
    (root / "Edit.otio").write_text(edit, encoding="utf8")
    write(root / "Cut.json", {"schema": "studio-scene-pack/1", "revision": rev, "fps": FPS, "frames": doc.duration(), "shots": shots, "title": card})
    return names


def check_binding(take: Take, evidence: Json) -> Json:
    """Expose only aggregate observations for this clip in this completed cut."""
    original = take.steps["build_character"]["receipt"]
    skin = evidence["binding"]
    if not (
        evidence["frames"] == take.source["frames"]
        and evidence["parts"] == skin["parts"] == sum(original["parts"].values())
        and evidence["bones"] == skin["bones"] == original["bones"]
        and evidence["vertices"] == skin["vertices"] == original["vertices"]
        and 0 < skin["scanned"] <= skin["vertices"]
        and 1 <= skin["max_influences"] <= 4
        and 0 <= skin["weight_error"] < 1e-4
        and 0 <= evidence["weight_error"] < 1e-4
    ):
        raise StudioError("invalid_scene_bundle", 409)
    return {
        "clip": take.clip,
        "bones": skin["bones"],
        "parts": skin["parts"],
        "vertices": skin["vertices"],
        "scanned": skin["scanned"],
        "max_influences": skin["max_influences"],
        "weight_error": max(skin["weight_error"], evidence["weight_error"]),
        "source_frames": evidence["frames"],
    }


def finalize(root: Path, space: str, allowed: set[str], pending: list[Json], check: Check, stats: Json) -> Json:
    total = 0
    stamps = {}
    for key in sorted(allowed):
        check()
        source = root / key
        if not source.resolve().is_relative_to(root.resolve()) or source.parent.is_symlink():
            raise StudioError("invalid_scene_bundle", 409)
        check_file(source, render.MAX_RESULT)
        total += source.stat().st_size
        if total > render.MAX_RESULT:
            raise StudioError("delivery_limit", 413)
        stamps[key] = codec.sha(source)
    movie = root / "Film.mp4"
    details = codec.probe(movie, "mov")["streams"][0]
    if int(details["nb_frames"]) != stats["frames"] or details["avg_frame_rate"] != f"{FPS}/1":
        raise StudioError("frame_mismatch", 409)
    write(root / "Checksums.json", stamps)
    bundle = root / "Studio.zip"
    with ZipFile(bundle, "x", compression=ZIP_STORED) as z:
        for key in sorted(allowed | {"Checksums.json"}):
            check()
            z.write(root / key, key)
    check()
    return {
        "file": storage.put(space, bundle, "application/zip", pending),
        "movie": storage.put(space, movie, "video/mp4", pending),
        "scenes": {**stats, "movie_sha256": stamps["Film.mp4"], "width": details["width"], "height": details["height"]},
    }
