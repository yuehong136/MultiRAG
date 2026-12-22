"""P9. Only explicitly scoped numerical curves may cross into a draft."""

import json
from typing import Any

import pytest
from pydantic import ValidationError

from api.db.services.studio_planner import context
from api.media.studio_blocking import Performance, Rehearsal, candidate
from api.media.studio_protocol import Clip, Cut, Plan, Shot, StudioError, impact

Json = dict[str, Any]
SHOT, CLIP, COPY = ("a" * 32, "b" * 32, "c" * 32)


def performance() -> Json:
    return {
        "version": "performance/1",
        "rig": "lan/1",
        "frames": 72,
        "look": {"palette": "jade", "scarf": True, "armor": True, "height": 100, "shoulders": 100, "face": 100, "hair": 100},
        "set": "terrace",
        "prop": "left",
        "bind": {"LeftForeArm": {"x": 0, "y": 2, "z": 0, "influence": 18}},
        "pins": ["wristL"],
        "tracks": {"bendL": [{"frame": 0, "value": 16, "ease": "smooth"}, {"frame": 55, "value": 81, "ease": "hold"}], "wristL": [{"frame": 0, "value": -9, "ease": "linear"}]},
    }


def test_placement_owns_rig_and_lock() -> None:
    base = Cut(shots=[Shot(id=SHOT, title="private scene")], clips=[Clip(id=k, shot_id=SHOT, frames=72) for k in [CLIP, COPY]])
    assert "performance" not in base.model_dump_json()
    draft = base.model_copy(deep=True)
    draft.clips[0].performance = Performance.model_validate(performance())
    assert Cut.model_validate_json(draft.model_dump_json()) == draft
    assert [p["id"] for p in impact(base, draft)["placements"]] == [CLIP]
    draft.clips[0].locked = True
    with pytest.raises(StudioError, match="placement_locked"):
        impact(draft, base)


@pytest.mark.parametrize(
    "bad",
    [
        {"rig": "remote"},
        {"bind": {"LeftForeArm": {"x": 31, "y": 1, "z": 1, "influence": 0}}},
        {"pins": ["root", "root"]},
        {"pins": ["camera.url"]},
        {"tracks": {"data": []}},
        {"frames": 55},
        {"frames": False},
        {"frames": 73.3},
        {"tracks": {"turn": [{"frame": 1, "value": 0, "ease": "hold"}] * 2}},
        {"external": "https://example.com"},
    ],
)
def test_reject_invalid_stage(bad: Json) -> None:
    with pytest.raises(ValidationError):
        Performance.model_validate({**performance(), **bad})


def request() -> Rehearsal:
    return Rehearsal(scope="action", source=Performance.model_validate(performance()))


def test_preview_contains_no_other_context() -> None:
    use = Clip(id=CLIP, shot_id=SHOT, frames=72)
    doc = Cut(shots=[Shot(id=SHOT, title="private shot")], clips=[use])
    spec = Plan(revision_id=CLIP, clip_id=CLIP, model_id=SHOT, goal="Lift with a pause", motion=request(), language="en", confirm_one_call=True)
    data = context(spec, doc, {})
    assert data["last_frame"] == 71 and "bendL" in data["controls_min_max_rest_meaning"]
    for omitted in ["private", CLIP, SHOT, "bind", "wristL", "orbit", "look_id", "asset_id"]:
        assert omitted not in str(data)
    use.frames = 62
    with pytest.raises(StudioError, match="invalid_plan"):
        context(spec, doc, {})
    use.locked = True
    with pytest.raises(StudioError, match="placement_locked"):
        context(spec, doc, {})


def cue(channel: str = "liftL", frame: int = 10, value: int = 48) -> Json:
    return {"control": channel, "frame": frame, "value": value, "ease": "smooth"}


def test_generated_points_become_a_patch_only() -> None:
    plan = request()
    current = plan.model_dump()
    result = candidate(json.dumps({"note": "Raise", "cues": [cue(), cue("bendL"), cue(frame=62, value=70)]}), plan)
    assert list(result["tracks"]) == ["liftL", "bendL"]
    assert result["tracks"]["liftL"][-1] == {"frame": 62, "value": 70, "ease": "smooth"}
    assert plan.model_dump() == current


@pytest.mark.parametrize(
    "cues",
    [
        [],
        [cue("wristL")],
        [cue("orbit")],
        [cue("sun")],
        [cue("unknown")],
        [cue(value=164)],
        [cue(frame=72)],
        [cue(), cue()],
        [cue(), cue(frame=3)],
        [{**cue(), "src": "x"}],
        [cue(frame=i) for i in range(33)],
    ],
)
def test_reject_whole_reply_on_any_unauthorized_or_invalid_point(cues: list[Json]) -> None:
    with pytest.raises(StudioError, match="invalid_proposal"):
        candidate(json.dumps({"note": "a", "cues": cues}), request())


