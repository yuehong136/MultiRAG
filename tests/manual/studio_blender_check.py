"""Offline DCC check for the trusted, synthetic test_handoff_media fixture.

See docs/creative-studio/P4.md for the command. Run in a separate Python
environment with bpy and usd-core, never in the API process. Use only the
locally generated fixture. The checks exercise real codecs and file IO.
"""

import argparse
import hashlib
import json
import runpy
import shutil
import subprocess
import sys
from importlib import import_module
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

ADAPTER = Path(__file__).resolve().parents[2] / "api" / "media" / "studio_blender.py"


def _check_framing(bpy: Any, root: Path, sheet: dict[str, Any]) -> None:
    usd = import_module("pxr.Usd")
    geom = import_module("pxr.UsdGeom")
    stage = usd.Stage.Open(str(root / "shots.usda"))
    scene = bpy.data.scenes["Cairvo · Framing"]
    bpy.context.window.scene = scene
    assert stage.GetTimeCodesPerSecond() == stage.GetFramesPerSecond() == scene.render.fps == 24
    assert stage.GetStartTimeCode() == scene.frame_start - 1 == 0
    assert stage.GetEndTimeCode() == scene.frame_end - 1 == 42
    assert stage.GetDefaultPrim().GetAttribute("cairvo:revisionId").Get() == scene["cairvo_revision_id"] == sheet["revision_id"]
    assert len(stage.GetDefaultPrim().GetChildren()) == len(sheet["clips"]) == 2
    assert [m.frame for m in scene.timeline_markers] == [1, 23]

    for i, clip in enumerate(sheet["clips"], 1):
        start, end = clip["start"], clip["start"] + clip["frames"]
        prim = stage.GetPrimAtPath("/Cairvo/Placement_" + clip["id"])
        cut = json.loads(scene[f"cairvo_cut_{i:04}"])
        assert cut == {k: clip[k] for k in ("id", "shot_id", "start", "frames")}
        for key, expected in (("shotId", clip["shot_id"]), ("clipId", clip["id"]), ("start", start), ("endExclusive", end), ("inFrame", clip["in_frame"])):
            assert prim.GetAttribute("cairvo:" + key).Get() == expected
        assert prim.GetAttribute("visibility").Get(start) == "inherited"
        assert prim.GetAttribute("visibility").Get(end) == "invisible"
        if start:
            assert prim.GetAttribute("visibility").Get(start - 1) == "invisible"
        cam = prim.GetChild("Reference")
        spec = clip["camera"]
        if not spec:
            assert not cam and i == 2
            continue
        assert i == 1 and cam.IsA(geom.Camera)
        digest = hashlib.sha256(json.dumps(spec["keys"], sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        obj = scene.camera
        assert obj["cairvo_clip"] == clip["id"] and obj.data.type == "ORTHO"
        assert cam.GetAttribute("cairvo:version").Get() == obj.data["cairvo_version"] == spec["version"] == digest
        assert cam.GetAttribute("cairvo:cameraId").Get() == obj.data["cairvo_id"] == spec["id"]
        assert cam.GetAttribute("projection").Get() == "orthographic"
        assert cam.GetAttribute("verticalAperture").GetTimeSamples() == list(range(start, end))
        assert len(spec["samples"]) == end - start == 22
        for frame, (x, y, height) in enumerate(spec["samples"], start):
            scene.frame_set(frame + 1)
            tx, ty, z = cam.GetAttribute("xformOp:translate").Get(frame)
            h = cam.GetAttribute("verticalAperture").Get(frame) / 10
            w = cam.GetAttribute("horizontalAperture").Get(frame) / 10
            assert abs(h - height / 1e6) < 1e-6 and abs(w / h - 16 / 9) < 1e-6
            assert abs(obj.data.ortho_scale - w) < 2e-6 and z == 1
            for native, usd_value, sample in zip(obj.location[:2], (tx, ty), (x, y), strict=True):
                assert abs(native - usd_value) < 1e-6 and abs(native - sample / 1e6) < 1e-6
    print("OpenUSD", usd.GetVersion(), "and Blender", bpy.app.version_string, "agree on shots, ranges and all 22 camera samples")


def _edit(root: Path, sheet: dict[str, Any]) -> Path:
    bpy = import_module("bpy")
    read_edits = runpy.run_path(str(ADAPTER))["read_edits"]
    assert "FINISHED" in bpy.ops.wm.open_mainfile(filepath=str(root / "Cairvo.blend"), load_ui=True, use_scripts=False)
    picture = bpy.context.scene
    _check_framing(bpy, root, sheet)
    bpy.context.window.scene = picture
    before = read_edits(bpy, picture)
    assert [(c["start"], c["frames"], c["in_frame"]) for c in before["clips"]] == [(0, 22, 8), (22, 14, 0)]
    strips = {s.type: s for s in picture.sequence_editor.strips}
    movie, still, audio = strips["MOVIE"], strips["IMAGE"], strips["SOUND"]
    assert audio.lock and audio.left_handle == 1 and audio.right_handle == 44 and audio.sound.filepath == "//review.mp4"
    assert movie.filepath.startswith("//media/") and still.directory.startswith("//media/")

    def refused(reason: str) -> None:
        try:
            read_edits(bpy, picture)
        except ValueError as error:
            assert reason in str(error)
        else:
            raise AssertionError("Unsupported change was accepted")

    movie.right_handle = 20
    refused("gaps")
    still.left_handle = 20
    still.transform.scale_x = 1.25
    refused("picture properties")
    still.transform.scale_x = 1.0
    dest = root / "Edited.blend"
    assert "FINISHED" in bpy.ops.wm.save_as_mainfile(filepath=str(dest), relative_remap=True)
    return dest


def _operators(package: Path, base: Path, sheet: dict[str, Any]) -> None:
    """Exercise the actual File menu handlers without launching the GUI."""
    bpy = import_module("bpy")
    adapter = runpy.run_path(str(ADAPTER))
    adapter["register"]()
    adapter["register"]()  # Re-running the script in the Text Editor is safe.
    bpy.ops.wm.read_factory_settings(use_empty=True)
    original = bpy.context.scene
    original["existing_work"] = "keep"
    archive = base / "cut.zip"
    shutil.copyfile(package, archive)
    assert bpy.ops.cairvo.import_cut(filepath=str(archive)) == {"FINISHED"}
    assert original.get("existing_work") == "keep"
    assert bpy.context.scene.name == "Cairvo · Picture"
    assert any(area.type == "SEQUENCE_EDITOR" for area in bpy.context.screen.areas)
    returned = base / "unedited.json"
    assert bpy.ops.cairvo.return_cut(filepath=str(returned)) == {"FINISHED"}
    data = json.loads(returned.read_bytes())
    assert data["package_id"] == sheet["package_id"] and data["revision_id"] == sheet["revision_id"]
    assert data["clips"] == [{k: clip[k] for k in ("id", "start", "frames", "in_frame")} for clip in sheet["clips"]]
    print("File > Import and Export operators left the existing scene intact")


def check(package: Path, base: Path) -> None:
    root = base / "imported"
    subprocess.run([sys.executable, str(ADAPTER), "prepare", str(package), str(root)], check=True)
    root = root.rename(base / "relocated")
    raw = (root / "exchange.json").read_bytes()
    sheet = json.loads(raw)
    _operators(package, base, sheet)
    edited = _edit(root, sheet)
    output = base / "return.json"
    subprocess.run([sys.executable, str(ADAPTER), "return", str(edited), str(output)], check=True)
    assert json.loads(output.read_bytes()) == {
        "schema_version": "studio-return/1",
        "package_id": sheet["package_id"],
        "revision_id": sheet["revision_id"],
        "fps": 24,
        "exchange_sha256": hashlib.sha256(raw).hexdigest(),
        "clips": [
            {"id": sheet["clips"][0]["id"], "start": 0, "frames": 19, "in_frame": 8},
            {"id": sheet["clips"][1]["id"], "start": 19, "frames": 17, "in_frame": 0},
        ],
    }
    print("Relocated and reopened native edit, cut 22 -> 19, source in 8, guide ends at 43. Gap and transform rejected.")


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("Run with Python assertions enabled")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("fixture", type=Path)
    with TemporaryDirectory() as folder:
        check(parser.parse_args().fixture.resolve(strict=True), Path(folder))
