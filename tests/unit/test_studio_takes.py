"""Two takes of one shot stand on the same footsteps, under the same camera."""

from itertools import pairwise
from typing import Any
from uuid import uuid4

import pytest
from pydantic import ValidationError

from agent.sandbox.production import choreography, policy
from agent.sandbox.production.edits import compose
from agent.sandbox.production.engine.curves import evaluate
from agent.sandbox.production.locomotion import direct
from agent.sandbox.production.phrases import Phrase, Retime, Score, Shade, gesture, shade
from api.media.studio_blocking import CAMERA, CONTROLS, LIGHT, REST, Performance
from api.media.studio_moves import Preview, preview
from api.media.studio_script import StudioError
from api.media.studio_takes import Move, Takes, follow, settle, steady
from tests.support.studio_walk import walk

Json = dict[str, Any]
SKILL = "grounded-acting"
CALM: Json = {"label": "克制", "note": "Hold back", "strength": 70, "accents": [{"control": "look", "frame": 60, "by": -12}]}
RUSH: Json = {"label": "急切", "note": "Press on", "strength": 118, "accents": [{"control": "silk", "frame": 40, "by": 30}]}


def actor(height: int = 100, **changes: Any) -> Json:
    return {
        "version": "performance/1",
        "rig": "person/2",
        "frames": 120,
        "look": {"height": height, "palette": "jade", "face": 100, "hair": 100, "shoulders": 100, "scarf": True, "armor": True},
        "set": "terrace",
        "prop": "left",
        "pins": ["lens"],
        "bind": {},
        "tracks": {"lens": [{"frame": 0, "value": 50, "ease": "smooth"}], "orbit": [{"frame": 0, "value": -20, "ease": "smooth"}, {"frame": 119, "value": 14, "ease": "smooth"}]},
        **changes,
    }


def walked(height: int = 100, **changes: Any) -> Json:
    preset = Score.model_validate({"action": "approach", "travel_cm": 80, "beat": 33, "strength": 94, "lead": "L", "facing": 0, "accents": [], **changes})
    return preview(Preview(source=Performance.model_validate(actor(height)), preset=preset))


def request(source: Json, feet: str = "source", versions: list[Json] | None = None, intent: str = "sequence", **move: Any) -> Takes:
    return Takes.model_validate(
        {
            "revision_id": uuid4().hex,
            "clip_id": uuid4().hex,
            "asset": "a" * 64,
            "pin": {"provider": "assets", "space_id": uuid4().hex, "skill_id": uuid4().hex, "version_id": uuid4().hex, "version": "1.0.0", "digest": "b" * 64},
            "source": source,
            "intent": intent,
            "feet": feet,
            "move": {"action": "approach", "travel_cm": 30, "beat": 33, "lead": "R", "facing": 9, **move},
            "versions": versions or [CALM, RUSH],
        }
    )


def spec(source: Json, floor: Json | None, acting: list[Json] | None = None) -> Json:
    limits = {k: list(v[:2]) for k, v in CONTROLS.items() if k not in CAMERA | LIGHT}
    return {"purpose": "plan", "intent": "sequence", "methods": [{"name": SKILL}], "source": source, "limits": limits, "rest": REST, "window": None, "feet": floor, "acting": acting or []}


def results(body: Takes) -> list[Json]:
    """What the host and its private server both compute for the two takes."""
    source = body.source.model_dump()
    _, floor, scores = settle(body)
    done = []
    for score, acting in zip(scores, body.versions, strict=True):
        patch = choreography.proposal(spec(source, floor, [a.model_dump() for a in acting.accents]), "compose_movement", Phrase(skill=SKILL, note=acting.note, score=score))
        take = compose(source, patch["tracks"], None, patch["contacts"])
        assert patch["approval"] == policy.digest(take)
        done.append(take)
    return done


def test_acting_changes_and_the_ground_and_camera_do_not() -> None:
    source = walked()
    calm, rush = results(request(source))
    assert policy.digest(calm) != policy.digest(rush)
    assert calm["contacts"]["floor"] == rush["contacts"]["floor"] == source["contacts"]["floor"]
    for name in ("lens", "orbit"):
        assert calm["tracks"][name] == rush["tracks"][name] == source["tracks"][name]
    assert calm["tracks"]["depth"] == rush["tracks"]["depth"]
    assert calm["tracks"]["silk"] != rush["tracks"]["silk"]


