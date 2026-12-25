"""Movements stay editable, bounded and body-local across takes."""

from copy import deepcopy
from typing import Any, Literal, get_args

import pytest
from pydantic import ValidationError

from agent.sandbox.production.anchors import LEGS
from agent.sandbox.production.edits import compose
from agent.sandbox.production.engine.curves import evaluate
from agent.sandbox.production.phrases import Action, Score, retime
from api.media.studio_blocking import BODY, CONTROLS, REST, Performance
from api.media.studio_moves import Movement, Preview, preview
from api.media.studio_protocol import Cut, StudioError

Json = dict[str, Any]


def actor(frames: int = 120) -> Json:
    return {
        "version": "performance/1",
        "rig": "person/2",
        "frames": frames,
        "look": {"height": 100, "palette": "jade", "face": 100, "hair": 100, "shoulders": 100, "scarf": True, "armor": True},
        "set": "terrace",
        "prop": "left",
        "pins": ["lens"],
        "bind": {},
        "tracks": {"lens": [{"frame": 0, "value": 50, "ease": "smooth"}]},
    }


def score(action: Action, beat: int = 27) -> Score:
    return Score(action=action, travel_cm=80, beat=beat, strength=90, lead="L", facing=12, accents=[])


def perform(action: Action, frames: int = 120, beat: int = 27) -> Json:
    return preview(Preview(source=Performance.model_validate(actor(frames)), preset=score(action, beat)))


def asset(take: Json) -> Movement:
    return Movement.model_validate(
        {
            "id": "a" * 32,
            "name": "Library",
            "frames": take["frames"],
            "height": take["look"]["height"],
            "rig": take["rig"],
            "tracks": {k: v for k, v in take["tracks"].items() if k in BODY},
            "pickups": take.get("pickups", []),
            "contacts": take.get("contacts"),
        }
    )


@pytest.mark.parametrize("action", get_args(Action))
@pytest.mark.parametrize(("frames", "beat"), [(36, 24), (48, 78), (120, 27), (144, 53)])
def test_every_preset_is_bounded(action: Action, frames: int, beat: int) -> None:
    take = perform(action, frames, beat)
    assert take["tracks"]["lens"] == actor()["tracks"]["lens"]
    for key in ("pins", "bind", "look", "prop", "set"):
        assert take[key] == actor()[key]
    shelf = asset(take)
    doc = Cut(motions=[shelf])
    assert Cut.model_validate_json(doc.model_dump_json()) == doc
    assert set(shelf.tracks) <= BODY
    assert "motions" not in Cut().model_dump()
    with pytest.raises(ValidationError):
        Cut(motions=[shelf, shelf])


def test_retarget_time_body_size_and_mirror_without_camera_or_source_pins() -> None:
    src = perform("cross")
    target = actor(84)
    target["look"].update(height=108, scarf=False)
    target.update(rig="another/8", set="eclipse", pins=["wristR", "lens"])
    req = Preview(source=Performance.model_validate(target), movement=asset(src), mirror=True)
    with pytest.raises(StudioError, match="motion_infeasible"):
        preview(req)
    req.source.pins = ["lens"]
    result = preview(req)
    assert result["rig"] == "another/8" and result["look"]["height"] == 108
    assert result["tracks"]["depth"][0]["value"] == -86
    assert result["tracks"]["lens"] == target["tracks"]["lens"]
    assert result["contacts"]["floor"]["R"][-1]["end"] == 84
    assert result["prop"] == "right"
    assert result["contacts"]["grasp"]["x"] == -src["contacts"]["grasp"]["x"]
    assert result["contacts"]["grasp"]["y"] == src["contacts"]["grasp"]["y"]
    req.region = "upper"
    upper = preview(req)
    assert "floor" not in upper["contacts"] and not LEGS.intersection(upper["tracks"])
    assert upper["prop"] == "right"
    req.region = "lower"
    lower = preview(req)
    assert "grasp" not in lower["contacts"] and lower["prop"] == "left"
    assert "liftR" not in lower["tracks"]