def test_local_edit_preserves_smooth_curve_and_restricts_lane_and_frames() -> None:
    from agent.sandbox.production.edits import compose

    initial = performance()
    window = {"start": 24, "end": 48}
    plan = Rehearsal.model_validate({"scope": "action", "source": initial, "window": window, "channels": ["bendL"]})
    context = plan.context("seventh second", "en", 72)
    assert context["first_frame"] == 24 and context["last_frame"] == 47 and context["local_edit"]
    assert set(context["controls_min_max_rest_meaning"]) == {"bendL"}
    for invalid in [cue("bendL", 23), cue("bendL", 48), cue("bendR", 25)]:
        with pytest.raises(StudioError, match="invalid_proposal"):
            candidate(json.dumps({"note": "cue", "cues": [invalid]}), plan)
    change = candidate(json.dumps({"note": "cue", "cues": [cue("bendL", 24), cue("bendL", 36, 89), cue("bendL", 47, 79)]}), plan)
    assert context["match_frames"] == [24, 47]
    assert [p["frame"] for p in context["source_pose_samples"]] == [24, 36, 47]
    assert all(set(p["pose"]) == {"bendL"} for p in context["source_pose_samples"])
    assert change["window"] == window
    assert [(k["frame"], k["value"]) for k in change["tracks"]["bendL"]] == [(24, 42), (36, 89), (47, 77)]
    final = compose(initial, change["tracks"], window)
    assert {k: v for k, v in final.items() if k != "pickups"} == initial
    assert Performance.model_validate(final).model_dump() == final
    replacement = compose(final, {"bendL": [{"frame": 35, "value": 33, "ease": "linear"}]}, window)
    assert len(replacement["pickups"]) == 1
    assert "pickups" not in compose(replacement, change["tracks"], None)
    with pytest.raises(ValueError, match="Overlapping"):
        compose(final, change["tracks"], {"start": 23, "end": 48})
    with pytest.raises(ValidationError):
        Performance.model_validate({**final, "pickups": final["pickups"] * 2})


@pytest.mark.parametrize(
    "bad", [{"channels": []}, {"channels": ["bendL", "bendL"]}, {"channels": ["wristL"]}, {"channels": ["other"]}, {"window": {"start": 28, "end": 28}}, {"window": {"start": 0, "end": 73}}]
)
def test_invalid_region_cannot_expand_to_full_motion(bad: Json) -> None:
    with pytest.raises(ValidationError):
        Rehearsal.model_validate({"scope": "action", "source": performance(), **bad})


@pytest.mark.parametrize(("patch", "code"), [({"control": "wristL"}, "scope"), ({"value": 146}, "value"), ({"frame": 48}, "frame"), ({"frame": 23}, "frame")])
def test_direction_rejects_with_only_a_bounded_diagnostic(patch: Json, code: str) -> None:
    from api.media.studio_blocking import Direction, validate_direction

    source = Performance.model_validate(performance())
    motion = Rehearsal.model_validate({"source": source.model_dump(), "scope": "action", "window": {"start": 24, "end": 48}})
    cue = {"control": "bendL", "frame": 32, "value": 54, "ease": "smooth"}
    proposal = Direction.model_validate({"note": "private-example", "cues": [{**cue, **patch}]})
    with pytest.raises(StudioError) as exc:
        validate_direction(proposal, motion)
    assert str(exc.value) == "invalid_proposal_" + code


def test_pickup_uses_the_existing_overlay_including_negative_half_and_hold() -> None:
    take = performance()
    take["pickups"] = [
        {
            "start": 24,
            "end": 48,
            "tracks": {
                "rollL": [
                    {"frame": 25, "value": -16, "ease": "hold"},
                    {"frame": 32, "value": -15, "ease": "linear"},
                    {"frame": 40, "value": -14, "ease": "linear"},
                    {"frame": 47, "value": 23, "ease": "smooth"},
                ]
            },
        }
    ]
    request = Rehearsal.model_validate({"source": take, "scope": "action", "channels": ["rollL"], "window": {"start": 24, "end": 48}})
    poses = request.context("Hand", "en", 72)["source_pose_samples"]
    assert [o["pose"]["rollL"] for o in poses] == [-16, -14, 23]
    edit = candidate(json.dumps({"note": "open palm", "cues": [cue("rollL", 36, 50)]}), request)
    assert [k["value"] for k in edit["tracks"]["rollL"]] == [-16, 50, 23]


@pytest.mark.parametrize(("start", "end", "edges"), [(0, 8, [7]), (2, 4, []), (3, 4, []), (67, 72, [67]), (0, 72, [])])
def test_short_or_open_ended_pickups(start: int, end: int, edges: list[int]) -> None:
    plan = Rehearsal.model_validate({"source": performance(), "scope": "action", "channels": ["gripL"], "window": {"start": start, "end": end}})
    inside = (start + end) // 2
    edit = candidate(json.dumps({"note": "fingers", "cues": [cue("gripL", inside, 50)]}), plan)
    assert {k["frame"]: k["value"] for k in edit["tracks"]["gripL"]} == {inside: 50, **dict.fromkeys(edges, 24)}
