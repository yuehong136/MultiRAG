"""Two takes of one shot stand on the same footsteps, under the same camera."""

import json
from itertools import pairwise
from typing import Any
from uuid import uuid4

import pytest
from jsonschema import Draft202012Validator
from pydantic import ValidationError

from agent.sandbox.production import broker, choreography, policy, retarget
from agent.sandbox.production.edits import compose
from agent.sandbox.production.engine.curves import evaluate
from agent.sandbox.production.locomotion import direct
from agent.sandbox.production.phrases import ACCENTS, NEAR, SWING, Phrase, Retime, Score, Shade, gesture, prop_cues, shade
from api.db.services import studio_choreography
from api.media.studio_blocking import CAMERA, CONTROLS, LIGHT, REST, Performance
from api.media.studio_moves import Preview, preview
from api.media.studio_protocol import Plan
from api.media.studio_script import StudioError
from api.media.studio_stops import stops
from api.media.studio_takes import WAYS, Ask, Move, Takes, act, arrivals, divide, eligible, follow, rehearse, settle, steady
from mcp import Tool
from tests.support.studio_walk import movement_schema, said, walk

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
    motion, floor, scores = settle(body)
    pinned = {"cue": motion.cue.model_dump()} if motion.cue else {}
    done = []
    for score, acting in zip(scores, body.versions, strict=True):
        patch = choreography.proposal({**spec(source, floor, [a.model_dump() for a in acting.accents]), **pinned}, "compose_movement", Phrase(skill=SKILL, note=acting.note, score=score))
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
                found = follow(wrong, floor, source)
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


def lane(take: Json, name: str) -> list[float]:
    return [evaluate(take, f, REST)[name] for f in range(take["frames"])]


SHY: Json = {**CALM, "gaze": "late", "accents": [{"control": "nod", "frame": 40, "by": 8}]}
KEEN: Json = {**RUSH, "gaze": "early", "accents": [{"control": "bow", "frame": 40, "by": 8}]}


@pytest.mark.parametrize("intent", ["sequence", "locomotion"])
def test_a_walk_that_stops_early_leaves_time_to_look(intent: str) -> None:
    body = request(actor(), "new", [SHY, KEEN], intent, travel_cm=80, lead="L", facing=0, arrive=78)
    shy, keen = sampled(body) if intent == "locomotion" else results(body)
    floor = shy["contacts"]["floor"]
    assert floor == keen["contacts"]["floor"] and 66 < max(floor[side][-1]["start"] for side in "LR") < 78
    look, seen = lane(shy, "look"), lane(keen, "look")
    assert max(map(abs, look[:79])) < 3 and look[92] == look[119] > 25, "One take only finds the prop once it stands"
    assert min(seen[30:]) > 14 and seen[78] == look[119], "The other never lets go of it"
    for take in (shy, keen):
        assert all(round(v) == 0 for v in lane(take, "depth")[78:])
        still = [all(abs(lane(take, k)[f + 1] - lane(take, k)[f]) < 1e-6 for k in ("bow", "rise", "nod", "look")) for f in range(78, 119)]
        assert not any(still), "Nobody freezes after the last step"
        assert max(abs(b - a) for k in ("look", "nod", "bow", "twist") for a, b in pairwise(lane(take, k))) < 5


@pytest.mark.parametrize("intent", ["sequence", "locomotion"])
@pytest.mark.parametrize("frames,arrive", [(120, 77), (120, 100), (144, 62)])
def test_no_acting_can_still_the_body_after_the_stop(intent: str, frames: int, arrive: int) -> None:
    # Acting may fade out exactly where the body was about to move, so the settle needs a track the acting cannot write.
    assert "rise" not in ACCENTS
    beats = [{"control": "bow", "frame": f, "by": by} for f, by in zip(range(arrive + 5, frames - 5, 16), (4, -4, 4, -4), strict=False)]
    versions = [CALM, {**RUSH, "accents": beats}]
    takes = (sampled if intent == "locomotion" else results)(request(actor(frames=frames), "new", versions, intent, travel_cm=80, arrive=arrive))
    for take in takes:
        assert all(abs(b - a) > 1e-6 for a, b in pairwise(lane(take, "rise")[arrive:]))
        assert take["tracks"]["rise"][-1]["value"] == -1 and min(lane(take, "rise")[arrive:]) >= -3


