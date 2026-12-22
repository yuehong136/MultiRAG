"""One visual coordinate system for the contact frame, masked replacement and delivery."""

from dataclasses import dataclass
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageOps

from api.media import edit_pixels
from api.media.artwork_pixels import PixelError, png
from api.media.studio_codec import MAX_UPLOAD, ffmpeg, local_input, photo, probe
from api.media.studio_direction import Direction, Target
from api.media.studio_protocol import FPS, StudioError
from api.media.studio_render import framing
from common.image_providers import InputImage
from common.video_protocol import FirstFrame, VideoSpec


@dataclass(frozen=True, slots=True)
class Footage:
    """A normalized cut proxy, or the unflattened source of an individual board layer."""

    target: Target
    file: Path
    video: bool

    def source(self, frame: int, *, repeat: bool = False) -> list[str]:
        if not 0 <= frame < self.target.length:
            raise StudioError("frame_range")
        if self.video:
            return ["-ss", f"{(self.target.offset + frame) / FPS:.9f}", *local_input(self.file, "mov")]
        loop = ["-loop", "1", "-framerate", str(FPS)] if repeat else []
        return [*loop, *local_input(self.file, "png_pipe")]

    def still(self, frame: int) -> bytes:
        source = self.source(frame)
        if self.target.track == "board":
            with photo(self.file) as im:
                return png(im)
        # A still already matching the monitor must not lose hidden RGB or shift
        # colours via a YUV round trip when it goes through a protected edit.
        if not self.video:
            with photo(self.file) as im:
                if im.size == self.target.size and im.getchannel("A").getextrema() == (255, 255):
                    return png(im)
        return ffmpeg([*source, "-an", "-vf", framing(self.target.size, self.target.fit) + ",format=rgba", "-frames:v", "1", "-f", "image2pipe", "-vcodec", "png", "pipe:1"])


def image_parts(source: Footage, spec: Direction, provider: str) -> edit_pixels.Parts:
    try:
        return edit_pixels.prepare(spec.task(), provider, InputImage(source.still(spec.frame), "image/png", "project.png"))
    except PixelError as exc:
        raise StudioError(str(exc)) from None


def reference(file: Path, size: tuple[int, int] | None = None) -> bytes:
    with photo(file) as raw:
        if size:
            with ImageOps.fit(raw, size, Image.Resampling.LANCZOS) as framed:
                return png(framed)
        raw.thumbnail((1536, 1536), Image.Resampling.LANCZOS)
        if min(raw.size) < 15:
            raise StudioError("invalid_reference")
        return png(raw)


def video_spec(source: Footage, spec: Direction, files: dict[str, Path]) -> VideoSpec:
    size = source.target.size

    def wrap(data: bytes) -> FirstFrame:
        return FirstFrame(data, "image/png")

    first = wrap(reference(files[spec.first_id], size) if spec.first_id else source.still(spec.frame))
    last = wrap(reference(files[spec.last_id], size)) if spec.last_id else wrap(source.still(spec.end - 1)) if spec.use_last else None
    refs: tuple[FirstFrame, ...] = ()
    if spec.reference_ids:
        refs = (first, *(wrap(reference(files[k])) for k in spec.reference_ids))
        for ref in refs:
            with Image.open(BytesIO(ref.data)) as im:
                if min(im.size) < 300 or max(im.size) > 2.5 * min(im.size):
                    raise StudioError("invalid_reference")
    return VideoSpec(spec.variants[0].prompt, spec.seconds, "1280x720" if size[0] > size[1] else "720x1280", None if refs else first, last, refs, spec.resolution, False)