def test_contact_boundaries_and_library_validation() -> None:
    source = perform("cross")
    for key, value in (("prop", "right"), ("frames", 119), ("frames", 145)):
        with pytest.raises(ValidationError):
            Performance.model_validate({**source, key: value})
    for key, value in (("x", 3000), ("touch", 120), ("lift", 1), ("path", "no")):
        bad = deepcopy(source)
        bad["contacts"]["grasp"][key] = value
        with pytest.raises(ValidationError):
            Performance.model_validate(bad)
    bad = deepcopy(source)
    bad["contacts"]["floor"]["L"][0]["end"] = 0
    with pytest.raises(ValidationError):
        Performance.model_validate(bad)
    with pytest.raises(ValidationError):
        Movement.model_validate({**asset(source).model_dump(), "tracks": source["tracks"]})
    with pytest.raises(StudioError):
        preview(Preview(source=Performance.model_validate({**actor(), "pins": ["kneeL"]}), preset=score("walk")))


def test_second_seven_retime_preserves_surrounding_frames_and_other_lanes() -> None:
    source = perform("collect")
    window = {"start": 24, "end": 48}
    original = deepcopy(source)
    limits = {k: list(v[:2]) for k, v in CONTROLS.items()}
    patch = retime(source, 6, window, limits, REST)
    changed = compose(source, patch["tracks"], window, patch["contacts"])
    Performance.model_validate(changed)
    assert original == source
    assert changed["contacts"]["grasp"]["touch"] == source["contacts"]["grasp"]["touch"] + 6
    assert changed["tracks"] == source["tracks"]
    assert changed["contacts"]["floor"] == source["contacts"]["floor"]
    assert all(name.endswith("L") for name in patch["tracks"])
    for f in range(120):
        if f < 24 or f >= 48:
            assert evaluate(changed, f, REST) == evaluate(source, f, REST)
    for delay in (0, -20, 22):
        with pytest.raises(ValueError):
            retime(source, delay, window, limits, REST)
    del limits["gripL"]
    with pytest.raises(ValueError):
        retime(source, 4, window, limits, REST)


def test_cut_preserves_reference_clock_on_mirror_and_refit() -> None:
    src = perform("collect")
    src["contacts"]["clock"] = {"span": 120, "ticks": list(range(20, 100))}
    src["frames"] = 80
    for k, keys in src["tracks"].items():
        src["tracks"][k] = [v for v in keys if v["frame"] < 80]
    with pytest.raises(ValidationError):
        Performance.model_validate({**src, "frames": 81})
    source = asset(src)
    target = Performance.model_validate(actor(40))
    new = preview(Preview(source=target, movement=source, mirror=True))
    c = new["contacts"]
    assert c["clock"]["ticks"][0] == 20 and c["clock"]["ticks"][-1] == 99
    assert c["grasp"]["side"] == "R" and c["grasp"]["touch"] == 32
    assert c["floor"]["R"][-1]["end"] == 120
    with pytest.raises(StudioError):
        preview(Preview(source=target, movement=source, region="lower"))


def sample_pose() -> list[int]:
    row = [0, 960, 0, 0, 1440, 0, 0, 1580, 0]
    for d in (1, -1):
        row.extend([d * 210, 1390, 0, d * 239, 1120, 15, d * 239, 868, 64, d * 90, 900, 0, d * 97, 475, 28, d * 101, 60, 0, d * 101, 21, 135])
    return row


