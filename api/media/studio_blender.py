"""Cairvo Studio • Blender 5.3+ Video Sequencer.

Run this trusted script in Blender's Text Editor for File > Import / Export.
Import adds a new scene. Keep its media directory beside your saved .blend.
Edit contiguous picture cuts only. The guide mix stays at the original timing.
For automation with the official bpy module or Blender --background --factory-startup:
  python cairvo.py prepare cut.zip workdir
  python cairvo.py return workdir/Cairvo.blend edit.json
Open only your own trusted .blend files. Never run scripts shipped by reviewers.
"""

import argparse
import hashlib
import json
import re
import shutil
import stat
import sys
import tempfile
from importlib import import_module
from pathlib import Path
from typing import Any
from zipfile import ZIP_STORED, BadZipFile, ZipFile

_LIMIT = 512 * 1024 * 1024
_ID = r"[a-f0-9]{32}"
_MEDIA = r"media/(?:0|[1-9][0-9]{0,3})\.(?:mp4|png)"
_SHA = r"[a-f0-9]{64}"
Json = dict[str, Any]


def _check(ok: object, message: str = "Invalid Cairvo picture package") -> None:
    if not ok:
        raise ValueError(message)


def _match(pattern: str, value: Any) -> bool:
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def _digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def read_sheet(raw: str) -> Json:
    _check(len(raw) <= 8_000_000)
    sheet: Json = json.loads(raw)
    _check(isinstance(sheet, dict) and sheet["schema_version"] == "studio-exchange/1", "Select the editor ZIP, not the full archive")
    _check(sheet["fps"] == 24 and [sheet["width"], sheet["height"]] in ([1280, 720], [720, 1280], [1080, 1080]))
    _check(all(_match(_ID, sheet[v]) for v in ("package_id", "revision_id")))
    _check(isinstance(sheet["mix"], bool) and isinstance(sheet["checksums"], dict))
    _check(isinstance(sheet["clips"], list) and 1 <= len(sheet["clips"]) <= 2048)
    ids = set()
    files = {"review.mp4", "shots.usda"}
    start = 0
    for clip in sheet["clips"]:
        _check(all(_match(_ID, clip[v]) for v in ("id", "shot_id")) and clip["id"] not in ids)
        _check(_match(_MEDIA, clip["media"]) and isinstance(clip["locked"], bool))
        _check(isinstance(clip["title"], str) and 0 < len(clip["title"]) <= 120)
        _check(all(type(clip[v]) is int and 0 <= clip[v] <= 43200 for v in ("start", "frames", "in_frame", "minimum")))
        _check(clip["start"] == start and 1 <= clip["minimum"] <= clip["frames"])
        if clip["camera"] is not None:
            _check(_match(_ID, clip["camera"]["id"]) and _match(_SHA, clip["camera"]["version"]))
            points = clip["camera"]["samples"]
            _check(isinstance(points, list) and len(points) == clip["frames"])
            for point in points:
                _check(isinstance(point, list) and len(point) == 3 and all(type(v) is int and abs(v) <= 1000000 for v in point) and point[2] >= 400000)
        start += clip["frames"]
        ids.add(clip["id"])
        files.add(clip["media"])
    _check(type(sheet["frames"]) is int and start <= sheet["frames"] <= 43200)
    _check(files == set(sheet["checksums"]) and all(_match(_SHA, v) for v in sheet["checksums"].values()))
    return sheet


def _unpack(package: Path, root: Path) -> str:
    _check(package.is_file() and package.stat().st_size <= _LIMIT)
    with ZipFile(package) as z:
        names = z.namelist()
        _check(4 <= len(names) <= 2051 and len(set(names)) == len(names) and "exchange.json" in names)
        size = 0
        for member in z.infolist():
            size += member.file_size
            _check(member.compress_type == ZIP_STORED and not member.flag_bits & 1 and not stat.S_ISLNK(member.external_attr >> 16))
            _check(member.file_size == member.compress_size and size <= _LIMIT and member.orig_filename == member.filename)
        _check(z.getinfo("exchange.json").file_size <= 8_000_000)
        raw = z.read("exchange.json").decode("utf-8")
        sheet = read_sheet(raw)
        _check(set(names) == set(sheet["checksums"]) | {"exchange.json"})
        (root / "media").mkdir()
        with (root / "exchange.json").open("xb") as out:
            out.write(raw.encode())
        # No general extraction. read_sheet admitted only these fixed relative paths.
        for name, digest in sheet["checksums"].items():
            dest = root / name
            with z.open(name) as source, dest.open("xb") as output:
                shutil.copyfileobj(source, output, 1024 * 1024)
            _check(_digest(dest) == digest, "A media checksum does not match")
        return raw


