"""Keep direct cuts bit-exact on decode, including the shots before an end title."""

import hashlib
from collections.abc import Callable
from pathlib import Path
from typing import Any

from api.media import studio_codec as codec
from api.media import studio_render as render
from api.media import studio_title
from api.media.studio_protocol import FPS, Cut, SceneTitle, StudioError

Json = dict[str, Any]
Check = Callable[[], None]


def config(path: Path, frames: int) -> tuple[str, ...] | None:
    stream = codec.probe(path, "mov", video_config=True)["streams"][0]
    if (
        stream.get("codec_name") != "h264"
        or stream.get("pix_fmt") != "yuv420p"
        or stream.get("nb_frames") != str(frames)
        or stream.get("avg_frame_rate") != f"{FPS}/1"
        or not stream.get("extradata_hash")
        or not stream.get("time_base")
    ):
        return None
    return tuple(str(stream.get(k)) for k in ("width", "height", "sample_aspect_ratio", "time_base", "extradata_hash"))


def compatible(doc: Cut, clips: list[Path], check: Check) -> tuple[str, ...] | None:
    if any(c.in_frame for c in doc.clips) or doc.duration() != sum(c.frames for c in doc.clips):
        return None
    first = None
    for clip, path in zip(doc.clips, clips, strict=True):
        check()
        current = config(path, clip.frames)
        if current is None or (first is not None and current != first):
            return None
        first = current
    return first


def picture(root: Path, doc: Cut, files: dict[str, Path], title: SceneTitle | None, check: Check) -> tuple[Path, Json | None, list[Path]]:
    selected = doc.selected()
    clips = [files[selected[c.take_id]] for c in doc.clips if c.take_id]
    last = doc.clips[-1].frames
    length = min(78, last)
    card = None
    signature = compatible(doc, clips, check)
    if signature and title:
        # Encoding the entire cut lets rate-control lookahead in one shot
        # change pixels in an earlier shot even when its source is locked.
        check()
        clips[-1], card = studio_title.composite(root, clips[-1], last, length, title, doc.format)
        card["start"] = doc.duration() - length
        if len(clips) > 1 and config(clips[-1], last) != signature:
            signature = None
    if signature is None:
        conformed = render.visuals(doc, root, files, {}, check)
        if title:
            check()
            conformed, card = studio_title.composite(root, conformed, doc.duration(), length, title, doc.format)
        return conformed, card, []
    if len(clips) == 1:
        return clips[0], card, clips
    check()
    target = root / "Picture.mp4"
    listing = root / "Parts.txt"
    listing.write_text("".join(f"file {path.relative_to(root).as_posix()}\nduration {clip.frames / FPS:.9f}\n" for path, clip in zip(clips, doc.clips, strict=True)), encoding="ascii")
    codec.ffmpeg(["-safe", "1", *codec.local_input(listing, "concat"), "-map", "0:v:0", "-c:v", "copy", "-movflags", "+faststart", str(target)])
    return target, card, clips


def pixels(path: Path, frames: int) -> list[bytes]:
    # Parse a bounded, frame-sized digest stream, never raw frames in the API.
    data = codec.ffmpeg(
        [
            *codec.local_input(path, "mov"),
            "-map",
            "0:v:0",
            "-frames:v",
            str(frames + 1),
            "-fps_mode",
            "passthrough",
            "-c:v",
            "rawvideo",
            "-threads",
            "1",
            "-pix_fmt",
            "yuv420p",
            "-f",
            "framehash",
            "-hash",
            "sha256",
            "pipe:1",
        ]
    )
    result: list[bytes] = []
    for line in data.splitlines():
        if line.startswith(b"#"):
            continue
        track, _, pts, duration, _, digest = line.split(b",")
        sample = bytes.fromhex(digest.strip().decode("ascii"))
        if int(track) != 0 or int(pts) != len(result) or int(duration) != 1 or len(sample) != 32:
            raise StudioError("frame_mismatch", 409)
        result.append(sample)
    if len(result) != frames:
        raise StudioError("frame_mismatch", 409)
    return result


def verify(film: Path, frames: int, shots: list[Json], originals: list[Path], titled: bool, check: Check) -> list[str]:
    if not originals:
        return ["conform"] * len(shots)
    check()
    decoded = pixels(film, frames)
    result: list[str] = []
    for i, (shot, path) in enumerate(zip(shots, originals, strict=True)):
        check()
        start = shot["start"]
        reference = pixels(path, shot["frames"])
        if reference != decoded[start : start + len(reference)]:
            raise StudioError("frame_mismatch", 409)
        shot["yuv420p_framehash_sha256"] = hashlib.sha256(b"".join(reference)).hexdigest()
        result.append("title" if titled and i == len(shots) - 1 else "copy")
    return result