@pytest.mark.parametrize("action", ["approach", "collect"])
@pytest.mark.parametrize("region", ["upper", "body", "lower"])
def test_body_only_motion_keeps_existing_world_prop_and_handoff(action: Action, region: str) -> None:
    from api.media.studio_moves import Mapping, retarget

    origin = perform(action)
    pos = origin["contacts"]["grasp"]
    # There is no prop information in a BVH skeleton. Even a mirrored import
    # must not move a standing prop from its pedestal into the actor's hand.
    joints = {"version": "joints/1", "samples": [sample_pose(), sample_pose()]}
    mapped = retarget(Mapping.model_validate({"source": origin, "joints": joints, "region": region, "mirror": True}))
    assert mapped["draft"]["contacts"]["grasp"] == pos
    assert mapped["draft"]["prop"] == origin["prop"]
    assert mapped["draft"]["tracks"]["lens"] == origin["tracks"]["lens"]
    if region == "upper":
        assert mapped["draft"]["contacts"]["floor"] == origin["contacts"]["floor"]
    if region == "body":
        source = asset(perform("salute"))
        restored = preview(Preview(source=Performance.model_validate(origin), movement=source))
        assert restored["contacts"]["grasp"] == pos


def test_rebase_static_world_grip_across_contact_clocks_but_never_lose_a_timed_handoff() -> None:
    clip = perform("walk")
    clip["contacts"]["clock"] = {"span": 120, "ticks": list(range(120))}
    shelf = asset(clip)
    origin = perform("approach", frames=72)
    result = preview(Preview(source=Performance.model_validate(origin), movement=shelf))
    assert result["contacts"]["grasp"] == {**origin["contacts"]["grasp"], "start": 120, "touch": 120, "lift": 120, "end": 120}
    roundtrip = preview(Preview(source=Performance.model_validate(result), movement=asset(perform("walk"))))
    assert roundtrip["contacts"]["grasp"] == origin["contacts"]["grasp"]
    with pytest.raises(StudioError):
        preview(Preview(source=Performance.model_validate(perform("collect")), movement=shelf))


@pytest.mark.parametrize("alignment, frame", [("start", 0), ("end", 119)])
@pytest.mark.parametrize("mirror", [True, False])
def test_root_placement_translates_both_feet_and_entire_trajectory_only(alignment: str, frame: int, mirror: bool) -> None:
    from api.media.studio_moves import Mapping, retarget

    origin = perform("approach")
    origin["tracks"]["shift"] = [{"frame": 0, "value": -18, "ease": "linear"}, {"frame": 119, "value": 23, "ease": "linear"}]
    first = sample_pose()
    last = first.copy()
    last[0], last[2] = 12, 35
    spec = {"source": origin, "joints": {"version": "joints/1", "samples": [first, last]}, "mirror": mirror}
    raw = retarget(Mapping.model_validate(spec))["draft"]
    result = retarget(Mapping.model_validate({**spec, "alignment": alignment}))["draft"]
    assert result["contacts"]["grasp"] == origin["contacts"]["grasp"]
    assert result["tracks"]["lens"] == origin["tracks"]["lens"]
    for k, axis in (("shift", "x"), ("depth", "z")):
        dest = evaluate(origin, frame, REST)[k]
        offset = dest - evaluate(raw, frame, REST)[k]
        assert evaluate(result, frame, REST)[k] == dest
        for f in (0, 58, 119):
            assert evaluate(result, f, REST)[k] == pytest.approx(evaluate(raw, f, REST)[k] + offset)
        for side in "LR":
            assert result["contacts"]["floor"][side][0][axis] == raw["contacts"]["floor"][side][0][axis] + offset * 10


def test_align_library_trajectory_preserves_range_and_refuses_pinned_or_out_of_bounds_steps() -> None:
    moving = asset(perform("walk"))
    origin = actor(86)
    origin["tracks"]["depth"] = [{"frame": 0, "value": 40, "ease": "smooth"}]
    request = Preview(source=Performance.model_validate(origin), movement=moving, alignment="end")
    assert evaluate(preview(request), 85, REST)["depth"] == 40
    with pytest.raises(ValidationError):
        Preview(source=request.source, movement=moving, region="upper", alignment="end")
    request.source.pins = ["kneeL"]
    with pytest.raises(StudioError):
        preview(request)
    origin["tracks"]["depth"][0]["value"] = -172
    with pytest.raises(StudioError):
        preview(Preview(source=Performance.model_validate(origin), movement=moving, alignment="end"))