@pytest.mark.parametrize("intent", ["sequence", "locomotion"])
@pytest.mark.parametrize("action,arrive", [("approach", 70), ("walk", 91), ("cross", 78)])
def test_the_stop_is_read_back_from_the_footsteps(intent: str, action: str, arrive: int) -> None:
    make = sampled if intent == "locomotion" else results
    source, _ = make(request(actor(107), "new", intent=intent, action=action, arrive=arrive, travel_cm=81))
    # Neither the shorter walk nor the other stop of this request can move a foot of the shot.
    other = [{**acting, "accents": [{"control": "tilt", "frame": 50, "by": 9}]} for acting in (CALM, RUSH)]
    body = request(source, versions=other, intent=intent, action=action, travel_cm=40, arrive=arrive + 9)
    _, floor, scores = settle(body)
    assert floor == source["contacts"]["floor"] and abs((scores[0].arrive or 0) - arrive) <= (2 if intent == "locomotion" else 0)
    assert [t["contacts"]["floor"] for t in make(body)] == [floor, floor]


def test_a_stop_the_feet_cannot_make_is_refused_before_any_work() -> None:
    late = [CALM, {**RUSH, "gaze": "late"}]
    bad: list[tuple[Takes, str]] = [
        (request(actor(), "new", travel_cm=80, arrive=29), "stop_out_of_reach"),
        (request(actor(), "new", action="cross", arrive=101), "stop_out_of_reach"),
        (request(actor(), "new", versions=late), "stop_out_of_reach"),
        (request(actor(), "new", versions=late, arrive=106), "stop_out_of_reach"),
        (request(actor(), "new", intent="locomotion", travel_cm=80, arrive=51), "stop_out_of_reach"),
        (request(walked(), versions=late), "stop_out_of_reach"),
        (request(walked(), action="cross"), "feet_mismatch"),
        (request(actor(), "new", action="collect", arrive=60), "invalid_plan"),
        (request(actor(), "new", action="walk", versions=late, arrive=60), "invalid_plan"),
    ]
    for body, code in bad:
        with pytest.raises(StudioError) as failure:
            settle(body)
        assert failure.value.code == code
    for arrive, intent in ((30, "sequence"), (119, "sequence"), (52, "locomotion"), (105, "locomotion")):
        settle(request(actor(), "new", intent=intent, travel_cm=80, arrive=arrive))
    settle(request(actor(), "new", versions=late, arrive=105))


def test_a_pickup_may_follow_an_earlier_stop() -> None:
    body = request(actor(), "new", action="cross", arrive=44, touch=50)
    motion, _, _ = settle(body)
    assert motion.cue and (motion.cue.touch, motion.cue.arrive) == (50, 44)
    # The stored question is read again when the job runs.
    assert type(motion).model_validate(motion.model_dump()) == motion
    assert [t["contacts"]["grasp"]["touch"] for t in results(body)] == [50, 50]
    with pytest.raises(StudioError, match="invalid_plan"):
        settle(request(actor(), "new", action="cross", arrive=44, touch=45))


def test_a_shot_that_stops_early_still_offers_its_walk() -> None:
    source, _ = results(request(actor(), "new", arrive=70))
    motion = rehearse(asked(source))
    actions = eligible(motion, "source")
    assert actions == ["approach", "cross"] and arrivals(motion, actions) == {"approach": 70, "cross": 70}