def _properties(strip: Any) -> str:
    """Capture the interpreter's native defaults to detect unsupported effects on return."""
    props = [strip.blend_type, strip.blend_alpha]
    if strip.type == "SOUND":
        props.extend([strip.left_handle, strip.right_handle, strip.content_start, strip.volume, strip.pan, strip.sound_offset])
    else:
        t = strip.transform
        props.extend([t.offset_x, t.offset_y, t.scale_x, t.scale_y, t.rotation, list(t.origin), t.filter])
        props.extend([strip.crop.min_x, strip.crop.max_x, strip.crop.min_y, strip.crop.max_y])
        props.extend(
            [
                strip.alpha_mode,
                strip.color_multiply,
                strip.color_saturation,
                strip.multiply_alpha,
                strip.strobe,
                strip.use_reverse_frames,
                strip.use_deinterlace,
                strip.use_flip_x,
                strip.use_flip_y,
                strip.use_proxy,
                strip.colorspace_settings.name,
                strip.content_duration,
                getattr(strip, "stream_index", 0),
            ]
        )
    return json.dumps(props, separators=(",", ":"))


def _format(scene: Any) -> str:
    r = scene.render
    v = scene.view_settings
    return json.dumps(
        [
            r.resolution_x,
            r.resolution_y,
            r.resolution_percentage,
            r.pixel_aspect_x,
            r.pixel_aspect_y,
            r.frame_map_old,
            r.frame_map_new,
            v.view_transform,
            v.look,
            v.exposure,
            v.gamma,
            scene.audio_volume,
        ],
        separators=(",", ":"),
    )


def _compose(scene: Any, root: Path, raw: str) -> None:
    sheet = read_sheet(raw)
    r = scene.render
    r.resolution_x = sheet["width"]
    r.resolution_y = sheet["height"]
    r.resolution_percentage = 100
    r.fps = 24
    r.fps_base = 1
    scene.view_settings.view_transform = "Standard"
    scene.frame_start, scene.frame_end = 1, sheet["frames"]
    editor = scene.sequence_editor_create()
    editor.channels[2].name = "Picture · V1"
    if sheet["mix"]:
        mix = editor.strips.new_sound("Reference · original timing", str(root / "review.mp4"), 1, 1)
        mix.right_handle = sheet["frames"] + 1
        mix.show_waveform = True
        mix.lock = True
        mix["cairvo_baseline"] = _properties(mix)
        mix["cairvo_id"] = "mix"
        editor.channels[1].name = "Guide · locked"
        editor.channels[1].lock = True
    for i, clip in enumerate(sheet["clips"], 1):
        start = clip["start"] + 1
        title = f"{i:03}  {clip['title']}"
        name = (title.encode("utf-8")[:60]).decode("utf-8", errors="ignore")
        path = root / clip["media"]
        if path.suffix == ".mp4":
            strip = editor.strips.new_movie(name, str(path), 2, start)
            _check(strip.content_duration == clip["frames"] and strip.fps == 24, "Movie frame count changed")
        else:
            strip = editor.strips.new_image(name, str(path), 2, start)
            strip.right_handle = start + clip["frames"]
        strip["cairvo_id"] = clip["id"]
        strip["cairvo_shot"] = clip["shot_id"]
        if clip["camera"]:
            strip["cairvo_camera_version"] = clip["camera"]["version"]
        strip["cairvo_baseline"] = _properties(strip)
        strip.lock = clip["locked"]
        strip.select = False
        strip.color_tag = "COLOR_04" if clip["camera"] else ("COLOR_02" if clip["locked"] else "COLOR_05")
        if i == 1:
            editor.active_strip = strip
    scene["cairvo_exchange"] = raw
    scene["cairvo_format"] = _format(scene)
    scene.frame_set(1)