ARM = ("lift", "open", "swivel", "bend")


def raised_arms() -> Json:
    """Both hands come up in front of the chest, the left one higher."""
    rest = sample_pose()
    high = rest.copy()
    high[12:18] = [239, 1280, 238, 239, 1510, 338]
    high[33:39] = [-239, 1200, 190, -239, 1330, 340]
    return {"version": "joints/1", "samples": [rest, high, high, rest]}


def take_over(source: Json, **options: Any) -> Json:
    from api.media.studio_moves import Mapping, retarget

    return retarget(Mapping.model_validate({"source": source, "joints": raised_arms(), **options}))


def changed(before: Json, after: Json) -> dict[int, set[str]]:
    """Which controls moved in which frames, read back the way the renderer reads them."""
    frames = range(before["frames"])
    poses = ((f, evaluate(before, f, REST), evaluate(after, f, REST)) for f in frames)
    return {f: moved for f, a, b in poses if (moved := {k for k in REST if a[k] != b[k]})}


@pytest.mark.parametrize("mirror", [False, True])
@pytest.mark.parametrize(("region", "sides"), [("arm_l", "L"), ("arm_r", "R"), ("upper", "LR")])
@pytest.mark.parametrize("window", [(0, 40), (50, 90), (96, 120)])
def test_a_part_is_taken_over_only_inside_its_window(window: tuple[int, int], region: str, sides: str, mirror: bool) -> None:
    source = perform("walk")
    original = deepcopy(source)
    start, end = window
    result = take_over(source, region=region, window={"start": start, "end": end}, mirror=mirror)
    draft = result["draft"]
    assert source == original and result["kept"] == [] and result["ground"] == "omitted"
    allowed = {k + s for k in ARM for s in sides} | ({"bow", "lean", "twist"} if region == "upper" else set())
    moved = changed(source, draft)
    assert moved and all(start <= f < end and keys <= allowed for f, keys in moved.items())
    assert {k: draft[k] for k in draft if k != "pickups"} == source, "The curves, contacts, camera and prop of the shot are not rewritten"
    # The take eases in from the pose of the shot, except at the cut itself.
    for f in (start, end):
        if 0 < f < 120:
            step = {k: abs(evaluate(draft, f, REST)[k] - evaluate(draft, f - 1, REST)[k]) for k in allowed}
            assert max(step.values()) < 8


def test_the_mirrored_arm_plays_the_other_side_of_the_source() -> None:
    whole = {"start": 0, "end": 120}
    left = take_over(actor(), region="arm_l", window=whole)["draft"]
    crossed = take_over(actor(), region="arm_r", window=whole, mirror=True)["draft"]
    for f in (0, 40, 77, 119):
        assert evaluate(left, f, REST)["liftL"] == evaluate(crossed, f, REST)["liftR"]
    assert take_over(actor(), region="arm_l") == take_over(actor(), region="arm_l", window=whole)
    assert "pickups" not in left and evaluate(left, 60, REST)["bendL"] > 80


def test_frames_marked_to_keep_and_a_handoff_stay_exactly_as_directed() -> None:
    source = perform("cross")
    grip = source["contacts"]["grasp"]
    assert grip["side"] == "L" and grip["start"] < grip["end"]
    result = take_over(source, region="arm_l", keep=[{"start": 20, "end": 30}])
    assert result["kept"] == [{"start": 20, "end": 30, "why": "asked"}, {"start": grip["start"], "end": grip["end"], "why": "grip"}]
    moved = changed(source, result["draft"])
    assert moved and not moved.keys() & {*range(20, 30), *range(grip["start"], grip["end"])}
    assert result["draft"]["contacts"] == source["contacts"]
    # The free hand is not part of the handoff.
    assert take_over(source, region="arm_r")["kept"] == []
    # A gap too short to ease into and out of is left alone and reported.
    near = take_over(source, region="arm_r", keep=[{"start": 20, "end": 30}, {"start": 41, "end": 46}])
    assert {"start": 30, "end": 41, "why": "short"} in near["kept"]
    # Locking part of the arm does not give up the handoff.
    source["pins"] = ["lens", "bendL"]
    assert take_over(source, region="arm_l")["kept"] == [{"start": grip["start"], "end": grip["end"], "why": "grip"}]
    for window in ({"start": grip["start"], "end": grip["end"]}, {"start": 0, "end": 1}):
        with pytest.raises(StudioError, match="takeover_empty"):
            take_over(source, region="arm_l", window=window)


