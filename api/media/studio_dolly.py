"""Fit an opted-in distance-only cue to shot-local camera measurements.

The browser supplies distances, not vertices or scene code. These are editorial
constraints, never proof of visibility or permission to change other channels.
"""

from itertools import pairwise
from math import ceil
from typing import Annotated, Any, Literal

from pydantic import Field

from agent.sandbox.production.engine.curves import sample
from api.media.studio_script import FPS, Strict, StudioError

Json = dict[str, Any]
MIN_CM, MAX_CM = 45, 980
MAX_LENGTH = 144


class Dolly(Strict):
    format: Literal["wide", "tall", "square"]
    minimum_cm: list[Annotated[int, Field(ge=MIN_CM, le=MAX_CM)]] = Field(min_length=3, max_length=MAX_LENGTH)

    def guide(self, first: int) -> Json:
        # The planner only needs a compact outline. Keep exact samples local.
        stride = FPS // 4
        return {
            "meaning": "Minimum camera distance in cm for the sampled head and enabled prop. Each band is [first frame,last frame,maximum required cm].",
            "gate": self.format,
            "bands": [[first + i, first + min(i + stride, len(self.minimum_cm)) - 1, max(self.minimum_cm[i : i + stride])] for i in range(0, len(self.minimum_cm), stride)],
        }


def _reduce(distances: list[int], limits: list[int], first: int, budget: int) -> list[Json]:
    """Only simplify a chord when its intermediate frames still clear the minimum."""
    knots = [0, len(distances) - 1]
    while True:
        peak = 1.0
        split = None
        for a, b in pairwise(knots):
            for i in range(a + 1, b):
                d = distances[a] + (distances[b] - distances[a]) * (i - a) / (b - a)
                violation = limits[i] - d
                # Resolve every safety shortfall before reducing shape error.
                score = MAX_CM + violation if violation > 1e-7 else abs(distances[i] - d)
                if score > peak:
                    peak, split = score, i
        if split is None:
            break
        if len(knots) >= budget:
            if peak > MAX_CM:
                raise StudioError("framing_too_complex")
            break
        knots.append(split)
        knots.sort()
    return [{"frame": first + i, "value": distances[i], "ease": "linear" if i < knots[-1] else "hold"} for i in knots]


def fit(row: list[Json], guide: Dolly, first: int, joins: list[int], budget: int) -> tuple[list[Json], Json]:
    """Preserve a safe proposal exactly. Otherwise ease each correction across up to half a second on either side."""
    limits = guide.minimum_cm
    original = [sample(row, first + i) for i in range(len(limits))]
    missing = [max(0.0, low - v) for low, v in zip(limits, original, strict=True)]
    changed = sum(v > 1e-7 for v in missing)
    result = row
    if changed:
        left = first in joins
        right = (first + len(limits) - 1) in joins
        extra = [0.0] * len(original)
        for i, amount in enumerate(missing):
            if amount <= 1e-7:
                continue
            radius = FPS // 2
            for j in range(max(0, i - radius + 1), min(len(limits), i + radius)):
                width = min(radius, i) if j < i and left else min(radius, len(limits) - 1 - i) if j > i and right else radius
                t = 1 - abs(i - j) / width
                extra[j] = max(extra[j], amount * t * t * (3 - 2 * t))
        target = [min(MAX_CM, max(low, ceil(v + lift - 1e-7))) for low, v, lift in zip(limits, original, extra, strict=True)]
        result = _reduce(target, limits, first, budget)
    applied = [sample(result, first + i) for i in range(len(limits))]
    if any(v < low - 1e-7 for low, v in zip(limits, applied, strict=True)) or any(applied[f - first] != original[f - first] for f in joins):
        raise StudioError("framing_infeasible")
    return result, {
        "frames": len(limits),
        "under": changed,
        "lift_cm": ceil(max(0.0, max(a - b for a, b in zip(applied, original, strict=True))) - 1e-7),
        "peak_cm": max(limits),
    }