def test_the_stop_is_answered_and_never_pinned() -> None:
    with pytest.raises(ValidationError, match="belongs to the answer"):
        asked(actor(), "new", cue={"action": "approach", "arrive": 70})
    motion = {"scope": "action", "intent": "sequence", "source": actor(), "cue": {"action": "approach", "arrive": 70}}
    with pytest.raises(ValidationError, match="belongs to the answer"):
        Plan.model_validate(
            {
                "revision_id": uuid4().hex,
                "model_id": uuid4().hex,
                "goal": "Walk",
                "language": "en",
                "confirm_one_call": True,
                "asset": "a" * 64,
                "blender": request(actor(), "new").pin.model_dump(),
                "motion": motion,
            }
        )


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


def asked(source: Json, feet: str = "source", intent: str = "sequence", cue: Json | None = None) -> Ask:
    order = request(source, feet, intent=intent).model_dump(exclude={"move", "versions"})
    return Ask.model_validate({**order, "model_id": uuid4().hex, "goal": "One calm, one urgent", "language": "en", "confirm_one_call": True, **({"cue": cue} if cue else {})})


WALKING: Json = {"action": "approach", "travel_cm": 72, "beat": 40, "lead": "R", "facing": 0}


def answer(**changes: Any) -> Json:
    return {"skill": SKILL, "move": {**WALKING, "stop_frame": 119}, "A": said(CALM), "B": said(RUSH), **changes}


class Listed(broker.Session):
    """What the private server lists, without the server."""

    def __init__(self) -> None:
        self.instructions = {SKILL: "Act"}
        self.tools = {name: Tool(name=name, description="Move", input_schema=movement_schema()) for name in ("compose_movement", "generate_locomotion")}


def question(body: Ask) -> Json:
    [tool] = studio_choreography.pair(Listed(), rehearse(body, body.cue), body.feet)
    assert tool["name"] == studio_choreography.TWO
    return tool["parameters"]


def objects(schema: Any) -> list[Json]:
    if isinstance(schema, list):
        return [found for item in schema for found in objects(item)]
    if not isinstance(schema, dict):
        return []
    return ([schema] if schema.get("type") == "object" else []) + [found for item in schema.values() for found in objects(item)]


def both(parts: list[Any]) -> list[Any]:
    """The two takes of an answer. A code in place of a take means that it was refused."""
    assert len(parts) == 2 and not any(isinstance(part, str) for part in parts), parts
    return parts


def test_one_answer_becomes_two_takes_on_one_set_of_footsteps() -> None:
    body = asked(actor(), "new")
    motion = rehearse(body, body.cue)
    _, floor, parts = divide(json.dumps(answer()), motion, "new", [SKILL])
    assert floor and [part[0].label for part in both(parts)] == ["克制", "急切"]
    # The same numbers given by hand make the same pair.
    given = request(actor(), "new", **WALKING)
    _, by_hand, scores = settle(given)
    assert floor == by_hand and [part[1] for part in both(parts)] == scores


def test_the_walk_of_the_shot_is_not_a_question() -> None:
    source = walked()
    body = asked(source)
    motion = rehearse(body, body.cue)
    assert not {"travel_cm", "lead", "stop_frame"} & question(body)["properties"]["move"]["properties"].keys()
    reply = answer(move={"action": "approach", "beat": 40, "facing": 0})
    _, floor, parts = divide(json.dumps(reply), motion, "source", [SKILL])
    assert floor == source["contacts"]["floor"] and both(parts)
    # An answer that restates the walk anyway changes nothing.
    assert divide(json.dumps(answer()), motion, "source", [SKILL])[1] == floor


def test_only_actions_that_fit_the_kept_footsteps_are_offered() -> None:
    def offered(source: Json, feet: str = "source", intent: str = "sequence", cue: Json | None = None) -> list[str]:
        body = asked(source, feet, intent, cue)
        return eligible(rehearse(body, body.cue), feet)

    assert set(offered(actor(), "new")) == {"approach", "collect", "cross", "walk", "bow", "salute", "offer", "guard"}
    assert offered(actor(), "new", "locomotion") == ["approach", "cross", "walk"]
    assert offered(walked()) == ["approach"], "Neither a pickup on the way nor a standing action keeps this walk"
    assert offered(walked(action="walk")) == ["approach", "walk"]
    assert "collect" in offered(walked(action="collect")) and "approach" not in offered(walked(action="collect"))
    assert offered(actor(), "new", cue={"action": "collect", "touch": 52}) == ["collect"]
    for source, feet, intent, cue, code in (
        (actor(), "source", "sequence", None, "feet_missing"),
        (walked(), "source", "locomotion", None, "feet_mismatch"),
        (walked(), "source", "sequence", {"action": "cross"}, "feet_mismatch"),
        (actor(prop="free"), "new", "sequence", {"action": "collect"}, "invalid_plan"),
    ):
        with pytest.raises(StudioError) as failure:
            offered(source, feet, intent, cue)
        assert failure.value.code == code


