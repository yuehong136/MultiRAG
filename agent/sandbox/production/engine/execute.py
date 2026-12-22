"""Single-stage, single-job bpy process. The sandbox owns all writable directories."""

import json
import os
import resource
import sys
from pathlib import Path
from typing import Any

resource.setrlimit(resource.RLIMIT_CPU, (840, 842))
resource.setrlimit(resource.RLIMIT_FSIZE, (256 << 20, 256 << 20))
resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
os.umask(0o077)
sys.path.insert(0, str(Path(__file__).resolve().parent))


def emit(event: str, data: dict[str, Any]) -> None:
    dest = Path(event + ".json")
    partial = dest.with_suffix(".tmp")
    partial.write_text(json.dumps(data, allow_nan=False), encoding="utf8")
    partial.replace(dest)


def save(name: str) -> None:
    import bpy

    target = Path(name + ".blend")
    file = target.with_suffix(".part.blend")
    bpy.context.preferences.filepaths.save_version = 0
    bpy.context.preferences.filepaths.file_preview_type = "NONE"
    bpy.ops.wm.save_as_mainfile(filepath=str(file.absolute()), compress=True, check_existing=False)
    file.replace(target)


selection: tuple[str, Path, Path] | None = None


def authorized() -> dict[str, Any]:
    if selection is None:
        raise RuntimeError("No production request")
    return main(*selection, initialized=True)


def main(action: str, source: Path, spec: Path, *, initialized: bool = False) -> dict[str, Any]:
    import bpy

    job = json.loads(spec.read_text(encoding="utf8"))
    if ".".join(map(str, bpy.app.version)) != job.get("engine"):
        raise ValueError("Installed Blender does not match the approved runtime")
    take = job["source"]
    if action == "build_character":
        from geometry import construct

        if not initialized:
            bpy.ops.wm.read_factory_settings(use_empty=True)
        result = construct(source, take, job["profile"]["prefix"])
        save("Rig")
    elif action == "animate_scene":
        from delivery import settings
        from motion import animate

        bpy.ops.wm.open_mainfile(filepath=str(Path("Rig.blend").absolute()), load_ui=False, use_scripts=False)
        result = animate(take, job["format"], job["rest"], job["profile"])
        settings(job["quality"])
        save("Scene")
    elif action in {"render_frames", "export_scene"}:
        from delivery import deliver, render

        bpy.ops.wm.open_mainfile(filepath=str(Path("Scene.blend").absolute()), load_ui=False, use_scripts=False)
        result = deliver(take, job["profile"]["prefix"]) if action == "export_scene" else render(take, job["quality"], emit)
    else:
        raise ValueError("Unsupported stage")
    emit(action, result)
    return result


if __name__ == "__main__":
    main(sys.argv[1], Path(sys.argv[2]), Path(sys.argv[3]))
