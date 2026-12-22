"""Materialize a disposable, read-only projection of one verified Studio picture edit."""

import argparse
import hashlib
import json
import math
import os
import re
import shutil
import struct
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from zipfile import ZIP_STORED, ZipFile

from agent.sandbox.production.engine.curves import evaluate
from api.media.studio_blocking import CONTROLS, Performance

Json = dict[str, Any]
HERE = Path(__file__).resolve().parent
FPS = 24
MAX = 512 << 20


def require(valid: bool, reason: str) -> None:
    if not valid:
        raise ValueError(reason)


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def put(path: Path, data: Any) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n", encoding="utf-8")


def check_glb(data: bytes) -> None:
    require(len(data) >= 28, "Incomplete GLB")
    magic, version, size, length, kind = struct.unpack_from("<4sIII4s", data)
    require(magic == b"glTF" and version == 2 and size == len(data) and kind == b"JSON" and 0 < length <= min(16 << 20, size - 28), "Invalid GLB")
    meta = json.loads(data[20 : 20 + length])
    require(len(meta["buffers"]) == 1 and set(meta.get("extensionsRequired", [])) <= {"KHR_lights_punctual", "KHR_animation_pointer", "KHR_materials_emissive_strength"}, "Unsupported resources")
    require(all("uri" not in item for item in meta["buffers"] + meta.get("images", [])), "External URI")
    require(len(meta["cameras"]) == 1 and len(meta["animations"]) == 1 and bool(meta.get("skins")), "Expected one animated stage")


def select(cut: Json, start: int, stop: int | None) -> list[Json]:
    """Intersect the half-open picture selection with OTIO's verified source windows."""
    require(cut["schema"] == "studio-scene-pack/1" and cut["fps"] == FPS and 1 <= len(cut["shots"]) <= 8, "Unexpected edit")
    out = []
    cursor = 0
    for i, item in enumerate(cut["shots"], 1):
        name = f"S{i:02d}"
        require(item["folder"] == name and item["start"] == cursor and item["playback"] in ("Scene.glb", "Playback.glb"), "Unexpected shot")
        offset, frames, source = item["in_frame"], item["frames"], item["source_frames"]
        require(all(type(v) is int for v in (offset, frames, source)) and 0 <= offset < offset + frames <= source <= 144, "Bad source clock")
        end = cursor + frames
        left, right = max(cursor, start), min(end, stop if stop is not None else end)
        if left < right:
            out.append({"key": name, "start": left - start, "at": left, "count": right - left, "first": offset + left - cursor, "frames": source, "file": item["playback"]})
        cursor = end
    require(
        type(start) is int
        and (stop is None or type(stop) is int)
        and 0 <= start < (cursor if stop is None else stop) <= cursor <= cut["frames"] <= 1152
        and bool(out)
        and (stop is not None or cursor == cut["frames"]),
        "Range outside the picture edit",
    )
    return out


def manifest(shots: list[Json], source: str, check_view: bool = False) -> tuple[Json, Json]:
    roles = [{"id": "performer", "kind": "npc", "defaultActor": "body", "presentAtStart": True}]
    actors = [{"id": "body", "clips": [s["key"] for s in shots]}]
    if any(s["prop"] for s in shots):
        roles.append({"id": "prop", "kind": "prop", "defaultActor": "attached", "presentAtStart": True})
        actors.append({"id": "attached", "clips": []})
    stage = {
        "game": "Cairvo Studio",
        "gameVersion": source[:16] + ("-check" if check_view else ""),
        "manifestVersion": "0.1",
        "roles": roles,
        "actors": actors,
        "locations": [{"id": "source", "position": [0, 1, 4]}],
        "audio": [],
        "shotTypes": ["lockoff"],
        "frameTypes": ["full"],
        "capabilities": {"director.mode": "offline-sandbox", "actor.animation.fade": "cut-only", "actor.spawn": "unsupported"},
    }
    cues = []
    for shot in shots:
        time = shot["start"] / FPS
        # Presenter follows the admitted lens unless the whole take is explicitly
        # a separate calibration pass. Both views use the same source clock.
        camera = {"type": "lockoff", "subject": "performer", "frame": "full", "from": "source", "durationSeconds": shot["count"] / FPS}
        if shot["prop"]:
            camera["with"] = ["prop"]
        cues.extend([{"t": time, "type": "actor.anim", "role": "performer", "clip": shot["key"], "fade": 0}, {"t": time, "type": "camera.shot", "shot": camera}])
    timeline: Json = {"version": "0.1", "id": f"cairvo-{source[:12]}-{shots[0]['at']}-{shots[-1]['at'] + shots[-1]['count']}", "title": "Studio · source camera", "cues": cues}
    if check_view:
        timeline.update(id=timeline["id"] + "-check", title="Studio · front calibration")
    return stage, timeline


def lights(src: Json) -> list[list[float]]:
    channels = ("sun", "power", "edge")
    rest = {k: CONTROLS[k][2] for k in channels}
    return [[pose[k] for k in channels] for pose in (evaluate(src, f, rest) for f in range(src["frames"]))]