def test_new_footsteps_are_agreed_once_and_ignore_the_strength_of_either_take() -> None:
    body = request(actor(), "new", travel_cm=72, lead="R")
    calm, rush = results(body)
    floor = calm["contacts"]["floor"]
    assert floor == rush["contacts"]["floor"] and floor["clearance"] == 60
    assert floor["R"][0]["end"] < floor["L"][0]["end"]


@pytest.mark.parametrize("action", ["approach", "walk", "cross"])
@pytest.mark.parametrize("height", [90, 100, 107, 112])
def test_the_walk_is_read_back_from_the_footsteps(action: str, height: int) -> None:
    source = {**actor(height), "prop": "left"}
    for travel in (24, 44, 45, 72, 83, 84, 101, 118):
        for lead in ("L", "R"):
            for facing in (-28, 0, 17):
                move = Move.model_validate({"action": action, "travel_cm": travel, "beat": 40, "lead": lead, "facing": facing})
                _, floor, _ = settle(request(source, "new", **move.model_dump()))
                assert floor
                wrong = Move.model_validate({**move.model_dump(), "travel_cm": 60, "lead": "L" if lead == "R" else "R", "facing": 5 if action == "walk" else facing})
                found = follow(wrong, floor, height)
                assert (found.lead, found.facing) == (lead, facing)
                again = settle(request({**source, "contacts": {"version": "contacts/1", "floor": floor}}, **wrong.model_dump()))[1]
                assert again == floor


@pytest.mark.parametrize(
    ("source", "feet", "move", "code"),
    [
        (actor(), "source", {}, "feet_missing"),
        (walked(), "source", {"action": "cross"}, "feet_mismatch"),
        (walked(action="collect"), "source", {}, "feet_mismatch"),
        (actor(pins=["lens", "kneeL"]), "new", {}, "invalid_plan"),
        (actor(prop="free"), "new", {}, "invalid_plan"),
        (walked(), "source", {"touch": 40}, "invalid_plan"),
    ],
)
def test_a_pair_that_cannot_share_its_feet_is_refused_before_any_work(source: Json, feet: str, move: Json, code: str) -> None:
    with pytest.raises(StudioError) as failure:
        settle(request(source, feet, **move))
    assert failure.value.code == code


def test_hand_edited_footsteps_are_never_replaced_quietly() -> None:
    source = walked()
    source["contacts"]["floor"]["L"][-1]["x"] += 12
    with pytest.raises(StudioError, match="feet_mismatch"):
        settle(request(source))


def test_acting_stays_inside_its_own_lanes() -> None:
    source = walked()
    same = [CALM, {**CALM, "label": "Again"}]
    with pytest.raises(StudioError, match="takes_identical"):
        settle(request(source, versions=same))
    for control in ("lens", "depth", "sun", "kneeL"):
        with pytest.raises(StudioError, match="invalid_plan"):
            settle(request(source, versions=[CALM, {**RUSH, "accents": [{"control": control, "frame": 40, "by": 20}]}]))
    pinned = {**source, "pins": ["lens", "silk"]}
    with pytest.raises(StudioError, match="invalid_plan"):
        settle(request(pinned))
    texts: list[Json] = [{"label": " "}, {"label": "克制"}, {"note": "see https://a"}, {"note": "<b>"}, {"label": "a\nb"}]
    for text in texts:
        with pytest.raises(ValidationError):
            request(source, versions=[CALM, {**RUSH, **text}])


def pickup() -> tuple[Json, Json, dict[str, list[int]]]:
    """A reach has its own beats close together and leaves the sash alone."""
    source = {**actor(), "tracks": {**actor()["tracks"], "silk": [{"frame": 0, "value": 4, "ease": "smooth"}, {"frame": 119, "value": 8, "ease": "smooth"}]}}
    limits = {k: list(v[:2]) for k, v in CONTROLS.items() if k not in CAMERA | LIGHT}
    score = Score.model_validate({"action": "collect", "travel_cm": 80, "beat": 33, "strength": 100, "lead": "L", "facing": 0, "accents": []})
    return source, gesture(source, score, limits)["tracks"], limits


def curve(source: Json, tracks: Json, lane: str) -> list[float]:
    take = {**source, "tracks": {**source["tracks"], **tracks}}
    return [evaluate(take, f, REST)[lane] for f in range(source["frames"])]


