"""Project the saved OTIO cut into USD, then verify the projections in a fresh process."""

from pathlib import Path
from typing import Any

import opentimelineio as otio
from pxr import Sdf, Usd, UsdGeom

from scene import Meta, check_clock, check_portable, clock, delta, flatten, read, require, write

SEQUENCE = "Sequence.usda"


def frames(value: Any) -> int:
    require(value.rate == 24 and value.value == int(value.value))
    return int(value.value)


def edit(data: Meta) -> list[Meta]:
    timeline = otio.adapters.read_from_file("Edit.otio")
    require(frames(timeline.duration()) == data["frames"])
    main = timeline.tracks[0]
    placements = []
    final = 0
    for i, (item, source) in enumerate(zip(main.find_clips(), data["shots"], strict=True), 1):
        tag = f"S{i:02d}"
        media = item.media_reference
        require(media.target_url == f"{tag}/Scene.mp4" and Path(media.target_url).is_file())
        require(item.metadata["cairvo"]["id"] == source["clip"] and frames(media.available_range.duration) == source["source_frames"])
        length = frames(item.trimmed_range().duration)
        offset = frames(item.trimmed_range().start_time)
        start = frames(item.transformed_time(item.trimmed_range().start_time, main))
        require(start == final and start == source["start"] and offset == source["in_frame"] and length == source["frames"])
        require(length > 0 and offset >= 0 and offset + length <= source["source_frames"])
        placements.append({"tag": tag, "first": start + 1, "last": start + length, "in": offset, "clip": source["clip"]})
        final = start + length
    require(placements and final <= data["frames"])
    for clip in timeline.find_clips():
        url = Path(clip.media_reference.target_url)
        require(not url.is_absolute() and ".." not in url.parts and url.is_file())
    if card := data.get("title"):
        layer = timeline.tracks[1]
        (glyph,) = list(layer.find_clips())
        require(glyph.media_reference.target_url == "Title.mov" and frames(glyph.duration()) == card["frames"])
        require(frames(glyph.range_in_parent().start_time) == card["start"])
    return placements


def assemble(data: Meta, placements: list[Meta]) -> None:
    stage = Usd.Stage.CreateNew(str(Path(SEQUENCE).absolute()))
    clock(stage, data["frames"])
    studio = stage.DefinePrim("/Studio", "Xform")
    stage.SetDefaultPrim(studio)
    for shot in placements:
        name = shot["tag"]
        entry = stage.DefinePrim(f"/Studio/{name}", "Xform")
        entry.SetCustomDataByKey("cairvo:clip", shot["clip"])
        offset = Sdf.LayerOffset(shot["first"] - 1 - shot["in"])
        require(entry.GetReferences().AddReference(f"./{name}/Scene.usda", "/Stage", offset))
        attr = UsdGeom.Imageable(entry).CreateVisibilityAttr()
        attr.Set(UsdGeom.Tokens.inherited if shot["first"] == 1 else UsdGeom.Tokens.invisible)
        if shot["first"] != 1:
            attr.Set(UsdGeom.Tokens.invisible, 1)
        attr.Set(UsdGeom.Tokens.inherited, shot["first"])
        attr.Set(UsdGeom.Tokens.invisible, shot["last"] + 1)
    stage.GetRootLayer().Save()


def reopen(data: Meta, placements: list[Meta]) -> None:
    check_portable(SEQUENCE, {f"{shot['tag']}/{name}": digest for shot in placements for name, digest in read(f"{shot['tag']}/Validation.json")["textures"].items()})
    stage = Usd.Stage.Open(str(Path(SEQUENCE).absolute()))
    check_clock(stage, data["frames"])
    roots = {p.GetName(): p for p in stage.GetDefaultPrim().GetChildren()}
    require(len(roots) == len(placements))
    error = 0.0
    active = []
    for shot in placements:
        tag = shot["tag"]
        root = roots[tag]
        require(root.GetCustomDataByKey("cairvo:clip") == shot["clip"])
        ref = read(f"{tag}/reference.json")["pose"]
        verify = read(f"{tag}/Validation.json")
        (camera,) = [p for p in Usd.PrimRange(root) if p.IsA(UsdGeom.Camera)]
        require(str(camera.GetPath()) == verify["camera"].replace("/Stage/", f"/Studio/{tag}/", 1))
        shot["camera"] = str(camera.GetPath())
        for frame in range(shot["first"], shot["last"] + 1):
            active.append(tag)
            pose = ref[frame - shot["first"] + shot["in"]]
            value = UsdGeom.XformCache(Usd.TimeCode(frame)).GetLocalToWorldTransform(camera)
            error = max(error, delta(flatten(value), pose["camera"]))
            require(error < 0.0002)
    for i in range(1, data["frames"] + 1):
        visible = [k for k, p in roots.items() if UsdGeom.Imageable(p).ComputeVisibility(i) != UsdGeom.Tokens.invisible]
        require(visible == active[i - 1 : i])
    write("Readback.json", {"schema": "studio-sequence/1", "fps": 24, "frames": data["frames"], "camera_error": error, "cuts": placements, "axis": "Z", "meters_per_unit": 1})


def run(step: str) -> None:
    data = read("Cut.json")
    placements = edit(data)
    if step == "assemble":
        assemble(data, placements)
    else:
        reopen(data, placements)