def test_the_model_learns_when_each_walk_stops() -> None:
    def told(source: Json, cue: Json | None = None, intent: str = "sequence") -> Json:
        body = asked(source, "new", intent, cue)
        motion = rehearse(body, body.cue)
        return stops(motion, eligible(motion, "new"))

    # New steps may end anywhere the walk can reach, and a pickup needs time after them.
    by_hand = told(actor())
    assert by_hand.keys() == {"approach", "cross", "walk"} and by_hand["approach"] == {"usual": 119, "earliest": [[44, 20], [83, 30], [118, 40]], "latest": 119}
    assert (by_hand["cross"]["usual"], by_hand["cross"]["latest"]) == (55, 100)
    assert told(actor(), {"action": "cross", "touch": 70})["cross"]["latest"] == 68
    sampled = told(actor(), intent="locomotion")["approach"]["earliest"]
    assert sampled[-1][0] == 118 and all(frame > first for (_, frame), (_, first) in zip(sampled[1:], sampled, strict=False)) and sampled[-1][1] > 40

    def kept(source: Json) -> dict[str, int]:
        motion = rehearse(asked(source))
        return arrivals(motion, eligible(motion, "source"))

    # Steps the shot already has bring their own stop.
    assert kept(walked()) == {"approach": 119} and set(kept(walked(action="collect")).values()) == {0}


@pytest.mark.parametrize("intent", ["sequence", "locomotion"])
def test_every_stop_a_model_is_told_of_can_be_staged(intent: str) -> None:
    motion = rehearse(asked(actor(), "new", intent))
    for action, range_ in stops(motion, eligible(motion, "new")).items():
        for cm, first in range_["earliest"]:
            for stop in (first, range_["usual"], range_["latest"]):
                move = {**WALKING, "action": action, "travel_cm": cm, "stop_frame": stop}
                _, floor, parts = divide(json.dumps(answer(move=move)), motion, "new", [SKILL])
                assert floor and [part[1].arrive for part in both(parts)] == [None if stop == range_["usual"] else stop] * 2
            with pytest.raises(StudioError, match="invalid_proposal"):
                divide(json.dumps(answer(move={**WALKING, "action": action, "travel_cm": cm, "stop_frame": first - 1})), motion, "new", [SKILL])


@pytest.mark.parametrize("intent", ["sequence", "locomotion"])
def test_nothing_meant_for_after_the_stop_shows_before_it(intent: str) -> None:
    motion = rehearse(asked(actor(), "new", intent))
    for stop in (66, 77, 90):
        latest = 119 - NEAR - SWING - stop
        for way in ("head_up", "head_down", "chest_forward", "chest_turn_left", "sash_swing"):
            for begins in (0, 3, latest):
                push = {"way": way, "after": "stop", "begins": begins, "degrees": 12}
                reply = answer(move={**WALKING, "stop_frame": stop}, A={**said(CALM), "gaze": "after_stop", "accents": []}, B={**said(RUSH), "gaze": "after_stop", "strength": 70, "accents": [push]})
                _, floor, parts = divide(json.dumps(reply), motion, "new", [SKILL])
                (still, _), (moved, score) = both(parts)
                assert score.arrive == stop and score.gaze == "late" and moved.accents[0].frame == stop + begins + SWING
                if intent == "locomotion":
                    continue
                move = Move.model_validate({**WALKING, "arrive": stop})
                calm, acted = (act(motion, move, floor, a) for a in (still, moved))
                lane = WAYS[way][0]
                gaps = [abs(evaluate(calm, f, REST)[lane] - evaluate(acted, f, REST)[lane]) for f in range(120)]
                assert max(gaps[: stop + 1]) <= 1 and max(gaps[stop:]) >= 9, (stop, way, begins, [round(g, 1) for g in gaps[stop - 6 : stop + 3]])


