"""Draw a new placement guide from geometry only. The sandbox supplies no source bitmap."""

import json
import math
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

S = 2
BG, BOARD, INK, MUTED, DIM = "#11171d", "#171f27", "#e7e9e6", "#96a3ae", "#384650"
FONTS = Path("/usr/share/fonts/truetype/dejavu")
Canvas = tuple[float, float]


def pixel(p: Canvas) -> tuple[int, int]:
    return round(p[0] * S), round(p[1] * S)


def draw() -> None:
    data = json.loads(Path("/input/spec.json").read_bytes())
    layers, selected = data["layers"], data["focus"]
    amber, tint = ("#f7be77", "#4e392a") if data["palette"] == "brass" else ("#6ce4c3", "#223e3b")
    image = Image.new("RGB", (1280 * S, 720 * S), BG)
    ink = ImageDraw.Draw(image)

    def text(at: Canvas, value: str, size: int = 16, color: str = MUTED, *, strong: bool = False, anchor: str = "lt") -> None:
        face = "DejaVuSans-Bold.ttf" if strong else "DejaVuSansMono.ttf"
        ink.text(pixel(at), value, font=ImageFont.truetype(str(FONTS / face), size * S), fill=color, anchor=anchor)

    def line(points: list[Canvas], color: str = DIM, width: float = 1) -> None:
        ink.line([pixel(p) for p in points], fill=color, width=round(width * S), joint="curve")

    def dot(pos: Canvas, r: float, color: str) -> None:
        x, y = pos
        ink.ellipse((pixel((x - r, y - r)), pixel((x + r, y + r))), fill=color)

    def cross(pos: Canvas) -> None:
        x, y = pos
        for r, fill in [(11, BG), (9, amber), (7, BG), (3, amber)]:
            dot(pos, r, fill)
        for j in (-1, 1):
            line([(x + j * 6, y), (x + j * 17, y)], amber)
            line([(x, y + j * 6), (x, y + j * 17)], amber)

    def ticks(x: float, y: float, w: float, h: float, color: str) -> None:
        for tx, a in [(x, 1), (x + w, -1)]:
            for ty, b in [(y, 1), (y + h, -1)]:
                line([(tx + 14 * a, ty), (tx, ty), (tx, ty + 14 * b)], color, 1.5)

    aspect = {"wide": 16 / 9, "square": 1.0, "tall": 9 / 16}[data["format"]]
    w, h = min(780.0, 480 * aspect), min(480.0, 780 / aspect)
    ox, oy = 438 - w / 2, 363 - h / 2
    ink.rectangle((pixel((ox, oy)), pixel((ox + w, oy + h))), fill=BOARD)
    for k in range(1, 12):
        line([(ox + w * k / 12, oy), (ox + w * k / 12, oy + h)], "#202b34")
        line([(ox, oy + h * k / 12), (ox + w, oy + h * k / 12)], "#202b34")
    line([(ox, 363), (ox + w, 363)], DIM)
    line([(438, oy), (438, oy + h)], DIM)
    ticks(ox, oy, w, h, MUTED)
    part = layers[selected]
    pivot = part["pivot"]
    for i in [j for j in range(len(layers)) if j != selected] + [selected]:
        box = layers[i]
        pin = box["pivot"]
        dx, dy = w * box["width"] / 1000, h * box["height"] / 1000
        u, v = pin["x"] / 1000, pin["y"] / 1000
        cx, cy = ox + w * box["x"] / 1000 + u * dx, oy + h * box["y"] / 1000 + v * dy
        rot = math.radians(pin["angle"])
        c, s = math.cos(rot), math.sin(rot)
        polygon = [(cx + (a - u) * dx * c - (b - v) * dy * s, cy + (a - u) * dx * s + (b - v) * dy * c) for a, b in ((0, 0), (1, 0), (1, 1), (0, 1))]
        if i == selected:
            ink.polygon([pixel(vtx) for vtx in polygon], fill=tint)
            line(polygon + [polygon[0]], amber, 2)
            line([polygon[0], polygon[2]], amber, 0.5)
            line([polygon[1], polygon[3]], amber, 0.5)
            cross((cx, cy))
        else:
            line(polygon + [polygon[0]], "#566779")
            dot((cx, cy), 4, "#94acb6")
    # The local view remains legible for parts intentionally placed outside the board.
    ink.rectangle((pixel((863, 92)), pixel((1279, 710))), fill=BG)
    line([(870, 120), (870, 602)])
    text((906, 130), f"PART    /    {selected + 1:02}", 17, amber)
    text((906, 168), "Local pivot", 28, INK, strong=True)
    ratio = aspect * part["width"] / part["height"]
    lw, lh = min(277.0, 172 * ratio), min(172.0, 277 / ratio)
    ax, ay = 1073 - lw / 2, 331 - lh / 2
    ink.rectangle((pixel((ax, ay)), pixel((ax + lw, ay + lh))), fill=tint, outline=amber, width=S)
    ticks(ax, ay, lw, lh, amber)
    px, py = ax + lw * pivot["x"] / 1000, ay + lh * pivot["y"] / 1000
    line([(907, py), (1234, py)], MUTED)
    line([(px, 218), (px, 440)], MUTED)
    cross((px, py))
    for i, (label, val) in enumerate((("X", f"{pivot['x'] / 10:.1f}%"), ("Y", f"{pivot['y'] / 10:.1f}%"), ("ROTATION", f"{pivot['angle']:+}°"))):
        y = 480 + i * 42
        text((906, y), label)
        text((1233, y), val, 19, INK, anchor="rt")
    ink.rectangle((pixel((0, 0)), pixel((1280, 93))), fill=BG)
    text((42, 35), "PIVOT STUDY", 26, INK, strong=True)
    text((1237, 41), f"BOARD   /   {data['format'].upper()}       {len(layers):02} PARTS", 16, anchor="rt")
    line([(42, 87), (1238, 87)])
    ink.rectangle((pixel((0, 629)), pixel((1280, 720))), fill=BG)
    line([(42, 630), (1238, 630)])
    text((42, 665), "CAIRVO   /   REGISTRATION SHEET", 15, INK)
    text((1238, 665), "IMAGE LAYERS     +     CLOCKWISE DEGREES", 15, anchor="rt")
    image.resize((1280, 720), Image.Resampling.LANCZOS).save("/out/plate.png")


if __name__ == "__main__":
    draw()