def _animate(bpy: Any, obj: Any, prop: str, start: int, axes: list[list[float]]) -> None:
    data = obj.animation_data_create()
    action = bpy.data.actions.new(obj.name)
    data.action = action
    for index, values in enumerate(axes):
        curve = action.fcurve_ensure_for_datablock(obj, prop, index=index)
        curve.keyframe_points.add(len(values))
        curve.keyframe_points.foreach_set("co", [x for i, value in enumerate(values) for x in (start + i, value)])
        curve.update()


def _framing(bpy: Any, scene: Any, sheet: Json) -> None:
    # An independent reference scene preserves original timing. Its cameras
    # do not alter the sequencer and are never submitted with picture edits.
    w, h = sheet["width"], sheet["height"]
    scene.render.resolution_x, scene.render.resolution_y = w, h
    scene.render.resolution_percentage = 100
    scene.render.fps, scene.render.fps_base = 24, 1
    scene.frame_start, scene.frame_end = 1, sheet["frames"]
    scene["cairvo_revision_id"] = sheet["revision_id"]
    scene["cairvo_timing"] = "Original cut, normalized XY"
    aperture = bpy.data.objects.new("Full frame · XY", None)
    scene.collection.objects.link(aperture)
    aperture.empty_display_type = "CUBE"
    aperture.scale = (0.5 * w / h, 0.5, 0.001)
    for i, c in enumerate(sheet["clips"], 1):
        start = c["start"] + 1
        name = (f"{i:03}  " + c["title"]).encode("utf-8")[:57].decode("utf-8", errors="ignore")
        marker = scene.timeline_markers.new(name, frame=start)
        scene[f"cairvo_cut_{i:04}"] = json.dumps({k: c[k] for k in ("id", "shot_id", "start", "frames")})
        cam = c["camera"]
        if not cam:
            continue
        data = bpy.data.cameras.new(name)
        data.type = "ORTHO"
        data["cairvo_id"] = cam["id"]
        data["cairvo_version"] = cam["version"]
        ob = bpy.data.objects.new(name, data)
        ob["cairvo_clip"] = c["id"]
        scene.collection.objects.link(ob)
        ob.location.z = 1
        points = cam["samples"]
        _animate(bpy, ob, "location", start, [[p[0] / 1e6 for p in points], [p[1] / 1e6 for p in points]])
        _animate(bpy, data, "ortho_scale", start, [[p[2] * max(1, w / h) / 1e6 for p in points]])
        marker.camera = ob
        if not scene.camera:
            scene.camera = ob
    scene.frame_set(1)


def _open_api() -> Any:
    bpy = import_module("bpy")
    _check(bpy.app.version >= (5, 3, 0), "Use Blender 5.3 or newer")
    return bpy


def _media_path(bpy: Any, strip: Any) -> Path:
    if strip.type == "IMAGE":
        _check(len(strip.elements) == 1, "Image sequences are not supported")
        return Path(bpy.path.abspath(strip.directory)) / strip.elements[0].filename
    if strip.type == "SOUND":
        _check(strip.sound and not strip.sound.packed_file, "Restore the external guide mix")
        return Path(bpy.path.abspath(strip.sound.filepath))
    return Path(bpy.path.abspath(strip.filepath))