def _movie(args: list[str], filters: list[str], frames: int, dest: Path) -> None:
    ffmpeg(
        [
            *args,
            *filters,
            "-an",
            "-map_metadata",
            "-1",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-threads",
            "2",
            "-preset",
            "veryfast",
            "-crf",
            "17",
            "-g",
            str(FPS),
            "-frames:v",
            str(frames),
            "-fs",
            str(MAX_UPLOAD),
            "-movflags",
            "+faststart",
            str(dest),
        ]
    )
    if dest.stat().st_size >= MAX_UPLOAD or int(probe(dest, "mov")["streams"][0].get("nb_frames", -1)) != frames:
        raise StudioError("frame_mismatch", 409)


def curve(spec: Direction, field: str, scale: int) -> str:
    # Only validated numeric values enter the graph. Piecewise cosine eases
    # meet at exact integer frame centres with zero velocity on both sides.
    def value(index: int) -> float:
        return float(getattr(spec.keys[index], field)) / scale

    expr = str(value(-1))
    for i in reversed(range(len(spec.keys) - 1)):
        a, b = spec.keys[i].at - spec.start, spec.keys[i + 1].at - spec.start
        ratio = f"(1-cos(PI*(on-{a})/{b - a}))*0.5"
        expr = f"if(lt(on,{b}),{value(i)}+({value(i + 1) - value(i)})*{ratio},{expr})"
    return expr


def camera(source: Footage, spec: Direction, dest: Path) -> None:
    w, h = source.target.size
    conform = framing((w, h), source.target.fit, spec.crop)
    z, x, y = curve(spec, "zoom", 100), curve(spec, "x", 1000), curve(spec, "y", 1000)
    path = f"{conform},scale=iw*2:ih*2,format=yuv444p,zoompan=z='{z}':x='(iw-iw/zoom)*({x})':y='(ih-ih/zoom)*({y})':d=1:s={w}x{h}:fps={FPS}"
    _movie(source.source(spec.start, repeat=True), ["-vf", path], spec.frames, dest)


def _selection(spec: Direction, size: tuple[int, int]) -> Image.Image:
    try:
        with edit_pixels.mask(spec.task(), size, size) as area:
            return edit_pixels._inner_fade(area, spec.feather) if spec.feather else area.copy()
    except PixelError as exc:
        raise StudioError(str(exc)) from None


def check_mask(spec: Direction, size: tuple[int, int]) -> int:
    with _selection(spec, size) as alpha:
        return sum(alpha.histogram()[1:])


def conform(source: Footage, spec: Direction, change: Path, frames: int, dest: Path) -> None:
    """Fit the whole generated performance into the selected interval without ripple.

    With a fixed matte the original continues playing outside the selection.
    A zero frame count denotes a held patch for a moving source, never a video.
    """
    size = source.target.size
    if frames:
        if frames < 2 or spec.frames < 2:
            raise StudioError("source_too_short")
        args = local_input(change, "mov")
        adjusted = f"settb=1/2400000,setpts=N*100000*{spec.frames - 1}/{frames - 1},fps={FPS}:round=up,tpad=stop_mode=clone:stop=2"
    else:
        args = ["-loop", "1", "-framerate", str(FPS), *local_input(change, "png_pipe")]
        adjusted = "null"
    filters = f"{framing(size, 'cover')},{adjusted}"
    if spec.mode != "mask":
        _movie(args, ["-vf", filters], spec.frames, dest)
        return
    mask = dest.with_suffix(".matte.png")
    with _selection(spec, size) as alpha:
        alpha.save(mask)
    inputs = [*args, *source.source(spec.start, repeat=True), "-loop", "1", "-framerate", str(FPS), *local_input(mask, "png_pipe")]
    merged = (
        f"[0:v]{filters},format=gbrp,setpts=PTS-STARTPTS[patch];"
        f"[1:v]{framing(size, source.target.fit)},format=gbrp,setpts=PTS-STARTPTS[base];"
        "[2:v]format=gbrp[matte];[base][patch][matte]maskedmerge[out]"
    )
    _movie(inputs, ["-filter_complex", merged, "-map", "[out]"], spec.frames, dest)
