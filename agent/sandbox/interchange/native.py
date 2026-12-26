"""This script runs in the Blender environment with access to one verified take."""

import hashlib
import json
from pathlib import Path
from typing import Any

import bpy
import optics
from delivery import export_animation
from geometry import pictures
from rig_check import inspect_binding


def digests(folder: Path) -> dict[str, str]:
    if not folder.exists():
        return {}
    return {f"{folder.name}/{item.name}": hashlib.sha256(item.read_bytes()).hexdigest() for item in sorted(folder.iterdir())}


def flat(matrix: Any) -> list[float]:
    return [n for row in matrix for n in row]


def extract() -> None:
    # Never open user uploads. The parent only restores products of its own
    # locked Blender process, matching the render job and its file digests.
    bpy.ops.wm.open_mainfile(filepath=str(Path("Scene.blend").absolute()), load_ui=False, use_scripts=False)
    scene = bpy.context.scene
    (arm,) = [o for o in scene.objects if o.type == "ARMATURE"]
    camera = scene.camera
    prop = scene.objects["Armillary"]
    if not bpy.app.build_options.usd or scene.frame_start != 1 or not 1 <= scene.frame_end <= 144 or scene.render.fps != 24 or scene.render.fps_base != 1:
        raise ValueError("Unexpected Blender clock")
    surfaces = [o for o in scene.objects if o.type == "MESH" and any(m.type == "ARMATURE" and m.object == arm for m in o.modifiers)]
    parts = {o.name: {"part": o["part"], "vertices": len(o.data.vertices), "shown": not o.hide_render} for o in surfaces}
    scene.frame_set(1)
    binding = inspect_binding(arm, parts)
    pose = []
    for frame in range(scene.frame_start, scene.frame_end + 1):
        scene.frame_set(frame)
        pose.append(
            {
                "bones": {bone.name: flat(arm.matrix_world @ bone.matrix) for bone in arm.pose.bones},
                "camera": flat(camera.matrix_world),
                "focal": camera.data.lens,
                "prop": flat(prop.matrix_world),
            }
        )
    scene.frame_set(1)
    # Capture authored visibility in a non-destructive composition layer.
    # Keep all skinned parts in the source, even if a take hid its armor.
    show_prop = not prop.hide_render
    for o in [*surfaces, prop, *prop.children_recursive]:
        o.hide_render = False
        o.hide_set(False)
    out = Path("Shot.usdc").absolute()
    status = bpy.ops.wm.usd_export(
        filepath=str(out),
        check_existing=False,
        export_animation=True,
        export_armatures=True,
        only_deform_bones=False,
        relative_paths=True,
        convert_world_material=False,
        root_prim_path="/Stage",
        export_materials=True,
        export_custom_properties=False,
        export_lights=True,
        export_cameras=True,
        convert_orientation=False,
        convert_scene_units="METERS",
        meters_per_unit=1.0,
    )
    if status != {"FINISHED"} or not out.is_file() or not parts or not pose[0]["bones"]:
        raise ValueError("Incomplete USD")
    # The package carries exactly the pictures packed in this take, byte for byte.
    textures = digests(Path("textures"))
    if sorted(textures.values()) != sorted(pictures(surfaces).values()):
        raise ValueError("Incomplete pictures")
    # Preserve the accepted GLB's hash. For older exports with a varying
    # lens and no projection track, derive a new preview from the same .blend.
    lenses = [sample["focal"] for sample in pose]
    aspect = scene.render.resolution_x / scene.render.resolution_y
    playback = Path("Scene.glb")
    try:
        audit = optics.inspect(playback, len(arm.data.bones), aspect, lenses)
    except optics.MissingZoom:
        playback = Path("Playback.glb")
        # Reset USD-only visibility changes before a second export.
        bpy.ops.wm.open_mainfile(filepath=str(Path("Scene.blend").absolute()), load_ui=False, use_scripts=False)
        bpy.context.scene.frame_set(1)
        (rig,) = [o for o in bpy.context.scene.objects if o.type == "ARMATURE"]
        audit = export_animation(playback.absolute(), rig, lenses)
    projection = {"file": playback.name, "aspect": aspect, "yfov_rad": [optics.yfov(aspect, f) for f in lenses], **audit}
    data = {"binding": binding, "projection": projection, "version": bpy.app.version_string, "fps": 24, "show_prop": show_prop, "parts": parts, "textures": textures, "pose": pose}
    Path("reference.json").write_text(json.dumps(data, allow_nan=False, separators=(",", ":")), encoding="utf8")