def read_edits(bpy: Any, scene: Any) -> Json:
    raw = scene.get("cairvo_exchange")
    _check(isinstance(raw, str), "Select a Cairvo scene")
    sheet = read_sheet(raw)
    editor = scene.sequence_editor
    _check(editor and scene.render.fps == 24 and scene.render.fps_base == 1 and scene.get("cairvo_format") == _format(scene), "Restore the original resolution, colour settings and 24 fps")
    _check(not scene.animation_data or not (scene.animation_data.action or scene.animation_data.drivers or scene.animation_data.nla_tracks), "Animated effects cannot return as cuts")
    _check(not (editor.channels[2].mute or (sheet["mix"] and editor.channels[1].mute)), "Unmute the original tracks")
    source = {c["id"]: c for c in sheet["clips"]}
    verified: dict[Path, str] = {}
    edits = []
    mix = sheet["mix"]
    cursor = 0
    for strip in sorted(editor.strips, key=lambda s: s.left_handle):
        uid = strip.get("cairvo_id")
        audio = strip.type == "SOUND"
        _check(strip.type in ("SOUND", "IMAGE", "MOVIE") and strip.channel == (1 if audio else 2), "Use the original picture track only. No titles, overlays or transitions")
        _check(not (strip.mute or strip.modifiers or strip.retiming_keys or strip.content_trim_start or strip.content_trim_end), "Remove effects, speed changes, media trims or mutes")
        _check(strip.get("cairvo_baseline") == _properties(strip), "Restore the original guide mix and picture properties")
        if audio:
            _check(mix and uid == "mix", "Keep the original guide mix")
            mix = False
            name = "review.mp4"
        else:
            clip = source.pop(uid, None)
            _check(clip and clip["shot_id"] == strip.get("cairvo_shot"), "Keep one strip for each original placement")
            name = clip["media"]
            movie = strip.type == "MOVIE"
            _check(movie == name.endswith(".mp4"), "Changed source kind")
            start = strip.left_handle - 1
            frames = strip.right_handle - strip.left_handle
            _check(start == cursor, "Remove gaps and overlaps. Begin on Blender frame 1")
            _check(clip["minimum"] <= frames and cursor + frames <= 43200, "Check dialogue length and total duration")
            offset = strip.left_handle - strip.content_start if movie else 0
            _check(int(offset) == offset and offset >= 0 and (not movie or offset + frames <= clip["frames"]), "Use only frames inside the supplied media")
            _check(not clip["locked"] or (start, frames, offset) == (clip["start"], clip["frames"], 0), "A locked shot moved")
            edits.append({"id": uid, "start": start, "frames": frames, "in_frame": clip["in_frame"] + int(offset)})
            cursor += frames
        path = _media_path(bpy, strip)
        _check(path.is_absolute() and not path.is_symlink() and path.is_file() and path.stat().st_size <= _LIMIT, "Relink missing media from the original kit")
        if path not in verified:
            verified[path] = _digest(path)
        _check(verified[path] == sheet["checksums"][name], "Relink the original media. Replacements cannot be returned")
    _check(not source and not mix, "Missing picture or reference sound")
    return {
        "schema_version": "studio-return/1",
        "package_id": sheet["package_id"],
        "revision_id": sheet["revision_id"],
        "exchange_sha256": hashlib.sha256(raw.encode()).hexdigest(),
        "fps": 24,
        "clips": edits,
    }


def add_scene(bpy: Any, package: Path, root: Path) -> Any:
    root.mkdir(mode=0o700, exist_ok=False)
    scene = None
    guide = None
    try:
        raw = _unpack(package, root)
        scene = bpy.data.scenes.new("Cairvo · Picture")
        _compose(scene, root, raw)
        read_edits(bpy, scene)
        sheet = read_sheet(raw)
        if any(c["camera"] for c in sheet["clips"]):
            guide = bpy.data.scenes.new("Cairvo · Framing")
            _framing(bpy, guide, sheet)
        return scene
    except Exception:
        if guide:
            bpy.data.scenes.remove(guide)
        if scene:
            bpy.data.scenes.remove(scene)
        shutil.rmtree(root, ignore_errors=True)
        raise


def write_return(bpy: Any, scene: Any, dest: Path) -> None:
    result = read_edits(bpy, scene)
    _check(dest.suffix.lower() == ".json", "Choose a new JSON filename")
    with dest.open("x", encoding="utf-8") as f:
        json.dump(result, f, indent=2)


def _notify(op: Any, error: Exception) -> set[str]:
    if isinstance(error, FileExistsError):
        message = "Choose a new filename. Existing files are never replaced"
    elif isinstance(error, (BadZipFile, KeyError, TypeError, json.JSONDecodeError, UnicodeError)):
        message = "Invalid Cairvo file"
    elif isinstance(error, ValueError):
        message = str(error)[:160]
    else:
        message = "Check input, media access and available space"
    op.report({"ERROR"}, message)
    return {"CANCELLED"}