def test_a_moment_the_shot_has_no_time_for_costs_one_take_only() -> None:
    motion = rehearse(asked(actor(), "new"))
    late = {"way": "head_up", "after": "stop", "begins": 24, "degrees": 9}
    for stop, wrong in ((77, {"accents": [late]}), (110, {"gaze": "after_stop"}), (119, {"accents": [{**late, "begins": 0}]})):
        reply = answer(move={**WALKING, "stop_frame": stop}, A={**said(CALM), **wrong})
        _, floor, parts = divide(json.dumps(reply), motion, "new", [SKILL])
        assert floor and parts[0] == "invalid_proposal" and parts[1][0].label == "急切"
    # Where nothing is left after kept footsteps, the question does not offer it.
    for source, offered in ((walked(), False), (walked(arrive=70), True)):
        take = question(asked(source))["properties"]["A"]["properties"]
        assert ("after_stop" in take["gaze"]["enum"]) == ("stop" in take["accents"]["items"]["properties"]["after"]["enum"]) == offered
    # Without a walk the actor stands from the first frame on.
    reply = answer(move={**WALKING, "action": "bow", "stop_frame": 119}, A={**said(CALM), "accents": [{**late, "begins": 30}]})
    acting, score = both(divide(json.dumps(reply), motion, "new", [SKILL])[2])[0]
    assert acting.accents[0].frame == 30 + SWING and (score.arrive, score.gaze) == (None, None)


def directed(**changes: Any) -> Json:
    accents = [
        {"control": "nod", "after": "start", "frame": 40, "value": 14},
        {"control": "nod", "after": "stop", "frame": 0, "value": 14},
        {"control": "nod", "after": "stop", "frame": 20, "value": -4},
    ]
    return {**WALKING, "strength": 80, "stop_frame": 77, "gaze": "after_stop", "accents": accents, **changes}


def test_one_take_counts_from_the_stop_too() -> None:
    motion = rehearse(asked(actor(), "new"))
    [tool] = studio_choreography.functions(Listed(), motion)
    schema = tool["parameters"]
    for item in objects(schema["properties"]["score"]):
        assert item["additionalProperties"] is False and set(item["required"]) == set(item["properties"])

    def counted(raw: Any) -> Score:
        text = raw if isinstance(raw, str) else json.dumps({"skill": SKILL, "note": "Look up once still", "score": raw})
        return Phrase.model_validate_json(studio_choreography.counted(text, motion)).score

    Draft202012Validator(schema["properties"]["score"]).validate(directed())
    score = counted(directed())
    assert (score.arrive, score.gaze) == (77, "late") and [a.frame for a in score.accents] == [40, 77, 97]
    # The usual stop is not written down, so such a walk is the one it always was.
    usual = counted(directed(stop_frame=119, gaze="on_arrival", accents=[]))
    assert usual == Score.model_validate({**WALKING, "strength": 80, "accents": []}) and usual.model_dump().keys() == {*WALKING, "strength", "accents"}
    # What a real model answered on 2026-12-25. It repeated the turn of the head, which then took four frames.
    again = [{"control": "look", "after": "stop", "frame": 4, "value": 32}, {"control": "nod", "after": "stop", "frame": 6, "value": 26}, {"control": "bow", "after": "stop", "frame": 5, "value": 5}]
    turned = counted(directed(stop_frame=84, accents=again))
    assert [a.frame for a in turned.accents] == [98, 98, 89]
    limits = {k: list(v[:2]) for k, v in CONTROLS.items() if k not in CAMERA | LIGHT}
    patch = gesture(actor(), turned, limits)
    looks = [evaluate(compose(actor(), patch["tracks"], None, patch["contacts"]), f, REST)["look"] for f in range(120)]
    assert max(abs(v) for v in looks[:85]) == 0 and looks[98] == 32 and max(b - a for a, b in pairwise(looks)) <= 4
    assert [a.frame for a in counted(directed(stop_frame=84, gaze="on_arrival", accents=again)).accents] == [88, 90, 89], "Only the turn after the stop is protected"
    standing = counted(directed(action="collect", stop_frame=119))
    assert (standing.arrive, standing.gaze) == (None, None) and [a.frame for a in standing.accents] == [40, 0, 20]
    for wrong in (directed(gaze="late"), directed(stop_frame="77"), directed(accents=None), directed(accents=[{"control": "nod", "frame": 40, "value": 3}]), {}, "{", "[]", "[" * 9000):
        with pytest.raises(StudioError, match="invalid_proposal"):
            counted(wrong)
    assert studio_choreography.counted("", motion) == ""