@pytest.mark.parametrize("frame", range(20, 60))
def test_a_beat_never_makes_a_joint_jump(frame: int) -> None:
    source, tracks, limits = pickup()
    before = curve(source, tracks, "nod")
    after = curve(source, shade(source, tracks, [Shade(control="nod", frame=frame, by=-12)], limits, REST), "nod")
    steps = [abs((b - a) - (d - c)) for a, b, c, d in zip(before, before[1:], after, after[1:], strict=False)]
    assert 0 < max(steps) <= 4.5
    assert 10 <= max(a - b for a, b in zip(before, after, strict=True)) <= 14


def test_a_beat_leaves_the_cut_and_the_rest_of_the_shot_alone() -> None:
    source, tracks, limits = pickup()
    assert "silk" not in tracks
    before = curve(source, tracks, "silk")
    after = curve(source, shade(source, tracks, [Shade(control="silk", frame=38, by=30)], limits, REST), "silk")
    moved = [f for f, (a, b) in enumerate(zip(before, after, strict=True)) if abs(a - b) > 1]
    assert 24 < moved[0] and moved[-1] < 52 and round(after[38] - before[38]) == 30
    assert (after[0], after[-1]) == (4, 8)
    for frame in (0, 4, 115, 119):
        with pytest.raises(ValueError, match="Unauthorized"):
            shade(source, tracks, [Shade(control="silk", frame=frame, by=30)], limits, REST)


def test_a_beat_keeps_the_local_edits_of_its_lane() -> None:
    source, tracks, limits = pickup()
    source["pickups"] = [
        {"start": 70, "end": 90, "tracks": {"silk": [{"frame": 70, "value": 4, "ease": "smooth"}, {"frame": 80, "value": 40, "ease": "smooth"}, {"frame": 89, "value": 4, "ease": "smooth"}]}}
    ]
    done = compose(source, shade(source, tracks, [Shade(control="silk", frame=38, by=30)], limits, REST), None)
    assert "pickups" not in done
    assert evaluate(done, 80, REST)["silk"] == 40 and round(evaluate(done, 38, REST)["silk"]) == 35


def test_the_private_server_refuses_other_footsteps() -> None:
    source = walked()
    _, floor, scores = settle(request(source))
    assert floor
    moved = {**floor, "L": [{**p, "x": p["x"] + 1} for p in floor["L"]]}
    choice = Phrase(skill=SKILL, note="Walk", score=scores[0])
    with pytest.raises(ValueError, match="Different footsteps"):
        choreography.proposal(spec(source, moved), "compose_movement", choice)
    window = {"start": 24, "end": 48}
    for shared in (spec(source, floor), spec(source, None, [{"control": "nod", "frame": 40, "by": 5}])):
        with pytest.raises(ValueError, match="already fixed"):
            choreography.proposal({**shared, "intent": "retime", "window": window}, "retime_grasp", Retime(skill=SKILL, note="Later", delay=2))


def sampled(body: Takes, runs: tuple[str, str] = ("000000a1", "000000b4")) -> list[Json]:
    """Both sides of the private server for two samples of the walking model."""
    source = body.source.model_dump()
    _, floor, scores = settle(body)
    done = []
    for run, score, acting in zip(runs, scores, body.versions, strict=True):
        shared = {**spec(source, floor, [a.model_dump() for a in acting.accents]), "intent": "locomotion", "run": run}
        patch = choreography.proposal(shared, "generate_locomotion", Phrase(skill=SKILL, note=acting.note, score=score), walk(direct.request(run, source["frames"], score)))
        assert floor and patch["generator"]["seed"] == int(run, 16) and patch["generator"]["steps"] == len(floor["L"]) + len(floor["R"]) - 2
        take = compose(source, patch["tracks"], None, patch["contacts"])
        assert patch["approval"] == policy.digest(take)
        done.append(take)
    return done


@pytest.mark.parametrize("action", ["approach", "walk", "cross"])
def test_two_samples_stand_on_the_footsteps_agreed_before_either_exists(action: str) -> None:
    calm, rush = sampled(request(actor(), "new", intent="locomotion", action=action, travel_cm=81, lead="L"))
    floor = calm["contacts"]["floor"]
    assert floor == rush["contacts"]["floor"] and policy.digest(calm) != policy.digest(rush)
    assert calm["tracks"]["kneeL"] != [] and calm["tracks"]["lens"] == rush["tracks"]["lens"] == actor()["tracks"]["lens"]
    # The same job repeats its own sample, whatever became of the other one.
    assert sampled(request(actor(), "new", intent="locomotion", action=action, travel_cm=81, lead="L")) == [calm, rush]