def test_a_cropped_handoff_is_held_on_its_own_clock() -> None:
    source = perform("collect")
    grip = source["contacts"]["grasp"]
    source["frames"] = 80
    source["contacts"]["clock"] = {"span": 120, "ticks": list(range(20, 100))}
    for k, keys in source["tracks"].items():
        source["tracks"][k] = [v for v in keys if v["frame"] < 80]
    result = take_over(source, region="arm_l")
    # Only four frames come before the hand sets off, so they are left alone as well.
    assert result["kept"] == [{"start": 0, "end": grip["start"] - 20, "why": "short"}, {"start": grip["start"] - 20, "end": grip["end"] - 20, "why": "grip"}]
    assert result["draft"]["contacts"] == source["contacts"]


def test_an_earlier_local_edit_is_replaced_whole_or_left_whole() -> None:
    first = take_over(perform("walk"), region="arm_l", window={"start": 40, "end": 70})["draft"]
    over = take_over(first, region="arm_l", window={"start": 30, "end": 80}, mirror=True)
    assert over["kept"] == [] and [(p["start"], p["end"]) for p in over["draft"]["pickups"]] == [(30, 80)]
    beside = take_over(first, region="arm_l", window={"start": 60, "end": 100}, mirror=True)
    assert beside["kept"] == [{"start": 60, "end": 70, "why": "edit"}]
    assert not changed(first, beside["draft"]).keys() & set(range(70))
    # Another lane can be edited over the same frames.
    both = take_over(first, region="arm_r", window={"start": 60, "end": 100})
    assert both["kept"] == [] and len(both["draft"]["pickups"]) == 2


def test_a_part_respects_locks_and_refuses_what_belongs_to_the_whole_shot() -> None:
    from api.media.studio_moves import Mapping

    source = perform("walk")
    source["pins"] = ["lens", "bendL"]
    window = {"start": 40, "end": 80}
    draft = take_over(source, region="arm_l", window=window)["draft"]
    assert {k for keys in changed(source, draft).values() for k in keys} == {"liftL", "openL", "swivelL"}
    source["pins"] = [k + "L" for k in ARM]
    with pytest.raises(StudioError, match="motion_infeasible"):
        take_over(source, region="arm_l", window=window)
    spec = {"source": perform("walk"), "joints": raised_arms(), "region": "arm_l"}
    refused: list[Json] = [
        {"region": "lower", "window": window},
        {"region": "body", "keep": [window]},
        {"alignment": "start"},
        {"window": {"start": 100, "end": 121}},
        {"window": window, "keep": [{"start": 70, "end": 90}]},
        {"keep": [{"start": 5, "end": 5}]},
        {"keep": [{"start": 2 * i, "end": 2 * i + 1} for i in range(9)]},
    ]
    for change in refused:
        with pytest.raises(ValidationError):
            Mapping.model_validate({**spec, **change})


def test_a_whole_import_answers_as_before() -> None:
    assert take_over(perform("cross"), region="upper").keys() == {"draft", "source_frames", "scale", "limited", "ground"}


