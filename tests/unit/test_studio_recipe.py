"""The compiled unit is one action. Guard the boundary between a recipe and its one-off values."""

import json
from typing import Any

import pytest
from pydantic import ValidationError

from api.media.studio_direction import Direction, Variant
from api.media.studio_protocol import StudioError
from api.media.studio_recipe import BUILTINS, Camera, Controls, Edition, Guided, Package, Rehearse, Titles, path
from api.media.studio_skill_compile import compile_trial, movement, project, verify_trial


def request(source: str, value: str = "", **changes: Any) -> Rehearse:
    data: dict[str, Any] = {"revision_id": "a" * 32, "target_id": "b" * 32, "start": 13, "end": 85, "frame": 20, "language": "zh", "skill": {"source": source, "value": value}}
    return Rehearse.model_validate({**data, **changes})


def test_same_path_across_windows() -> None:
    for duration in range(2, 289):
        move = path((0, 400, 400, 100), (10000, 800, 200, 148))
        one = project(move, Controls(), 13, 13 + duration)
        mirrored = project(move, Controls(reverse=True, mirror=True, strength=50), 5, 5 + duration)
        assert [k.at for k in one] == [13, 12 + duration]
        assert [(k.at, k.x, k.zoom) for k in mirrored] == [(5, 200, 124), (4 + duration, 600, 100)]
    halfway = path((0, 0, 0, 100), (5000, 500, 500, 120), (10000, 900, 900, 220))
    assert [k.at for k in project(halfway, Controls(reverse=True), 10, 14)] == [10, 11, 13]
    with pytest.raises(StudioError, match="skill_collision"):
        project(halfway, Controls(), 0, 2)
    with pytest.raises(StudioError, match="skill_zoom"):
        project(halfway, Controls(strength=150), 0, 24)
    with pytest.raises(ValidationError):
        path((0, 500, 500, 100), (9999, 500, 500, 120))


@pytest.mark.parametrize("key", list(BUILTINS))
def test_single_compiled_shoot_and_no_ambient_authority(key: str) -> None:
    recipe = BUILTINS[key]
    value = "" if isinstance(recipe, Camera) else "one-time-value"
    trial = request(key, value, model_id="d" * 32 if isinstance(recipe, Guided) else None)
    spec = compile_trial(recipe, trial)
    verify_trial(recipe, spec)
    assert spec.calls == int(isinstance(recipe, Guided))
    assert not spec.input_ids()
    assert Direction.model_validate_json(spec.model_dump_json()) == spec
    assert "value" not in spec.persist()["skill"]
    if not isinstance(recipe, Titles):
        assert "one-time-value" not in str(spec.persist())
    else:
        assert spec.text_id == trial.target_id and [v.caption for v in spec.variants] == ["one-time-value · 01", "「one-time-value」", "— one-time-value —"]
    with pytest.raises(StudioError, match="skill_changed"):
        verify_trial(recipe, spec.model_copy(update={"reference_ids": ["c" * 32]}))


def test_keep_legacy_fingerprints_and_reject_extras() -> None:
    legacy = Direction(revision_id="a" * 32, target_id="b" * 32, action="frame", variants=[Variant()])
    assert "skill" not in legacy.model_dump() and "skill" not in legacy.persist()
    saved: dict[str, Any] = {"schema_version": "cairvo-skill/1", "title": "  Slow push ", "recipe": BUILTINS["push"].model_dump()}
    assert Package.model_validate(saved).title == "Slow push"
    for extra in ({"file": "file:///example"}, {"script": "ignored"}, {"schema_version": "cairvo-skill/2"}, {"recipe": {"tool": "camera/2"}}, {"recipe": {**saved["recipe"], "model_id": "e" * 32}}):
        with pytest.raises(ValidationError):
            Package.model_validate({**saved, **extra})
    with pytest.raises(ValidationError):
        Edition.model_validate({"visibility": "team", "model_id": "e" * 32, "package": saved})
    with pytest.raises(StudioError, match="skill_controls"):
        compile_trial(BUILTINS["push"], request("push", "hidden"))
    with pytest.raises(StudioError, match="skill_binding"):
        compile_trial(BUILTINS["choreo"], request("choreo", "go"))


