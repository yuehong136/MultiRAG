"""Render immutable normalized media. Frame k maps to [2000*k, 2000*(k+1)) at 48 kHz."""

from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from api.media.artwork_pixels import fonts
from api.media.studio_codec import ffmpeg, local_input, probe
from api.media.studio_mix import needs_premix, premix
from api.media.studio_protocol import FPS, SIZES, Cut, StudioError
from api.media.studio_script import RATE
from api.media.studio_script import TICK as SAMPLES
from api.media.studio_sound import Sound, captions, sounds

MAX_RESULT = 512 * 1024**2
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


def framing(size: tuple[int, int], fit: str, crop: int = 500) -> str:
    w, h = size
    layout = "increase:force_divisible_by=2,crop=" + f"{w}:{h}" if fit == "cover" else f"decrease:force_divisible_by=2,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:black"
    if crop != 500:
        if fit != "cover" or type(crop) is not int or not 0 <= crop <= 1000:
            raise StudioError("camera_crop_fit")
        # After cover, only the overflowing axis moves. Use the same proportion of
        # excess width or height as CSS object-position on the proxy.
        layout += f":(iw-ow)*{crop}/1000:(ih-oh)*{crop}/1000"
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


def visuals(doc: Cut, root: Path, files: dict[str, Path], cards: dict[str, Path], check: _CHECK, *, parts: list[Path] | None = None) -> Path:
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
        if parts is not None and len(parts) < len(doc.clips):
            parts.append(path)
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


def _audio(args: list[str], filters: list[str], items: list[Sound], files: dict[str, Path], samples: int) -> None:
    for i, a in enumerate(items):
        args.extend(local_input(files[a.asset_id], "mov"))
        effects = [
            f"atrim=start_sample={a.offset}:end_sample={a.offset + a.samples}",
            "asetpts=PTS-STARTPTS",
            f"volume={a.volume / 100:.2f}",
            f"adelay={a.start}S:all=1",
        ]
        filters.append(f"[{i + 1}:a:0]" + ",".join(effects) + f"[a{i}]")
    refs = "".join(f"[a{i}]" for i in range(len(items)))
    filters.append(refs + f"amix=inputs={len(items)}:duration=longest:normalize=0,apad=whole_len={samples},atrim=end_sample={samples}[out]")


def render(doc: Cut, root: Path, files: dict[str, Path], cards: dict[str, Path], check: _CHECK, *, parts: list[Path] | None = None) -> Path:
    """No implicit audio on a video. An extracted original is an independent placement."""
    return finish_audio(doc, root, files, check, visuals(doc, root, files, cards, check, parts=parts))


def finish_audio(doc: Cut, root: Path, files: dict[str, Path], check: _CHECK, video: Path) -> Path:
    """Apply the same frame-exact audio and caption mix to an already composed picture."""
    check()
    path = root / "review.mp4"
    args = local_input(video, "mov")
    mix = sounds(doc)
    with ExitStack() as stack:
        samples = doc.duration() * SAMPLES
        filters: list[str] = []
        inputs = len(mix)
        if needs_premix(mix):
            pcm = stack.enter_context(premix(root, mix, files, samples, check))
            args.extend(["-ar", str(RATE), "-ac", "2", *local_input(pcm, "f32le")])
            inputs = 1
        elif mix:
            _audio(args, filters, mix, files, samples)
        _mux(root, args, filters, inputs, doc, path)
    if path.stat().st_size >= MAX_RESULT:
        raise StudioError("delivery_limit", 413)
    info = probe(path, "mov")["streams"]
    if int(info[0].get("nb_frames", -1)) != doc.duration() or bool(mix) != any(i["codec_type"] == "audio" for i in info) or bool(captions(doc)) != any(i["codec_type"] == "subtitle" for i in info):
        raise StudioError("frame_mismatch", 409)
    return path


def _mux(root: Path, args: list[str], filters: list[str], inputs: int, doc: Cut, path: Path) -> None:
    text = captions(doc)
    if text:
        sidecar = root / "captions.srt"
        sidecar.write_text(text, encoding="utf-8")
        args.extend(local_input(sidecar, "srt"))
    if filters:
        args.extend(["-filter_complex", ";".join(filters)])
    args.extend(["-map", "0:v:0"])
    if inputs:
        args.extend(["-map", "[out]" if filters else "1:a:0", "-ar", str(RATE), "-ac", "2", "-c:a", "aac", "-b:a", "192k"])
    if text:
        args.extend(["-map", f"{inputs + 1}:s:0", "-c:s", "mov_text", "-disposition:s:0", "default"])
    ffmpeg([*args, "-t", f"{doc.duration() / FPS:.10f}", "-c:v", "copy", "-movflags", "+faststart", "-fs", str(MAX_RESULT), str(path)], timeout=300)