def prepare(bundle: Path, digest: str, adapter: Path, start: int = 0, stop: int | None = None, *, check_view: bool = False) -> None:
    """Never extract the input archive or copy a .blend, text layer, title or credential to the stage."""
    require(bool(re.fullmatch("[0-9a-f]{64}", digest)) and bundle.is_file() and 0 < bundle.stat().st_size <= MAX, "Use the ZIP SHA-256 shown by Studio")
    with bundle.open("rb") as stream:
        require(hashlib.file_digest(stream, "sha256").hexdigest() == digest, "Delivery hash mismatch")
        with ZipFile(stream) as z:
            require(len(z.namelist()) == len(set(z.namelist())) <= 256 and sum(i.file_size for i in z.infolist()) <= MAX, "Unexpected archive")

            def read(name: str, limit: int = 1 << 20) -> bytes:
                info = z.getinfo(name)
                require(info.compress_type == ZIP_STORED and 0 < info.file_size == info.compress_size <= limit, "Unexpected entry")
                return z.read(info)

            stamps = json.loads(read("Checksums.json"))

            def verified(name: str, limit: int = 1 << 20) -> bytes:
                data = read(name, limit)
                require(sha(data) == stamps[name], "Entry hash mismatch")
                return data

            cut = json.loads(verified("Cut.json"))
            sequence = json.loads(verified("Readback.json"))
            require(sequence["schema"] == "studio-sequence/1" and sequence["frames"] == cut["frames"] and sequence["fps"] == FPS, "Unexpected sequence")
            for shot, row in zip(cut["shots"], sequence["cuts"], strict=True):
                require(
                    [shot["folder"], shot["clip"], shot["start"], shot["in_frame"], shot["frames"]] == [row["tag"], row["clip"], row["first"] - 1, row["in"], row["last"] - row["first"] + 1],
                    "Mismatched edit",
                )
            shots = select(cut, start, stop)
            for shot in shots:
                key = shot["key"]
                audit = json.loads(verified(key + "/Validation.json"))
                projection = audit["projection"]
                require(audit["fps"] == FPS and audit["frames"] == shot["frames"] == len(projection["yfov_rad"]) and projection["file"] == shot["file"], "Bad lens source")
                require(all(0 < angle < math.pi for angle in projection["yfov_rad"]) and 0.4 < projection["aspect"] < 2.5, "Unexpected gate")
                data = verified(key + "/" + shot.pop("file"), 128 << 20)
                check_glb(data)
                performance = Performance.model_validate(json.loads(verified(key + "/performance.json"))["source"]).model_dump()
                require(performance["frames"] == shot["frames"], "Performance clock mismatch")
                shot.update(
                    lights=lights(performance),
                    night=performance["set"] == "eclipse",
                    neutral=performance["set"] == "cyclorama",
                    digest=sha(data),
                    bones=audit["bones"],
                    parts=audit["parts"],
                    vertices=audit["vertices"],
                    prop=audit["prop_visible"],
                    aspect=projection["aspect"],
                    angles=projection["yfov_rad"],
                )
                (adapter / (key + ".glb")).write_bytes(data)
    stage, timeline = manifest(shots, digest, check_view)
    put(adapter / "manifest.json", stage)
    put(adapter / "clock.json", {"source": digest, "checkView": check_view, "fps": FPS, "shots": shots, "count": sum(s["count"] for s in shots)})
    put(adapter.parent / "timeline.json", timeline)


def install(bundle: Path, sha256: str, modules: Path, target: Path, start: int = 0, stop: int | None = None, *, check_view: bool = False) -> None:
    require(not target.exists() and not target.is_symlink() and target.parent.is_dir(), "Choose a fresh directory")
    dependency = modules / "@needle-tools/three-animation-pointer"
    plugin = dependency / "dist/three-animation-pointer.js"
    with TemporaryDirectory(dir=target.parent) as temp:
        game = Path(temp) / "capture"
        adapter = game / "adapter"
        adapter.mkdir(parents=True, mode=0o700)
        (game / "src").mkdir()
        prepare(bundle, sha256, adapter, start, stop, check_view=check_view)
        shutil.copyfile(HERE / "adapter.mjs", adapter / "adapter.js")
        shutil.copyfile(plugin, adapter / "pointer.js")
        shutil.copyfile(dependency / "LICENSE.md", adapter / "LICENSE.pointer.md")
        game.rename(target)


def main() -> None:
    os.umask(0o077)
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("zip", type=Path)
    cli.add_argument("--sha256", required=True)
    cli.add_argument("--modules", type=Path, required=True)
    cli.add_argument("--out", type=Path, required=True)
    cli.add_argument("--start", type=int, default=0)
    cli.add_argument("--end", type=int)
    cli.add_argument("--check-view", action="store_true", help="Observe body and attachments from a fixed front camera. Never changes the cut.")
    args = cli.parse_args()
    install(args.zip, args.sha256, args.modules, args.out, args.start, args.end, check_view=args.check_view)


if __name__ == "__main__":
    main()
