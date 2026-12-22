"""Exercise the exporter contract without loading a DCC inside the API process."""

import math

import pytest

from agent.sandbox.production.engine.optics import MissingZoom, validate, yfov


@pytest.mark.parametrize("aspect", [16 / 9, 1, 9 / 16])
def test_vertical_gate_follows_the_projection_used_in_the_web_stage(aspect: float) -> None:
    angle = yfov(aspect, 48)
    assert math.tan(angle / 2) * aspect == pytest.approx(18 / 48)
    assert validate(angle, [angle] * 24, [], []) == 0
    with pytest.raises(MissingZoom):
        validate(angle, [angle, yfov(aspect, 42), angle], [], [])


def test_projection_is_checked_between_keys_and_at_every_frame() -> None:
    timeline = [0.4, 0.45, 0.5, 0.475, 0.45]
    assert validate(0.4, timeline, [0, 2 / 24, 4 / 24], [0.4, 0.5, 0.45]) < 1e-6
    with pytest.raises(ValueError, match="differs"):
        validate(0.4, timeline, [0, 2 / 24, 4 / 24], [0.4, 0.47, 0.45])
    with pytest.raises(ValueError, match="Initial"):
        validate(0.41, timeline, [], [])
    with pytest.raises(ValueError, match="projection"):
        validate(0.4, timeline, [0], [math.nan])


@pytest.mark.parametrize("times", [[0, 0], [0, 2], [0, -1], [0, math.nan], [1 / 24, 0]])
def test_bad_sampler_is_not_eligible_for_legacy_repair(times: list[float]) -> None:
    with pytest.raises(ValueError, match="clock"):
        validate(0.4, [0.4, 0.43], times, [0.4, 0.43])