def test_semantic_joint_mapping_grounding_and_arm_mirror() -> None:
    from api.media.studio_moves import Mapping, retarget

    first = sample_pose()
    raised = first.copy()
    raised[12:18] = [239, 1280, 238, 239, 1510, 338]
    joints = {"version": "joints/1", "samples": [first, raised, first]}
    spec = {"source": actor(61), "joints": joints}
    result = retarget(Mapping.model_validate(spec))
    assert result["ground"] == "detected"
    assert result["source_frames"] == 3 and 0.9 < result["scale"] < 1.1
    t = result["draft"]
    assert t["contacts"]["floor"]["L"][0]["end"] == 61
    assert t["tracks"]["lens"] == actor(61)["tracks"]["lens"]
    assert evaluate(t, 30, REST)["liftL"] > 53 and evaluate(t, 30, REST)["bendL"] > 80
    alt = retarget(Mapping.model_validate({**spec, "mirror": True, "region": "upper"}))
    assert alt["ground"] == "omitted" and "contacts" not in alt["draft"]
    assert evaluate(alt["draft"], 30, REST)["liftR"] > 53
    target = actor(61)
    target["pins"] = ["strideL"]
    with pytest.raises(StudioError):
        retarget(Mapping.model_validate({**spec, "source": target}))
    jump = first.copy()
    jump[1::3] = [v + 300 for v in jump[1::3]]
    joints["samples"] = [first, jump, first]
    air = retarget(Mapping.model_validate(spec))
    assert air["ground"] == "unresolved" and "contacts" not in air["draft"]
    for v in [[first] * 181, [first[:-1], raised], [first, [190000] * 51], [[True] * 51, first]]:
        with pytest.raises(ValidationError):
            Mapping.model_validate({**spec, "joints": {**joints, "samples": v}})
    with pytest.raises(StudioError):
        retarget(Mapping.model_validate({**spec, "joints": {**joints, "samples": [first, [0] * 51]}}))


@pytest.mark.parametrize("side", ["left", "right"])
def test_gaze_uses_the_active_prop_anchor_and_preserves_the_cut_pose(side: str) -> None:
    from api.media.studio_blocking import Rehearsal

    original = Performance.model_validate({**actor(), "prop": side})
    arrival = preview(Preview(source=original, preset=score("approach")))
    g = arrival["contacts"]["grasp"]
    assert g["side"] == side.upper()[0] and g["x"] * (1 if side == "left" else -1) > 0
    pickup = preview(Preview(source=original, preset=score("collect")))
    a, b = evaluate(arrival, 119, REST), evaluate(pickup, 0, REST)
    assert a["look"] * g["x"] > 0 and a["nod"] > 10
    assert a == b
    # Rehearse with a manually moved prop without resetting its world position.
    g["z"] += 180
    custom = Performance.model_validate(arrival)
    context = Rehearsal(source=custom, scope="action", intent="sequence").context("Pick up", "en", 120)
    manual = preview(Preview(source=custom, preset=score("collect")))
    assert context["pedestal_guide"]["target_mm"]["z"] == manual["contacts"]["grasp"]["z"] == g["z"]
    assert abs(evaluate(manual, 0, REST)["look"]) < abs(a["look"])
    assert "pedestal_guide" not in Rehearsal(source=custom, scope="action").context("Wave", "en", 120)


def test_a_preset_walk_stops_where_it_is_told() -> None:
    source = Performance.model_validate(actor())

    def take(**changes: Any) -> Json:
        return preview(Preview(source=source, preset=Score.model_validate({**score("approach").model_dump(), **changes})))

    done = take(arrive=77, gaze="late")
    whole, plain = take(), take(arrive=119)
    assert done["contacts"]["floor"]["L"][-1]["start"] in (76, 25) and evaluate(done, 119, REST) | {"heelL": 0} == evaluate(whole, 119, REST) | {"heelL": 0}
    assert plain["contacts"] == whole["contacts"] and plain["tracks"] == whole["tracks"], "A stop at the cut is the walk that fills the shot"
    for changes in ({"arrive": 12}, {"arrive": 119, "gaze": "late"}):
        with pytest.raises(StudioError, match="stop_out_of_reach"):
            take(**changes)


