"""Native GLB animation export and cancellable deterministic Cycles frames."""

import hashlib
import json
import struct
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import bpy

Json = dict[str, Any]


def deliver(take: Json, prefix: str) -> Json:
    file = Path("Scene.part.glb").absolute()
    sc = bpy.context.scene
    sc.frame_set(1)
    # The glTF skin already positions a mesh. Keep it at scene root to avoid applying a parent twice.
    arm = bpy.data.objects[prefix + "_Rig"]
    expected = len(arm.data.bones)
    for child in list(arm.children):
        if child.type == "MESH":
            child.parent = None
    bpy.ops.export_scene.gltf(
        filepath=str(file),
        check_existing=False,
        export_format="GLB",
        export_cameras=True,
        export_lights=True,
        use_visible=True,
        export_yup=True,
        export_skins=True,
        export_animations=True,
        export_frame_range=True,
        export_animation_mode="SCENE",
        export_anim_scene_split_object=False,
        export_anim_slide_to_zero=True,
        export_force_sampling=True,
        export_bake_animation=True,
        export_vertex_color="MATERIAL",
        export_rest_position_armature=True,
        export_extras=True,
        export_optimize_animation_size=True,
        export_leaf_bone=False,
    )
    with file.open("rb") as src:
        magic, version, size, length, typ = struct.unpack("<4sIII4s", src.read(20))
        if magic != b"glTF" or version != 2 or size != file.stat().st_size or typ != b"JSON" or length > 16 * 1024 * 1024:
            raise ValueError("Invalid glTF")
        gltf = json.loads(src.read(length))
    count = max(len(skin["joints"]) for skin in gltf["skins"])
    channels = sum(len(a["channels"]) for a in gltf.get("animations", []))
    if count != expected or not gltf.get("cameras") or (take["frames"] > 1 and not channels):
        raise ValueError("Incomplete animation export")
    file.replace("Scene.glb")
    return {"joints": count, "channels": channels, "cameras": len(gltf["cameras"]), "glb_bytes": size}


def settings(quality: str) -> None:
    sc = bpy.context.scene
    sc.render.engine = "CYCLES"
    sc.render.use_persistent_data = True
    sc.render.threads_mode = "FIXED"
    sc.render.threads = 6
    sc.cycles.device = "CPU"
    sc.cycles.max_bounces = 3
    sc.cycles.samples = 10 if quality == "fine" else 3
    sc.cycles.use_denoising = True
    sc.cycles.use_adaptive_sampling = False
    sc.cycles.seed = 3
    sc.cycles.use_animated_seed = False
    sc.view_settings.view_transform = "AgX"
    sc.view_settings.look = "AgX - Medium High Contrast"
    sc.view_settings.exposure = 0.12
    sc.render.resolution_percentage = 100 if quality == "fine" else 70
    sc.render.film_transparent = False
    # Blender embeds stamps as JPEG comments even when the visible overlay is off.
    # The artist's copy should never inherit a worker path or machine identity.
    sc.render.use_stamp_filename = False
    sc.render.use_stamp_hostname = False
    sc.render.use_stamp_date = False
    sc.render.use_stamp_render_time = False
    sc.render.image_settings.file_format = "JPEG"
    sc.render.image_settings.quality = 97
    sc.render.filepath = "//frames/Scene-"


def _fingerprint(path: Path) -> str:
    with path.open("rb") as src:
        return hashlib.file_digest(src, "sha256").hexdigest()


def render(take: Json, quality: str, emit: Callable[[str, Json], None]) -> Json:
    settings(quality)
    sc = bpy.context.scene
    frames = Path("frames")
    frames.mkdir(exist_ok=True)
    total = take["frames"]
    # RLIMIT_CPU counts time across all threads. Yield at a frame boundary with
    # ample headroom for Blender teardown. A fresh process can resume this scene.
    copied, produced = 0, 0
    for i in range(total):
        dest = frames / f"{i:04d}.jpg"
        stamp = dest.with_suffix(".sha256")
        if dest.is_symlink() or stamp.is_symlink():
            raise ValueError("Unexpected frame link")
        if dest.is_file() and stamp.is_file() and stamp.stat().st_size == 64 and _fingerprint(dest) == stamp.read_text(encoding="ascii"):
            copied += 1
        else:
            partial = frames / f"{i:04d}.part.jpg"
            if partial.is_symlink():
                raise ValueError("Unexpected partial frame link")
            sc.frame_set(i + 1)
            sc.render.filepath = str(partial.absolute())
            bpy.ops.render.render(write_still=True)
            partial.replace(dest)
            stamp.write_text(_fingerprint(dest), encoding="ascii")
            produced += 1
            emit("progress", {"done": i + 1, "frames": total})
            if produced >= 32 or time.process_time() >= 400:
                break
    done = copied + produced
    emit("progress", {"done": done, "frames": total})
    return {
        "engine": "CYCLES",
        "frames": total,
        "cached": copied,
        "completed": done,
        "produced": produced,
        "cpu_ms": int(1000 * time.process_time()),
        "samples": sc.cycles.samples,
        "width": sc.render.resolution_x * sc.render.resolution_percentage // 100,
        "height": sc.render.resolution_y * sc.render.resolution_percentage // 100,
    }
