"""This script runs in the Blender environment with access to one verified take."""

import json
from pathlib import Path
from typing import Any

import bpy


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
    data = {"version": bpy.app.version_string, "fps": scene.render.fps, "show_prop": show_prop, "parts": parts, "pose": pose}
    Path("reference.json").write_text(json.dumps(data, allow_nan=False, separators=(",", ":")), encoding="utf8")
