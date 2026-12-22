"""Editable two-line end credit. Caption text never enters a filter expression."""

from io import BytesIO
from pathlib import Path
from typing import Any
from unicodedata import combining, east_asian_width

from PIL import Image, ImageDraw, ImageFont

from api.media import studio_codec as codec
from api.media.artwork_pixels import fonts
from api.media.studio_protocol import FPS, SIZES, Format, SceneTitle, StudioError


def balance(font: ImageFont.FreeTypeFont, text: str, limit: int, preferred: int) -> list[str]:
    """Keep the caption near the outer third and prefer intact words."""
    width = font.getlength(text)
    if width <= preferred:
        return [text]
    options = []
    for at in range(1, len(text)):
        a, b = text[:at].rstrip(), text[at:].lstrip()
        if not a or not b or combining(b[0]) or a[-1] in "（【《·" or b[0] in "）】》·，。、；：？！,;:?!.":
            continue
        left, right = font.getlength(a), font.getlength(b)
        if max(left, right) > limit:
            continue
        whole = text[at - 1].isspace() or text[at].isspace() or east_asian_width(text[at]) in ("W", "F")
        # A slightly shorter second line leaves clearance for the shoulders.
        options.append((not whole, abs(left - 1.15 * right), -len(a), [a, b]))
    if options:
        split, _, _, lines = min(options)
        if not split or width > limit:
            return lines
    return [text] if width <= limit else []


def lettering(layout: Format, title: SceneTitle) -> bytes:
    """One version of the transparent master for both the preview and the edit."""
    width, height = SIZES[layout]
    face = next((f for f in fonts().values() if all(ord(c) in f.chars for c in title.name + title.caption)), None)
    if face is None:
        raise StudioError("font_unavailable")
    # Work at double resolution so the fine strokes survive chroma subsampling.
    w, h = width * 2, height * 2
    scale = min(w, h)
    left = round(w * 0.064)
    span = round(w * (0.32 if w > h else 0.66))
    y = round(h * 0.736)
    limit = round(w * (0.50 if w > h else 0.94))
    with Image.new("RGBA", (w, h)) as image:
        ink = ImageDraw.Draw(image)
        for x in range(limit):
            ink.line((x, 0, x, h), fill=(4, 18, 24, int(174 * (1 - (x / limit) ** 1.8) ** 2)))

        def fit(text: str, size: float, lines: int) -> tuple[ImageFont.FreeTypeFont, list[str]]:
            for px in range(round(scale * size), max(7, round(scale * 0.018)), -1):
                font = ImageFont.truetype(face.path, px, index=face.index)
                if lines == 1:
                    if font.getlength(text) <= span:
                        return font, [text]
                elif block := balance(font, text, span, round(0.17 * w) if w > h else span):
                    return font, block
            raise StudioError("title_too_long")

        large, _ = fit(title.name, 0.113, 1)
        small, block = fit(title.caption, 0.036, 2)
        ink.text((left, y - round(scale * 0.05)), title.name, anchor="lb", font=large, fill="#fff3d4", stroke_width=1, stroke_fill="#e5d7b5")
        gold = "#e6b870"
        a = round(scale * 0.009)
        x0 = left + a
        ink.polygon([(x0, y - a), (x0 + a, y), (x0, y + a), (x0 - a, y)], fill=gold)
        ink.ellipse((x0 - 1, y - 1, x0 + 1, y + 1), fill="#4c4331")
        ink.line((x0 + 2 * a, y, x0 + round(scale * 0.18), y), fill=gold, width=max(1, round(scale * 0.002)))
        for i, line in enumerate(block):
            ink.text(
                (left, y + round(scale * 0.039) + int(i * small.size * 1.42)), line.strip(), anchor="lt", font=small, fill="#fff4db", stroke_width=max(1, round(0.0014 * scale)), stroke_fill="#061b24"
            )
        with image.resize((width, height), Image.Resampling.LANCZOS) as layer, BytesIO() as binary:
            layer.save(binary, format="PNG")
            return binary.getvalue()


def composite(root: Path, picture: Path, frames: int, length: int, title: SceneTitle, layout: Format) -> tuple[Path, dict[str, Any]]:
    stream = codec.probe(picture, "mov")["streams"][0]
    png = root / "Title.png"
    plate = root / "Title.mov"
    out = root / "Titled.mp4"
    png.write_bytes(lettering(layout, title))
    start = frames - length
    fade = f",fade=t=in:s=0:n={min(10, length // 3)}:alpha=1" if length >= 6 else ""
    codec.ffmpeg(
        [
            "-loop",
            "1",
            "-framerate",
            str(FPS),
            *codec.local_input(png, "png_pipe"),
            "-frames:v",
            str(length),
            "-vf",
            f"scale={stream['width']}:{stream['height']}:flags=lanczos,format=rgba" + fade + ",format=yuva444p10le",
            "-an",
            "-c:v",
            "prores_ks",
            "-profile:v",
            "4",
            "-alpha_bits",
            "16",
            "-threads",
            "2",
            str(plate),
        ]
    )
    if codec.probe(plate, "mov")["streams"][0].get("nb_frames") != str(length):
        raise StudioError("frame_mismatch", 409)
    # Place the same alpha movie on V2 in OTIO and composite it once for review.
    codec.ffmpeg(
        [
            *codec.local_input(picture, "mov"),
            *codec.local_input(plate, "mov"),
            "-filter_complex",
            f"[1:v]setpts=PTS-STARTPTS+{start}/{FPS}/TB[card];[0:v][card]overlay=eof_action=pass:repeatlast=0:format=yuv420,format=yuv420p[v]",
            "-map",
            "[v]",
            "-an",
            "-c:v",
            "libx264",
            "-threads",
            "2",
            "-preset",
            "fast",
            "-crf",
            # Match the native takes' x264 parameter sets for stream copy.
            "16",
            "-frames:v",
            str(frames),
            "-colorspace",
            "bt709",
            "-color_primaries",
            "bt709",
            "-color_trc",
            "bt709",
            str(out),
        ]
    )
    return out, {"frames": length, "start": start, **title.model_dump()}
