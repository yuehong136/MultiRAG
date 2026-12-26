"""Check the authored field of view against the samples in a Blender-owned GLB."""

import hashlib
import math
from bisect import bisect_right
from pathlib import Path
from typing import Any

POINTER = "/cameras/0/perspective/yfov"
EXT = "KHR_animation_pointer"
EPS = 0.000002
Json = dict[str, Any]


class MissingZoom(ValueError):
    """A legacy take has a static projection despite a variable camera lens."""


def yfov(aspect: float, lens_mm: float) -> float:
    # All stage cameras use a horizontal 36 mm gate and square pixels. Blender's
    # angle_y uses sensor_height, which is not the rendered vertical aperture.
    return 2 * math.atan(18 / (aspect * lens_mm))


def validate(base: float, expected: list[float], times: list[float], values: list[float]) -> float:
    if not expected or len(times) != len(values) or not all(0 < value < math.pi for value in [base, *values, *expected]):
        raise ValueError("Invalid projection")
    if abs(base - expected[0]) > EPS:
        raise ValueError("Initial camera does not match the source")
    if not times:
        error = max(abs(fov - base) for fov in expected)
        if error > EPS:
            raise MissingZoom("Missing camera animation")
        return error
    if not all(math.isfinite(v) and -EPS <= v <= (len(expected) - 1) / 24 + EPS for v in times) or any(a >= b for a, b in zip(times, times[1:])):
        raise ValueError("Invalid camera clock")
    worst = 0.0
    for frame, actual in enumerate(expected):
        t = frame / 24
        index = bisect_right(times, t)
        if index == 0 or index == len(values):
            projection = values[0 if not index else -1]
        else:
            factor = (t - times[index - 1]) / (times[index] - times[index - 1])
            projection = values[index - 1] + (values[index] - values[index - 1]) * factor
        worst = max(worst, abs(projection - actual))
    if worst > EPS:
        raise ValueError("Camera differs from the native samples")
    return worst


def inspect(file: Path, bones: int, aspect: float, lenses: list[float]) -> Json:
    # Use Blender's own glTF reader for buffer offsets, component types and
    # animation pointers. Never follow a URI supplied by a scene.
    from io_scene_gltf2.io.imp.gltf2_io_binary import BinaryData
    from io_scene_gltf2.io.imp.gltf2_io_gltf import glTFImporter

    if file.is_symlink() or not 20 <= file.stat().st_size <= 128 << 20:
        raise ValueError("Invalid GLB")
    reader = glTFImporter(str(file.absolute()), {"import_user_extensions": []})
    reader.read()
    reader.checks()
    doc = reader.data
    if not reader.glb_buffer or any(buffer.uri is not None for buffer in doc.buffers) or any(img.uri is not None for img in doc.images or []):
        raise ValueError("External resources in stage GLB")
    (camera,) = doc.cameras
    if camera.type != "perspective" or abs(camera.perspective.aspect_ratio - aspect) > EPS:
        raise ValueError("Unexpected camera format")
    count = max(len(skin.joints) for skin in doc.skins)
    channels = 0
    times: list[float] = []
    angles: list[float] = []
    for animation in doc.animations or []:
        for channel in animation.channels:
            channels += 1
            target = channel.target
            if target.path != "pointer" or target.extensions[EXT]["pointer"] != POINTER:
                continue
            sampler = animation.samplers[channel.sampler]
            if times or sampler.interpolation not in ("LINEAR", None) or EXT not in doc.extensions_used:
                raise ValueError("Unexpected projection sampler")
            times = [float(t) for (t,) in BinaryData.get_data_from_accessor(reader, sampler.input)]
            angles = [float(v) for (v,) in BinaryData.get_data_from_accessor(reader, sampler.output)]
            if not times:
                raise ValueError("Empty projection track")
    if count != bones or (len(lenses) > 1 and not channels):
        raise ValueError("Incomplete GLB")
    expected = [yfov(aspect, f) for f in lenses]
    error = validate(camera.perspective.yfov, expected, times, angles)
    pictures = sorted(hashlib.sha256(BinaryData.get_image_data(reader, i)).hexdigest() for i in range(len(doc.images or [])))
    return {"joints": count, "channels": channels, "cameras": 1, "glb_bytes": file.stat().st_size, "lens_keys": len(times), "yfov_error": error, "pictures": pictures}