def _import(op: Any, context: Any) -> set[str]:
    bpy = _open_api()
    package = Path(bpy.path.abspath(op.filepath))
    try:
        # Add to the current file, never reset a user's Blender session.
        folder = Path(tempfile.mkdtemp(prefix="Cairvo-", dir=package.parent))
        try:
            scene = add_scene(bpy, package, folder / "Edit")
        except Exception:
            folder.rmdir()
            raise
        context.window.scene = scene
        area = max((a for a in context.screen.areas if a.type == "VIEW_3D"), key=lambda a: a.width * a.height, default=None)
        if area and not any(a.type == "SEQUENCE_EDITOR" for a in context.screen.areas):
            area.type = "SEQUENCE_EDITOR"
            area.spaces.active.view_type = "SEQUENCER_PREVIEW"
        op.report({"INFO"}, "Cairvo scene added. Save it with the extracted media folder")
        return {"FINISHED"}
    except Exception as exc:
        return _notify(op, exc)


def _export(op: Any, context: Any) -> set[str]:
    try:
        bpy = _open_api()
        write_return(bpy, context.scene, Path(bpy.path.abspath(op.filepath)))
        op.report({"INFO"}, "Cairvo edit saved. Preview changes in Studio before applying")
        return {"FINISHED"}
    except Exception as exc:
        return _notify(op, exc)


def _menu_import(menu: Any, _context: Any) -> None:
    menu.layout.operator("cairvo.import_cut", text="Cairvo Studio · Picture (.zip)")


def _menu_export(menu: Any, _context: Any) -> None:
    menu.layout.operator("cairvo.return_cut", text="Cairvo Studio · Return (.json)")


def register() -> None:
    bpy = _open_api()
    io = import_module("bpy_extras.io_utils")
    if hasattr(bpy.types, "CAIRVO_OT_import_cut"):
        return
    for action, label, suffix, helper, execute in (
        ("import_cut", "Import Cairvo Picture", ".zip", io.ImportHelper, _import),
        ("return_cut", "Return Cairvo Edit", ".json", io.ExportHelper, _export),
    ):
        op = type(
            "CAIRVO_OT_" + action,
            (bpy.types.Operator, helper),
            {
                "bl_idname": "cairvo." + action,
                "bl_label": label,
                "filename_ext": suffix,
                "__module__": __name__,
                "execute": execute,
                "__annotations__": {"filter_glob": bpy.props.StringProperty(default="*" + suffix, options={"HIDDEN"})},
            },
        )
        bpy.utils.register_class(op)
    bpy.types.TOPBAR_MT_file_import.append(_menu_import)
    bpy.types.TOPBAR_MT_file_export.append(_menu_export)


def main() -> None:
    bpy = _open_api()
    if not bpy.app.background:
        register()
        return
    args = sys.argv[sys.argv.index("--") + 1 :] if "--" in sys.argv else sys.argv[1:]
    parser = argparse.ArgumentParser(description="Cairvo Studio picture exchange")
    parser.add_argument("action", choices=["prepare", "return"])
    parser.add_argument("source", type=Path)
    parser.add_argument("dest", type=Path)
    opts = parser.parse_args(args)
    src, dest = opts.source.resolve(), opts.dest.absolute()
    if opts.action == "prepare":
        bpy.ops.wm.read_factory_settings(use_empty=True)
        scene = add_scene(bpy, src, dest)
        bpy.context.window.scene = scene
        for area in bpy.context.screen.areas:
            if area.type == "VIEW_3D":
                area.type = "SEQUENCE_EDITOR"
                area.spaces.active.view_type = "SEQUENCER_PREVIEW"
                break
        path = dest / "Cairvo.blend"
        bpy.ops.wm.save_as_mainfile(filepath=str(path), relative_remap=True)
        _check(path.is_file(), "Project could not be saved")
    else:
        _check(src.is_file() and src.suffix == ".blend", "Open your own Blender project")
        _check("FINISHED" in bpy.ops.wm.open_mainfile(filepath=str(src), load_ui=False, use_scripts=False))
        write_return(bpy, bpy.context.scene, dest)


if __name__ == "__main__":
    main()
