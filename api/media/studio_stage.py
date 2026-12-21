"""An editorial OpenUSD stage. XY is a normalized image plane, not a solved 3D set."""

import hashlib
import json
from collections.abc import Iterator
from itertools import pairwise
from math import cos, pi
from typing import Any

from api.media.studio_protocol import FPS
from api.media.studio_script import Camera, CameraPoint

Json = dict[str, Any]


def fingerprint(camera: Camera) -> str:
    values = [k.model_dump() for k in camera.keys]
    return hashlib.sha256(json.dumps(values, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _aim(keys: list[CameraPoint], frame: float) -> tuple[float, float, float]:
    for a, b in pairwise(keys):
        if frame <= b.at:
            t = (1 - cos(pi * (frame - a.at) / (b.at - a.at))) * 0.5
            return (a.x + (b.x - a.x) * t, a.y + (b.y - a.y) * t, a.zoom + (b.zoom - a.zoom) * t)
    return float(keys[-1].x), float(keys[-1].y), float(keys[-1].zoom)


def _conform(camera: Camera, frames: int) -> list[CameraPoint]:
    """Keep the same integer key positions as Studio's take-window.resizeKeys."""
    keys = camera.keys
    if frames == 1:
        return [keys[0]]
    result = []
    if frames < len(keys):
        for at in range(frames):
            x, y, zoom = _aim(keys, at * 10000 / (frames - 1))
            result.append(CameraPoint(at=at, x=int(x + 0.5), y=int(y + 0.5), zoom=int(zoom + 0.5)))
        return result
    previous = -1
    for idx, point in enumerate(keys):
        ideal = (point.at * (frames - 1) + 5000) // 10000
        previous = min(frames - len(keys) + idx, max(previous + 1, ideal))
        # This is a frame offset (possibly >10,000), not a normalized library position.
        result.append(point.model_copy(update={"at": previous}))
    return result


def _projection(camera: Camera, frames: int, aspect: float) -> Iterator[tuple[float, float, float]]:
    keys = _conform(camera, frames)
    for i in range(frames):
        x, y, zoom = _aim(keys, float(i))
        height = 100 / zoom
        dx = aspect * (x / 1000 - 0.5) * (1 - height)
        dy = (0.5 - y / 1000) * (1 - height)
        yield dx, dy, height


def samples(camera: Camera, frames: int, aspect: float) -> list[tuple[int, int, int]]:
    """Quantize to millionths of a full image height for the native DCC adapter."""
    return [(round(x * 1_000_000), round(y * 1_000_000), round(h * 1_000_000)) for x, y, h in _projection(camera, frames, aspect)]


def _orthographic(camera: Camera, start: int, frames: int, aspect: float) -> Iterator[str]:
    # One world unit is the full image height. USD filmback units are tenths
    # of a stage unit. x/y control the pan inside the remaining crop margins.
    yield '        def Camera "Reference" {'
    yield '            token projection = "orthographic"'
    yield f'            custom string cairvo:cameraId = "{camera.id}"'
    yield f'            custom string cairvo:version = "{fingerprint(camera)}"'
    yield '            custom token cairvo:purpose = "framingReference"'
    yield '            uniform token[] xformOpOrder = ["xformOp:translate"]'
    yield "            float2 clippingRange = (0.01, 100)"
    samples: list[tuple[str, str, str]] = []
    for dx, dy, height in _projection(camera, frames, aspect):
        samples.append((f"({dx:.9f}, {dy:.9f}, 1)", f"{10 * height * aspect:.9f}", f"{10 * height:.9f}"))
    for idx, attr in enumerate(("double3 xformOp:translate", "float horizontalAperture", "float verticalAperture")):
        yield "            " + attr + ".timeSamples = {"
        yield from (f"                {start + i}: {sample[idx]}," for i, sample in enumerate(samples))
        yield "            }"
    yield "        }"


def stage(sheet: Json, cameras: dict[str, Camera]) -> str:
    # Only validated hex IDs and numeric values enter USDA syntax. Names,
    # notes, source URIs and asset paths never become USD paths or metadata.
    header = f"""#usda 1.0
(
    defaultPrim = "Cairvo"
    startTimeCode = 0
    endTimeCode = {sheet["frames"] - 1}
    timeCodesPerSecond = {FPS}
    framesPerSecond = {FPS}
    metersPerUnit = 1
    upAxis = "Y"
)
def Xform "Cairvo" {{
    custom string cairvo:revisionId = "{sheet["revision_id"]}"
    custom string cairvo:packageId = "{sheet["package_id"]}"
    custom token cairvo:timeRange = "endExclusive"
"""
    rows = [header]
    for row in sheet["clips"]:
        start = row["start"]
        stop = start + row["frames"]
        hidden = '0: "invisible", ' if start else ""
        rows.extend(
            [
                f'    def Xform "Placement_{row["id"]}" {{',
                f'        custom string cairvo:shotId = "{row["shot_id"]}"',
                f'        custom string cairvo:clipId = "{row["id"]}"',
                f'        custom string cairvo:takeId = "{row["take_id"] or ""}"',
                f"        custom int cairvo:inFrame = {row['in_frame']}",
                f"        custom int cairvo:start = {start}",
                f"        custom int cairvo:endExclusive = {stop}",
                f'        token visibility.timeSamples = {{ {hidden}{start}: "inherited", {stop}: "invisible" }}',
            ]
        )
        if row["camera"]:
            rows.extend(_orthographic(cameras[row["camera"]["id"]], start, row["frames"], sheet["width"] / sheet["height"]))
        rows.append("    }")
    return "\n".join([*rows, "}", ""])