def generated(height: int = 100) -> Json:
    """A shot whose footsteps were measured from one earlier sample."""
    source = actor(height)
    score = Score.model_validate({"action": "approach", "travel_cm": 81, "beat": 33, "strength": 94, "lead": "L", "facing": 0, "accents": []})
    shared = {**spec(source, None), "intent": "locomotion", "run": "00000009"}
    patch = choreography.proposal(shared, "generate_locomotion", Phrase(skill=SKILL, note="Walk", score=score), walk(direct.request("00000009", 120, score)))
    return compose(source, patch["tracks"], None, patch["contacts"])


@pytest.mark.parametrize("height", [90, 100, 112])
def test_a_generated_walk_keeps_its_own_measured_footsteps(height: int) -> None:
    source = generated(height)
    takes = sampled(request(source, intent="locomotion"))
    assert [t["contacts"]["floor"] for t in takes] == [source["contacts"]["floor"]] * 2
    assert takes[0]["tracks"]["orbit"] == source["tracks"]["orbit"]


def test_a_sampled_body_is_never_put_on_steps_of_another_rhythm() -> None:
    with pytest.raises(StudioError, match="feet_mismatch"):
        settle(request(walked(), intent="locomotion"))
    late, aside = generated(), generated()
    late["contacts"]["floor"]["L"][0]["end"] = 4
    aside["contacts"]["floor"]["L"][-1]["x"] += 9
    for source in (late, aside):
        with pytest.raises(StudioError, match="feet_mismatch"):
            settle(request(source, intent="locomotion"))
    source = generated()
    _, _, scores = settle(request(source, intent="locomotion"))
    shared = {**spec(source, walked()["contacts"]["floor"]), "intent": "locomotion", "run": "00000009"}
    with pytest.raises(ValueError, match="Different footsteps"):
        choreography.proposal(shared, "generate_locomotion", Phrase(skill=SKILL, note="Walk", score=scores[0]), walk(direct.request("00000009", 120, scores[0])))


@pytest.mark.parametrize(
    ("source", "move"),
    [
        (actor(frames=59, tracks={}, pins=[]), {}),
        (actor(frames=145, tracks={}, pins=[]), {}),
        (actor(pins=["lens", "kneeL"]), {}),
        (actor(), {"action": "collect"}),
    ],
)
def test_a_shot_the_walking_model_cannot_fill_is_refused_before_the_wait(source: Json, move: Json) -> None:
    with pytest.raises(StudioError, match="invalid_plan"):
        settle(request(source, "new", intent="locomotion", **move))


def test_acting_swells_over_the_dense_curves_of_a_sample() -> None:
    source = generated()
    limits = {k: list(v[:2]) for k, v in CONTROLS.items() if k not in CAMERA | LIGHT}
    for lane in ("bow", "twist", "nod"):
        for frame in range(8, 110, 3):
            before = curve(source, {}, lane)
            after = curve(source, shade(source, {}, [Shade(control=lane, frame=frame, by=12)], limits, REST), lane)
            added = [b - a for a, b in zip(before, after, strict=True)]
            assert max(abs(b - a) for a, b in pairwise(added)) <= 4
            # Splitting an eased segment redraws it a little on either side of the beat.
            assert 8 <= max(added) <= 15 and min(added) > -4 and added[0] == added[-1] == 0


def test_a_moved_camera_or_foot_is_noticed() -> None:
    source = walked()
    take = results(request(source))[0]
    floor = source["contacts"]["floor"]
    assert steady(source, take, floor)
    assert not steady(source, {**take, "tracks": {**take["tracks"], "orbit": take["tracks"]["orbit"][:1]}}, floor)
    assert not steady(source, {**take, "tracks": {**take["tracks"], "sun": [{"frame": 0, "value": 3, "ease": "smooth"}]}}, floor)
    assert not steady(source, {**take, "pickups": [{"start": 0, "end": 9, "tracks": {"lens": [{"frame": 2, "value": 30, "ease": "smooth"}]}}]}, floor)
    assert not steady(source, {**take, "set": "eclipse"}, floor)
    assert not steady(source, take, {**floor, "clearance": floor["clearance"] + 1})
