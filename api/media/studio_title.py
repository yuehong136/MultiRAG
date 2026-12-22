"""Editable two-line end credit. Caption text never enters a filter expression."""

from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont

from api.media import studio_codec as codec
from api.media.artwork_pixels import fonts
from api.media.studio_protocol import FPS, SceneTitle, StudioError


def lettering(path: Path, width: int, height: int, title: SceneTitle) -> None:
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
                block = [""]
                for c in text:
                    if ink.textlength(block[-1] + c, font=font) > span:
                        block.append("")
                    block[-1] += c
                if len(block) <= lines and (lines == 1 or len(block) == 1 or len(block[-1]) > 1):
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
            ink.text((left, y + round(scale * 0.039) + int(i * small.size * 1.42)), line.strip(), anchor="lt", font=small, fill="#fff4db")
        with image.resize((width, height), Image.Resampling.LANCZOS) as layer:
            layer.save(path, format="PNG")


def composite(root: Path, picture: Path, frames: int, length: int, title: SceneTitle) -> tuple[Path, dict[str, Any]]:
    stream = codec.probe(picture, "mov")["streams"][0]
    png = root / "Title.png"
    plate = root / "Title.mov"
    out = root / "Titled.mp4"
    lettering(png, stream["width"], stream["height"], title)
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
            "format=rgba" + fade + ",format=yuva444p10le",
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
            f"[1:v]setpts=PTS-STARTPTS+{start}/{FPS}/TB[card];[0:v][card]overlay=eof_action=pass:repeatlast=0:format=auto,format=yuv420p[v]",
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
            "15",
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