@pytest.mark.parametrize(
    "wrong",
    [
        {"label": " "},
        {"note": "See https://example.com"},
        {"strength": 200},
        {"accents": [{"way": "lens", "after": "start", "begins": 40, "degrees": 9}]},
        {"accents": [{"way": "head_down", "after": "start", "begins": -1, "degrees": 9}]},
        {"accents": [{"way": "head_down", "after": "start", "begins": 101, "degrees": 9}]},
        {"accents": [{"way": "head_down", "after": "start", "begins": 40, "degrees": -9}]},
        {"accents": [{"way": "head_down", "after": "end", "begins": 40, "degrees": 9}]},
        {"accents": [{"way": "head_down", "frame": 40, "degrees": 9}]},
        {"accents": [{"control": "nod", "frame": 40, "by": 9}]},
        {"accents": None},
        {"gaze": "late"},
        {"gaze": None},
    ],
)
def test_a_fault_in_one_take_leaves_the_other(wrong: Json) -> None:
    motion = rehearse(asked(actor(), "new"))
    _, floor, parts = divide(json.dumps(answer(A={**said(CALM), **wrong})), motion, "new", [SKILL])
    assert floor and parts[0] == "invalid_proposal" and parts[1][0].label == "急切"


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "{",
        "[" * 7000,
        "[]",
        json.dumps({"skill": SKILL, "move": answer()["move"], "A": said(CALM)}),
        json.dumps(answer(skill="another")),
        json.dumps({k: v for k, v in answer().items() if k != "skill"}),
        json.dumps(answer(move={**answer()["move"], "action": "dance"})),
        json.dumps(answer(move={**answer()["move"], "beat": 10})),
        json.dumps(answer(move={**answer()["move"], "touch": 60})),
        json.dumps(answer(move=None)),
        json.dumps(answer(move=WALKING)),
        json.dumps(answer(move={**answer()["move"], "stop_frame": "77"})),
        json.dumps(answer(move={**answer()["move"], "stop_frame": None})),
        json.dumps(answer(move={**answer()["move"], "arrive": 77})),
        json.dumps(answer(C=said(CALM))),
    ],
)
def test_a_fault_in_the_shared_movement_stops_both(raw: str) -> None:
    with pytest.raises(StudioError, match="invalid_proposal"):
        divide(raw, rehearse(asked(actor(), "new")), "new", [SKILL])


def test_a_take_that_changes_nothing_is_named() -> None:
    """Asking again after a take was adopted may bring the same take back."""
    first = rehearse(asked(actor(), "new"))
    _, floor, parts = divide(json.dumps(answer()), first, "new", [SKILL])
    acting, score = both(parts)[1]
    move = Move.model_validate(WALKING)
    adopted = act(first, move, floor, acting)
    again = rehearse(asked(adopted))
    calm, rush = divide(json.dumps(answer()), again, "source", [SKILL])[2]
    assert calm[0].label == "克制" and rush == "take_unchanged"
    given = request(adopted, "source", **WALKING)
    with pytest.raises(StudioError, match="take_unchanged"):
        settle(given)