def test_frame_pin_is_a_host_instruction_and_cannot_be_changed_by_the_generated_score() -> None:
    from agent.sandbox.production.phrases import Cue, gesture
    from api.media.studio_blocking import Rehearsal

    origin = Performance.model_validate(actor())
    goal = Cue(action="collect", touch=41)
    shot = Rehearsal(scope="action", source=origin, cue=goal, intent="sequence")
    controls = {k: list(CONTROLS[k][:2]) for k in shot.writable()}
    assert shot.context("At the table", "en", 120)["available_actions"] == ["collect"]
    assert gesture(origin.model_dump(), score("collect", 71), controls, goal)["contacts"]["grasp"]["touch"] == 41
    with pytest.raises(ValueError):
        gesture(origin.model_dump(), score("cross"), controls, goal)
    for bad in (Cue(action="collect", touch=119), Cue(action="cross", touch=32), Cue(action="walk", touch=65)):
        with pytest.raises(ValidationError):
            Rehearsal(scope="action", source=origin, cue=bad, intent="sequence")
    with pytest.raises(ValidationError):
        Rehearsal(scope="action", source=origin, cue=goal, intent="locomotion")
    with pytest.raises(ValidationError):
        Rehearsal(scope="action", source=origin, cue=goal)


def test_contact_only_assets_transfer_without_erasing_body_curves_or_other_effectors() -> None:
    from api.media.studio_blocking import Rehearsal

    source = actor()
    sample = perform("cross")["contacts"]
    steps = asset({**source, "contacts": {"version": "contacts/1", "floor": sample["floor"]}})
    pickup = asset({**source, "contacts": {"version": "contacts/1", "grasp": sample["grasp"]}})
    assert steps.size() == pickup.size() == 0
    assert Cut.model_validate_json(Cut(motions=[steps]).model_dump_json()).motions == [steps]
    target = perform("salute")
    fixed = preview(Preview(source=Performance.model_validate(target), movement=steps, region="lower"))
    caught = preview(Preview(source=Performance.model_validate(fixed), movement=pickup, region="upper"))
    assert caught["contacts"] == sample
    assert caught["tracks"] == target["tracks"]
    assert caught["pins"] == target["pins"]
    assert preview(Preview(source=Performance.model_validate(source), movement=pickup, mirror=True))["prop"] == "right"
    invalid: list[tuple[list[str], Movement, Literal["lower", "upper"]]] = [(["heelR"], steps, "lower"), (["rollL"], pickup, "upper"), ([], pickup, "lower"), ([], steps, "upper")]
    for pins, item, region in invalid:
        with pytest.raises(StudioError):
            preview(Preview(source=Performance.model_validate({**source, "pins": pins}), movement=item, region=region))
    with pytest.raises(ValidationError):
        asset(source)
    # A pure IK handoff has no authored arm channels to retime. Reject that request before GPT.
    bare = {**source, "contacts": {"version": "contacts/1", "grasp": {"side": "L", "x": 342, "y": 1234, "z": 402, "start": 24, "touch": 32, "lift": 37, "end": 47}}}
    channels = [k + "L" for k in ("clavicle", "lift", "open", "swivel", "bend", "roll", "wrist", "grip")]
    with pytest.raises(ValidationError):
        Rehearsal.model_validate({"source": bare, "scope": "action", "channels": channels, "intent": "retime", "window": {"start": 24, "end": 48}})


def test_cropped_contact_only_motion_cannot_discard_other_effector() -> None:
    source = perform("collect")
    shelf = asset({**actor(), "contacts": {"version": "contacts/1", "floor": source["contacts"]["floor"], "clock": {"ticks": list(range(120)), "span": 120}}})
    with pytest.raises(StudioError):
        preview(Preview(source=Performance.model_validate(source), movement=shelf))
    assert preview(Preview(source=Performance.model_validate(actor(72)), movement=shelf))["contacts"]["clock"]["ticks"][-1] == 119
