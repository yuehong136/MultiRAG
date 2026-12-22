"""Promote only a complete Blender take. No renderer-supplied filenames or host paths."""

import json
import zipfile
from pathlib import Path
from typing import Any

from api.media import studio_codec as codec
from api.media.studio_protocol import FPS, StudioError

Json = dict[str, Any]


def assemble(folder: Path, frames: int, report: Json) -> tuple[Path, Path]:
    output = folder / "output"
    movie = folder / "Scene.mp4"
    archive = folder / "Scene.zip"
    receipts = report["steps"]
    render = receipts["render_frames"]["receipt"]
    if render["frames"] != frames or render["engine"] != "CYCLES" or render.get("completed") != frames or render["cached"] + render["produced"] != frames:
        raise StudioError("delivery_failed")
    media = {"Scene.blend": output / "Scene.blend", "Scene.glb": output / "Scene.glb", "Scene.mp4": movie}
    for name, step in [("Scene.blend", "animate_scene"), ("Scene.glb", "export_scene")]:
        path = media[name]
        if path.is_symlink() or not 0 < path.stat().st_size <= 128 << 20 or codec.sha(path) != receipts[step]["digest"]:
            raise StudioError("delivery_failed")
    poster = output / "Camera.jpg"
    if poster.is_symlink() or not 0 < poster.stat().st_size < 4 << 20 or codec.sha(poster) != receipts["animate_scene"]["lab"]["poster"]:
        raise StudioError("delivery_failed")
    media["Camera.jpg"] = poster
    codec.ffmpeg(
        [
            "-protocol_whitelist",
            "file",
            "-framerate",
            str(FPS),
            "-start_number",
            "0",
            "-f",
            "image2",
            "-vcodec",
            "mjpeg",
            "-threads",
            "2",
            "-i",
            str(output / "frames/%04d.jpg"),
            "-frames:v",
            str(frames),
            "-an",
            "-c:v",
            "libx264",
            "-threads",
            "2",
            "-vf",
            "scale=in_range=pc:out_range=tv:out_color_matrix=bt709,format=yuv420p",
            "-pix_fmt",
            "yuv420p",
            "-colorspace",
            "bt709",
            "-color_primaries",
            "bt709",
            "-color_trc",
            "bt709",
            "-preset",
            "fast",
            "-crf",
            "16",
            "-movflags",
            "+faststart",
            str(movie),
        ]
    )
    video = codec.probe(movie, "mov")["streams"][0]
    if (
        video.get("codec_name") != "h264"
        or video.get("nb_frames") != str(frames)
        or video["width"] != render["width"]
        or video["height"] != render["height"]
        or movie.stat().st_size > codec.MAX_UPLOAD
    ):
        raise StudioError("delivery_failed")
    manifest = {"schema_version": "studio-performance/1", "fps": FPS, "frames": frames, **report, "checksums": {k: codec.sha(p) for k, p in media.items()}}
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_STORED) as out:
        out.writestr("performance.json", json.dumps(manifest, allow_nan=False, sort_keys=True, indent=2))
        for name, path in media.items():
            out.write(path, name)
    return archive, movie
