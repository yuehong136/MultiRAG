"""Deterministic local measurements on the *published* review proxy. No semantic identity scores."""

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from PIL import Image, ImageChops, ImageStat

from api.media.studio_codec import ffmpeg, local_input
from api.media.studio_direction import MAX_SECONDS
from api.media.studio_protocol import FPS, StudioError

Json = dict[str, Any]
SIZE = (64, 36)
FRAME = SIZE[0] * SIZE[1] * 3
MAX_COUNT = FPS * MAX_SECONDS


@dataclass(frozen=True, slots=True)
class Signal:
    luma: int
    spread: int
    difference: float


def signal(rgb: bytes) -> list[Signal]:
    if not rgb or len(rgb) % FRAME or len(rgb) > MAX_COUNT * FRAME:
        raise StudioError("invalid_media")
    out = []
    previous = None
    for i in range(0, len(rgb), FRAME):
        image = Image.frombytes("RGB", SIZE, rgb[i : i + FRAME])
        stats = ImageStat.Stat(image.convert("L"))
        difference = sum(ImageStat.Stat(ImageChops.difference(image, previous)).mean) / 3 if previous else 0.0
        out.append(Signal(round(stats.mean[0]), round(stats.stddev[0]), difference))
        previous = image
    return out


def measure(frames: list[Signal], expected: int, moving: bool) -> Json:
    """Group adjacent evidence. Return frame ranges [start,end), not one warning per frame."""
    n = len(frames)
    if not 1 <= n <= MAX_COUNT or not 1 <= expected <= MAX_COUNT:
        raise StudioError("frame_range")
    flags = []

    def record(kind: str, at: int, end: int) -> None:
        flags.append({"kind": kind, "at": at, "end": end})

    def longest(kind: str, mask: list[bool], minimum: int, pad: int = 0) -> None:
        span = best = end = 0
        for i, flag in enumerate(mask):
            span = span + 1 if flag else 0
            if span > best:
                best = span
                end = i + 1
        if best >= minimum:
            record(kind, max(0, end - best - pad), end)

    if n != expected:
        record("length", min(n - 1, expected), n)
    longest("black", [f.luma <= 8 and f.spread <= 8 for f in frames], 1)
    longest("white", [f.luma >= 247 and f.spread <= 8 for f in frames], 1)
    longest("flat", [8 < f.luma < 247 and f.spread <= 3 for f in frames], min(n, 6))
    if moving and n >= FPS:
        longest("freeze", [i > 0 and f.difference < 0.12 for i, f in enumerate(frames)], max(FPS - 1, round(n * 0.66)), 1)
    # Flag an actual single-frame excursion separately from an exposure ramp or an edit boundary.
    pulses = [i for i in range(1, n - 1) if abs(frames[i - 1].luma - frames[i + 1].luma) <= 18 and min(abs(frames[i].luma - frames[k].luma) for k in (i - 1, i + 1)) >= 64]
    if pulses:
        record("flash", pulses[0], pulses[0] + 1)
    elif n > 1:
        peak = max(range(1, n), key=lambda i: frames[i].difference)
        if frames[peak].difference >= 65:
            record("jump", peak, peak + 1)
    # This compact ribbon is for navigation. The detector above reads every decoded frame.
    samples = min(n, 36)
    curve = [frames[round((n - 1) * i / max(1, samples - 1))].luma for i in range(samples)]
    return {"frames": n, "expected": expected, "curve": curve, "flags": sorted(flags, key=lambda f: (f["at"], f["kind"]))}


def analyze(path: Path, video: bool, expected: int, moving: bool) -> Json:
    if not 1 <= expected <= MAX_COUNT:
        raise StudioError("frame_range")
    limit = MAX_COUNT if video else 1
    raw = ffmpeg(
        [
            *local_input(path, "mov" if video else "png_pipe"),
            "-an",
            "-sn",
            "-vf",
            f"scale={SIZE[0]}:{SIZE[1]}:flags=area",
            "-frames:v",
            str(limit),
            "-pix_fmt",
            "rgb24",
            "-threads",
            "1",
            "-f",
            "rawvideo",
            "pipe:1",
        ],
        timeout=30,
    )
    return measure(signal(raw), expected if video else 1, moving and video)