def test_template_has_one_literal_slot_only() -> None:
    for patterns in (["{text}{text}"], ["{text} {name}"], ["{file}"], ["{text}", "{text}"]):
        with pytest.raises(ValidationError):
            Titles(tool="title/1", patterns=patterns)
    recipe = Titles(tool="title/1", patterns=["ONE {text}"])
    title = compile_trial(recipe, request("cover", "{text}"))
    assert title.variants[0].caption == "ONE {text}"
    with pytest.raises(StudioError, match="skill_fit"):
        compile_trial(recipe, request("cover", "字" * 278))


def test_ai_output_is_an_editable_move_not_a_tool_call() -> None:
    points = BUILTINS["push"].model_dump()["points"]
    result = {"label": "穿雾", "points": points}
    assert movement(json.dumps(result), 72) == {"label": "穿雾", "recipe": BUILTINS["push"].model_dump()}
    extra: dict[str, Any]
    for extra in ({"label": ""}, {"points": points[::-1]}, {"points": []}, {"points": [{**points[0], "x": 1001}, points[-1]]}, {"call": "charge"}):
        with pytest.raises(StudioError, match="invalid_proposal"):
            movement(json.dumps({**result, **extra}), 72)
    with pytest.raises(StudioError, match="invalid_proposal"):
        movement(json.dumps(result), 2)


def test_assistant_respects_its_narrower_limits_and_can_hold_for_twelve_frames() -> None:
    hold = path((0, 700, 600, 112), (8842, 700, 600, 136), (10000, 700, 600, 136))
    valid = {"label": "红帆", "points": hold.model_dump()["points"]}
    proposed = movement(json.dumps(valid), 96)
    shot = project(Camera.model_validate(proposed["recipe"]), Controls(), 0, 96)
    assert [p.at for p in shot] == [0, 84, 95]
    # All three examples remain acceptable as personal, manually authored skills.
    long_move = path(*[(n * 2000, 500, 500, 110 + n) for n in range(6)])
    strong_move = path((0, 400, 500, 100), (10000, 800, 500, 201))
    for title, camera in (("红帆", long_move), ("视角", strong_move), ("字" * 36, hold)):
        Package.model_validate({"schema_version": "cairvo-skill/1", "title": title, "recipe": camera})
        with pytest.raises(StudioError, match="invalid_proposal"):
            movement(json.dumps({"label": title, "points": camera.model_dump()["points"]}), 96)


def test_fixed_hold_preserves_timing_when_reusing_a_move() -> None:
    base = path((0, 700, 600, 112), (4421, 700, 600, 121), (8842, 700, 600, 136), (10000, 700, 600, 136))
    assert "hold" not in base.model_dump()
    assert [p.at for p in project(base, Controls(), 0, 72)] == [0, 31, 63, 71]
    protected = Camera.model_validate({**base.model_dump(), "hold": {"edge": "end", "frames": 12}})
    for frames in range(14, 289):
        start, end = 31, 31 + frames
        result = project(protected, Controls(), start, end)
        assert [p.at for p in result] == [start, start + (frames - 12 + 1) // 2, end - 12, end - 1]
        reverse = project(protected, Controls(reverse=True), start, end)
        assert [p.at for p in reverse] == [start + end - 1 - p.at for p in reversed(result)]
    with pytest.raises(StudioError, match="skill_hold_fit"):
        project(protected, Controls(), 0, 12)
    with pytest.raises(StudioError, match="skill_collision"):
        project(protected, Controls(), 0, 13)
    for bad in [None, {"edge": "start", "frames": 12}, {"edge": "end", "frames": 1}, {"edge": "end", "frames": 288}, {"edge": "end", "frames": 12.3}]:
        with pytest.raises(ValidationError):
            Camera.model_validate({**base.model_dump(), "hold": bad})