def test_every_named_direction_moves_the_body_that_way() -> None:
    """Measured on joint positions and on the aim at the prop, both written without these names. Stage +X is the actor's left, +Z the front."""
    assert sorted(WAYS.values()) == sorted((c, sign) for c in ACCENTS for sign in (1, -1))

    def limbs(side: float) -> list[tuple[float, float, float]]:
        return [(200 * side, 1100, 0), (200 * side, 850, 10), (100 * side, 900, 0), (100 * side, 480, 5), (100 * side, 80, 0), (100 * side, 20, 120)]

    def torso(neck: tuple[float, float, float], left: tuple[float, float, float], right: tuple[float, float, float]) -> dict[str, float]:
        return retarget.body([(0, 950, 0), neck, (neck[0], neck[1] + 200, neck[2]), left, *limbs(1), right, *limbs(-1)])

    still = ((0, 1400, 0), (170, 1380, 0), (-170, 1380, 0))
    for name, pose in {
        "chest_forward": ((0, 1390, 120), *still[1:]),
        "chest_back": ((0, 1390, -120), *still[1:]),
        "chest_lean_left": ((90, 1390, 0), *still[1:]),
        "chest_lean_right": ((-90, 1390, 0), *still[1:]),
        # The chest faces left when the left shoulder is behind the right one.
        "chest_turn_left": (still[0], (150, 1380, -80), (-150, 1380, 80)),
        "chest_turn_right": (still[0], (150, 1380, 80), (-150, 1380, -80)),
    }.items():
        control, sign = WAYS[name]
        assert (torso(*pose)[control] - torso(*still)[control]) * sign > 8, name
    # The prop stands to the left and below the eyes, or to the right of an actor who holds it in the other hand.
    assert prop_cues(actor(prop="left"))["look"] * WAYS["head_turn_left"][1] > 8
    assert prop_cues(actor(prop="right"))["look"] * WAYS["head_turn_right"][1] > 8
    assert prop_cues(actor())["nod"] * WAYS["head_down"][1] > 2


def test_two_equal_answers_are_not_two_takes() -> None:
    motion = rehearse(asked(actor(), "new"))
    with pytest.raises(StudioError, match="takes_identical"):
        divide(json.dumps(answer(B={**said(CALM), "label": "Again"})), motion, "new", [SKILL])
    # Two samples of one walk still differ by their seeds.
    walking = rehearse(asked(actor(), "new", "locomotion"))
    assert both(divide(json.dumps(answer(B={**said(CALM), "label": "Again"})), walking, "new", [SKILL])[2])


@pytest.mark.parametrize(("source", "feet", "intent"), [(actor(), "new", "sequence"), (walked(), "source", "sequence"), (actor(), "new", "locomotion")])
def test_the_question_is_closed_and_every_valid_answer_can_be_staged(source: Json, feet: str, intent: str) -> None:
    body = asked(source, feet, intent)
    schema = question(body)
    for item in objects(schema):
        assert item["additionalProperties"] is False and set(item["required"]) == set(item["properties"])
    assert "$ref" not in json.dumps(schema)
    lane = schema["properties"]["B"]["properties"]["accents"]["items"]["properties"]
    offered = {WAYS[way][0] for way in lane["way"]["enum"]}
    assert offered and not offered & (CAMERA | LIGHT | set(source["pins"]))
    checker = Draft202012Validator(schema)
    motion = rehearse(body, body.cue)
    for begins in (lane["begins"]["minimum"], 46, lane["begins"]["maximum"]):
        for degrees in (1, 45):
            for way in lane["way"]["enum"]:
                move = {k: v for k, v in answer()["move"].items() if k in schema["properties"]["move"]["properties"]}
                accent = [{"way": way, "after": "start", "begins": begins, "degrees": degrees}]
                reply = answer(move=move, A={**said(CALM), "accents": accent}, B={**said(RUSH), "accents": accent})
                checker.validate(reply)
                assert both(divide(json.dumps(reply), motion, feet, [SKILL])[2]), (way, begins, degrees)
