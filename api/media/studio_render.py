"""Render immutable normalized media. Frame k maps to [2000*k, 2000*(k+1)) at 48 kHz."""

from collections.abc import Callable
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from api.media.artwork_pixels import fonts
from api.media.studio_codec import ffmpeg, local_input, probe
from api.media.studio_protocol import FPS, SIZES, Audio, Cut, StudioError

MAX_RESULT = 512 * 1024**2
SAMPLES = 48000 // FPS
_CHECK = Callable[[], None]


def _slate(file: Path, size: tuple[int, int], title: str) -> None:
    width, height = size
    with Image.new("RGB", size, "#15191e") as image:
        pen = ImageDraw.Draw(image)
        if title:
            face = next((f for f in fonts().values() if all(ord(c) in f.chars for c in title)), None)
            if not face:
                raise StudioError("font_unavailable")
            font = ImageFont.truetype(face.path, min(size) // 17, index=face.index)
            lines = [""]
            for c in title:
                if pen.textlength(lines[-1] + c, font) > width * 0.8:
                    lines.append("")
                lines[-1] += c
            pen.multiline_text((width // 2, height // 2), "\n".join(lines), anchor="mm", align="center", font=font, spacing=12, fill="#f8f5ed")
        image.save(file)


def slates(doc: Cut, root: Path) -> dict[str, Path]:
    frames = {}
    titles = {s.id: s.title for s in doc.shots}
    for clip in doc.clips:
        if clip.take_id is None and clip.shot_id not in frames:
            filename = root / ("slate-" + clip.shot_id + ".png")
            _slate(filename, SIZES[doc.format], titles[clip.shot_id])
            frames[clip.shot_id] = filename
    return frames


def framing(size: tuple[int, int], fit: str) -> str:
    w, h = size
    layout = "increase:force_divisible_by=2,crop=" + f"{w}:{h}" if fit == "cover" else f"decrease:force_divisible_by=2,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:black"
    return f"scale={w}:{h}:force_original_aspect_ratio={layout},setsar=1"


def _video(file: Path, out: Path, size: tuple[int, int], start: int, frames: int, fit: str) -> None:
    if file.suffix == ".png":
        args = ["-loop", "1", "-framerate", str(FPS), *local_input(file, "png_pipe")]
    else:
        args = ["-ss", f"{start / FPS:.9f}", *local_input(file, "mov")]
    filters = framing(size, fit) + ",format=yuv420p"
    ffmpeg(
        [*args, "-an", "-vf", filters, "-c:v", "libx264", "-threads", "2", "-preset", "veryfast", "-crf", "19", "-g", "24", "-bf", "0", "-frames:v", str(frames), "-fs", str(MAX_RESULT), str(out)],
        timeout=300,
    )
    if out.stat().st_size >= MAX_RESULT:
        raise StudioError("delivery_limit", 413)
    if int(probe(out, "mov")["streams"][0].get("nb_frames", -1)) != frames:
        raise StudioError("frame_mismatch", 409)


def _visuals(doc: Cut, root: Path, files: dict[str, Path], cards: dict[str, Path], check: _CHECK) -> Path:
    take = doc.selected()
    sources = [(files[take[c.take_id]] if c.take_id else cards[c.shot_id], c.in_frame, c.frames, c.fit) for c in doc.clips]
    tail = doc.duration() - sum(c.frames for c in doc.clips)
    if tail:
        blank = root / "blank.png"
        _slate(blank, SIZES[doc.format], "")
        sources.append((blank, 0, tail, "contain"))
    if not sources:
        raise StudioError("empty_timeline")
    output = root / "visual.mp4"
    cache: dict[tuple[Path, int, int, str], Path] = {}
    lines = []
    total = 0
    for key in sources:
        check()
        source, start, count, fit = key
        if key not in cache:
            dest = root / f"part-{len(cache)}.mp4"
            _video(source, dest, SIZES[doc.format], start, count, fit)
            cache[key] = dest
        path = cache[key]
        total += path.stat().st_size
        if total > MAX_RESULT:
            raise StudioError("delivery_limit", 413)
        # This list contains only names we generated within our private working directory.
        lines.append("file " + path.name)
        lines.append(f"duration {count / FPS:.12f}")
    listing = root / "parts.txt"
    listing.write_text("\n".join(lines) + "\n", encoding="ascii")
    ffmpeg(["-safe", "1", *local_input(listing, "concat"), "-an", "-c:v", "copy", str(output)])
    return output


def _audio(args: list[str], filters: list[str], items: list[Audio], files: dict[str, Path], samples: int) -> None:
    for i, a in enumerate(items):
        args.extend(local_input(files[a.asset_id], "mov"))
        effects = [
            f"atrim=start_sample={a.in_frame * SAMPLES}:end_sample={(a.in_frame + a.frames) * SAMPLES}",
            "asetpts=PTS-STARTPTS",
            f"volume={a.volume / 100:.2f}",
            f"adelay={a.start * SAMPLES}S:all=1",
        ]
        filters.append(f"[{i + 1}:a:0]" + ",".join(effects) + f"[a{i}]")
    refs = "".join(f"[a{i}]" for i in range(len(items)))
    filters.append(refs + f"amix=inputs={len(items)}:duration=longest:normalize=0,apad=whole_len={samples},atrim=end_sample={samples}[out]")


def render(doc: Cut, root: Path, files: dict[str, Path], cards: dict[str, Path], check: _CHECK) -> Path:
    """No implicit audio on a video. An extracted original is an independent placement."""
    video = _visuals(doc, root, files, cards, check)
    check()
    path = root / "review.mp4"
    args = local_input(video, "mov")
    sounds = [a for a in doc.audio if a.volume]
    if len(sounds) > 64:
        raise StudioError("mix_limit", 413)
    if sounds:
        filters: list[str] = []
        _audio(args, filters, sounds, files, doc.duration() * SAMPLES)
        args.extend(["-filter_complex", ";".join(filters), "-map", "0:v:0", "-map", "[out]", "-ar", "48000", "-ac", "2", "-c:a", "aac", "-b:a", "192k"])
    ffmpeg([*args, "-t", f"{doc.duration() / FPS:.10f}", "-c:v", "copy", "-movflags", "+faststart", "-fs", str(MAX_RESULT), str(path)], timeout=300)
    if path.stat().st_size >= MAX_RESULT:
        raise StudioError("delivery_limit", 413)
    info = probe(path, "mov")["streams"]
    if int(info[0].get("nb_frames", -1)) != doc.duration() or (bool(sounds) and len(info) < 2):
        raise StudioError("frame_mismatch", 409)
    return path
