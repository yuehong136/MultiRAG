"""One sentence for two takes. The provider is replaced by a counter, everything around it is real HTTP and SQL."""

import asyncio
import json
import threading
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from agent.sandbox.production.locomotion import install
from api.db.db_models import StudioJob
from api.db.services import studio_choreography, studio_jobs, studio_planner
from api.db.services.artwork_store import digest
from api.media.studio_protocol import StudioError
from common.app_config import get_app_config
from tests.support.creative_studio import key, registered
from tests.support.skills_http import bootstrapped_engine as bootstrapped_engine
from tests.support.skills_http import image_http_api as image_http_api
from tests.support.skills_http import image_http_database as image_http_database
from tests.support.skills_http import image_resources as image_resources
from tests.support.skills_http import skill_http as skill_http
from tests.support.studio_performance import ASSET, SECOND
from tests.support.studio_performance import install as publish
from tests.support.studio_takes import CALM, RUSH, SKILL, Pair, until
from tests.support.studio_walk import said

pytestmark = pytest.mark.integration
Json = dict[str, Any]
GOAL = "One holds back, one presses on"
MOVE: Json = {"action": "approach", "beat": 33, "facing": 0}
STEPS: Json = {**MOVE, "travel_cm": 72, "lead": "L", "stop_frame": 119}
WALK: Json = {"feet": "new", "intent": "locomotion"}


class Paid:
    """The provider. A test may hold the call, spoil the answer, or fail it."""

    def __init__(self) -> None:
        self.requests: list[tuple[Json, str, list[Json]]] = []
        self.reply: Json | str = {"move": MOVE, "A": said(CALM), "B": said(RUSH)}
        self.problem: StudioError | None = None
        self.held = False
        self.release = threading.Event()

    async def choose(self, config: Json, context: Json, rules: str, functions: list[Json]) -> tuple[str, str, Json]:
        self.requests.append((context, rules, functions))
        if self.held:
            await asyncio.to_thread(self.release.wait, 30)
        if self.problem:
            raise self.problem
        [skill, *_] = functions[0]["parameters"]["properties"]["skill"]["enum"]
        return functions[0]["name"], self.reply if isinstance(self.reply, str) else json.dumps({"skill": skill, **self.reply}), {"tokens": 60, "input": 41, "output": 19}


class Asked(Pair):
    def __init__(self, env: Json, patch: pytest.MonkeyPatch, *, engine: bool = False) -> None:
        super().__init__(env, patch, engine=engine)
        self.paid = Paid()
        patch.setattr(studio_planner, "choose", self.paid.choose)
        self.model = registered(self, patch)

    def body(self, **changes: Any) -> Json:
        given = super().body()
        order = {k: v for k, v in given.items() if k not in ("move", "versions")}
        return {**order, "model_id": self.model, "goal": GOAL, "language": "en", "confirm_one_call": True, **changes}

    def by_hand(self, **changes: Any) -> list[Json]:
        """The same two takes, given in full."""
        given = Pair.body(self, **{"move": {**MOVE, "travel_cm": 40, "lead": "R"}, **changes})
        return [self.finish(item["id"]) for item in self.order(given)]

    def both(self, items: list[Json]) -> list[Json]:
        return [self.data("GET", self.job + item["id"]) for item in items]


@pytest.fixture
def asked(skill_http: Json, monkeypatch: pytest.MonkeyPatch) -> Asked:
    return Asked(skill_http, monkeypatch)


def test_one_call_makes_two_ordinary_takes(asked: Asked) -> None:
    s = asked
    unique = key()
    s.stage.broken.add("Press on")
    first = s.order(unique=unique)
    calm, rush = (s.finish(item["id"]) for item in first)
    assert calm["state"] == "complete", calm["error"]
    assert (rush["state"], rush["error"]) == ("interrupted", "job_interrupted")
    # Refreshing, sending it again and continuing the interrupted take are all free.
    assert s.order(unique=unique) == [calm, rush]
    s.stage.broken.clear()
    s.data("POST", s.job + rush["id"] + "/resume", 202)
    rush = s.finish(rush["id"])
    assert rush["state"] == "complete", rush["error"]
    assert s.order(unique=unique) == [calm, rush]
    assert len(s.paid.requests) == 1

    context, rules, [function] = s.paid.requests[0]
    assert context["direction"] == GOAL and context["available_actions"] == ["approach"] and list(context["skills"]) == ["grounded-acting"]
    assert context["arrival_frames"].keys() == {"approach"}
    assert rules == studio_choreography.PAIR + studio_choreography.KEPT
    assert function["name"] == "direct_two_takes" and "travel_cm" not in function["parameters"]["properties"]["move"]["properties"]
    # Counted once, on the first take. Both say which model directed them.
    assert (calm["tokens"], rush["tokens"], rush["cost_usd"]) == (60, None, None) and calm["cost_usd"]
    assert calm["model"] == rush["model"] == "gpt-5.4-mini"
    assert [j["group"]["label"] for j in (calm, rush)] == ["克制", "急切"]
    assert calm["group"]["feet"] == rush["group"]["feet"] and calm["group"]["feet"]["digest"]
    with Session(s.env["engine"]) as db:
        for row in db.scalars(select(StudioJob).where(StudioJob.project_id == s.pid)):
            assert GOAL not in json.dumps([row.payload, row.result]) and "gait" not in row.payload

    assert [j["directive"]["approval"] for j in s.by_hand()] == [j["directive"]["approval"] for j in (calm, rush)], "The engine cannot tell who directed them"
    assert s.edit(s.draft(rush), 409)["detail"] == "take_not_chosen"
    s.choose(rush)
    assert s.edit(s.draft(rush))["data"]["impact"]["takes"][0]["label"] == "急切"
    assert len(s.paid.requests) == 1


def test_one_answer_lets_the_walk_stop_and_each_take_look_when_it_wants(asked: Asked) -> None:
    s = asked
    after = {"way": "head_up", "after": "stop", "begins": 6, "degrees": 9}
    s.paid.reply = {"move": {**STEPS, "stop_frame": 77}, "A": {**said(CALM), "gaze": "after_stop", "accents": [after]}, "B": {**said(RUSH), "gaze": "all_the_way"}}
    calm, rush = s.pair(feet="new")
    assert [j["state"] for j in (calm, rush)] == ["complete", "complete"], (calm["error"], rush["error"])
    context, rules, [function] = s.paid.requests[0]
    assert "arrival_frames" not in context and rules == studio_choreography.PAIR + studio_choreography.STOP
    assert context["stop_frames"]["approach"] == {"usual": 119, "earliest": [[44, 20], [83, 30], [118, 40]], "latest": 119}
    assert function["parameters"]["properties"]["move"]["properties"]["stop_frame"] == {"type": "integer", "minimum": 20, "maximum": 119}
    # Both stand on the same steps, which end where the answer said.
    floors = [j["motion"]["patch"]["contacts"]["floor"] for j in (calm, rush)]
    assert floors[0] == floors[1] and max(floors[0][side][-1]["start"] for side in "LR") == 76
    # Nobody but the model named the stop, so nothing that a reader checks strictly carries it.
    assert all("cue" not in j["motion"] or "arrive" not in j["motion"]["cue"] for j in (calm, rush))
    move = {**{k: v for k, v in STEPS.items() if k != "stop_frame"}, "arrive": 77}
    takes = [{**CALM, "gaze": "late", "accents": [{"control": "nod", "frame": 97, "by": -9}]}, {**RUSH, "gaze": "early"}]
    assert [j["directive"]["approval"] for j in s.by_hand(feet="new", move=move, versions=takes)] == [j["directive"]["approval"] for j in (calm, rush)]
    assert len(s.paid.requests) == 1


def test_nothing_is_paid_for_a_pair_that_cannot_be_made(asked: Asked, monkeypatch: pytest.MonkeyPatch) -> None:
    s = asked
    fresh = {"Idempotency-Key": key()}
    for fields, code, detail in (
        ({"confirm_one_call": False}, 422, "invalid_studio_request"),
        ({"move": {**MOVE, "travel_cm": 40, "lead": "L"}}, 422, "invalid_studio_request"),
        ({"goal": "  "}, 422, "invalid_plan"),
        ({"model_id": key()}, 404, "model_unavailable"),
        ({"cue": {"action": "cross"}}, 422, "feet_mismatch"),
        ({"intent": "locomotion"}, 422, "feet_mismatch"),
        ({"cue": {"action": "approach", "touch": 40}}, 422, "invalid_plan"),
        ({"asset": "a" * 64}, 409, "performance_asset_changed"),
        ({"alternatives": [s.pin]}, 422, "invalid_studio_request"),
        ({"alternatives": [{**s.pin, "digest": "a" * 64}]}, 409, "performance_skill_changed"),
        ({"revision_id": s.rev["parent_id"]}, 412, "revision_changed"),
    ):
        assert s.request("POST", s.url, code, json=s.body(**fields), headers=fresh).json()["detail"] == detail, fields
    s.request("POST", s.url, 404, json=s.body(), actor="other", headers=fresh)
    s.request("POST", s.url, 403, json=s.body(), actor="api", headers=fresh)
    monkeypatch.setattr(install, "runtime", lambda _root: False)
    assert s.request("POST", s.url, 503, json=s.body(**WALK), headers=fresh).json()["detail"] == "locomotion_unavailable"
    assert not s.paid.requests and not s.data("GET", s.job.rstrip("/"))["items"]


def test_until_the_answer_both_takes_are_one_piece_of_work(asked: Asked) -> None:
    s = asked
    s.paid.held = True
    unique = key()
    items = s.order(unique=unique)
    until(lambda: s.paid.requests)
    waiting = s.both(items)
    assert [j["state"] for j in waiting] == ["running", "queued"]
    # Whatever becomes of the pair, a reader that knows nothing of questions still finds a name and a digest.
    assert [(j["group"]["label"], j["group"]["answered"]) for j in waiting] == [("A", False), ("B", False)]
    assert all(j["group"]["feet"] == {"origin": "source", "digest": digest(None)} and "motion_phase" not in j for j in waiting)
    for item in items:
        assert s.request("POST", s.job + item["id"] + "/cancel", 409).json()["detail"] == "already_dispatched"
        assert s.request("POST", s.job + item["id"] + "/resume", 409).json()["detail"] == "paid_retry_forbidden"
    assert s.request("POST", s.url, 409, json=s.body(), headers={"Idempotency-Key": key()}).json()["detail"] == "job_busy"
    assert s.request("POST", s.url, 409, json=s.body(goal="Another"), headers={"Idempotency-Key": unique}).json()["detail"] == "request_conflict"
    assert [j["id"] for j in s.order(unique=unique)] == [j["id"] for j in items]
    s.paid.release.set()
    done = [s.finish(item["id"]) for item in items]
    assert [(j["state"], "answered" in j["group"]) for j in done] == [("complete", False)] * 2
    assert len(s.paid.requests) == 1


@pytest.mark.parametrize(
    ("problem", "reply", "state", "code", "tokens"),
    [
        ("provider_rejected", None, "failed", "provider_rejected", None),
        ("dispatch_unknown", None, "interrupted", "dispatch_unknown", None),
        (None, "", "failed", "invalid_proposal", 60),
        (None, {"move": {**MOVE, "action": "cross"}, "A": said(CALM), "B": said(RUSH)}, "failed", "invalid_proposal", 60),
        (None, {"move": MOVE, "A": said(CALM), "B": {**said(CALM), "label": "Again"}}, "failed", "takes_identical", 60),
    ],
)
def test_without_an_answer_neither_take_exists(asked: Asked, problem: str | None, reply: Any, state: str, code: str, tokens: int | None) -> None:
    s = asked
    s.paid.problem = StudioError(problem, 502) if problem else None
    s.paid.reply = reply if reply is not None else s.paid.reply
    calm, rush = s.pair()
    assert [(j["state"], j["error"]) for j in (calm, rush)] == [(state, code)] * 2
    assert (calm["tokens"], rush["tokens"]) == (tokens, None)
    for job in (calm, rush):
        s.request("POST", s.job + job["id"] + "/resume", 409)
        assert s.data("POST", s.job + job["id"] + "/cancel")["state"] == state
    assert len(s.paid.requests) == 1 and not s.stage.calls
    # A new order is a new decision by the director, and a new call.
    s.paid.problem, s.paid.reply = None, {"move": MOVE, "A": said(CALM), "B": said(RUSH)}
    assert [j["state"] for j in s.pair()] == ["complete", "complete"]
    assert len(s.paid.requests) == 2


@pytest.mark.parametrize("wrong", [0, 1])
def test_a_fault_in_one_part_of_the_answer_leaves_the_other_take(asked: Asked, wrong: int) -> None:
    s = asked
    s.paid.reply = {"move": MOVE, "A": said(CALM), "B": said(RUSH), "AB"[wrong]: {**said(CALM), "note": "See https://example.com"}}
    done = s.pair()
    bad, good = done[wrong], done[1 - wrong]
    assert (bad["state"], bad["error"]) == ("failed", "invalid_proposal") and bad["group"]["answered"] is False
    assert good["state"] == "complete", good["error"]
    assert (done[0]["tokens"], done[1]["tokens"]) == (60, None)
    s.choose(good)
    assert s.edit(s.draft(good))["data"]["impact"]["takes"][0]["key"] == "BA"[wrong]


def halted(s: Asked, patch: pytest.MonkeyPatch, after: int) -> list[Json]:
    """The process ends after this many steps of the pair."""
    real, steps = studio_jobs.run, []

    async def run(*args: Any) -> None:
        steps.append(args)
        if len(steps) <= after:
            await real(*args)

    patch.setattr(studio_jobs, "run", run)
    items = s.order()
    until(lambda: len(steps) == 3)
    patch.setattr(studio_jobs, "run", real)
    return s.both(items)


def expire(s: Asked, items: list[Json], **values: Any) -> None:
    with Session(s.env["engine"]) as db:
        for item in items:
            row = db.get(StudioJob, item["id"])
            assert row
            db.execute(update(StudioJob).where(StudioJob.id == item["id"]).values(due_at=row.created_at - timedelta(seconds=1), **values))
        db.commit()


def test_a_pair_still_in_the_queue_is_cancelled_whole_and_free(asked: Asked, monkeypatch: pytest.MonkeyPatch) -> None:
    s = asked
    items = halted(s, monkeypatch, 0)
    s.request("POST", s.job + items[1]["id"] + "/cancel", 404, actor="other")
    assert s.data("POST", s.job + items[1]["id"] + "/cancel")["state"] == "cancelled"
    assert [j["state"] for j in s.both(items)] == ["cancelled", "cancelled"]
    assert not s.paid.requests


def test_a_process_lost_during_the_call_never_calls_again(asked: Asked, monkeypatch: pytest.MonkeyPatch) -> None:
    s = asked
    items = halted(s, monkeypatch, 0)
    expire(s, items[:1], state="running", lease=key())
    assert [j["state"] for j in s.both(items)] == ["interrupted", "queued"]
    assert s.request("POST", s.job + items[0]["id"] + "/resume", 409).json()["detail"] == "paid_retry_forbidden"
    # The other row would hold the project until its window closes, so it may be let go.
    assert s.data("POST", s.job + items[1]["id"] + "/cancel")["state"] == "cancelled"
    assert s.data("GET", s.job + items[0]["id"])["state"] == "interrupted"
    assert not s.paid.requests


def test_a_process_lost_after_the_answer_continues_for_free(asked: Asked, monkeypatch: pytest.MonkeyPatch) -> None:
    s = asked
    items = halted(s, monkeypatch, 1)
    assert [(j["state"], j["group"]["label"]) for j in items] == [("queued", "克制"), ("queued", "急切")]
    expire(s, items)
    for item in reversed(items):
        s.data("POST", s.job + item["id"] + "/resume", 202)
        assert s.finish(item["id"])["state"] == "complete"
    calm, rush = s.both(items)
    assert (calm["tokens"], rush["tokens"]) == (60, None) and len(s.paid.requests) == 1


@pytest.mark.parametrize("change", ["grant", "version"])
def test_an_answer_that_comes_too_late_stages_nothing(asked: Asked, change: str) -> None:
    s = asked
    s.paid.held = True
    items = s.order()
    until(lambda: s.paid.requests)
    if change == "grant":
        get_app_config().creative_studio.blender_rigs = ()
    else:
        s.rev["document"]["clips"][0]["locked"] = True
        s.rev = s.save(s.path, s.rev, "Lock")
    s.paid.release.set()
    calm, rush = (s.finish(item["id"]) for item in items)
    code = "performance_asset_changed" if change == "grant" else "performance_changed"
    assert [(j["state"], j["error"], j["tokens"]) for j in (calm, rush)] == [("failed", code, 60), ("failed", code, None)]
    assert not s.stage.calls and len(s.paid.requests) == 1


def test_one_answer_starts_two_local_samples(asked: Asked) -> None:
    s = asked
    s.paid.reply = {"move": {**STEPS, "travel_cm": 81, "stop_frame": 78}, "A": {**said(CALM), "gaze": "after_stop"}, "B": said(RUSH)}
    s.stage.held = "Press on"
    items = s.order(s.body(**WALK))
    calm = s.finish(items[0]["id"])
    assert calm["state"] == "complete", calm["error"]
    until(lambda: s.data("GET", s.job + items[1]["id"]).get("motion_phase") == "sampling")
    # Once there is an answer, each take stops alone again.
    assert s.data("POST", s.job + items[1]["id"] + "/cancel")["state"] == "cancelled"
    s.stage.release.set()
    assert s.both(items)[0] == calm and len(s.stage.seeds) == 2 and s.stage.most == 1
    assert calm["group"]["feet"]["origin"] == "new" and calm["tokens"] == 60 and len(s.paid.requests) == 1
    assert s.paid.requests[0][1] == studio_choreography.PAIR + studio_choreography.STOP + studio_choreography.GAIT
    assert max(calm["motion"]["patch"]["contacts"]["floor"][side][-1]["start"] for side in "LR") < 78


@pytest.mark.studio_engine("STUDIO_BLENDER_ROOT", reason="Needs an installed private engine")
def test_the_question_is_built_from_the_tool_the_private_server_lists(skill_http: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    s = Asked(skill_http, monkeypatch, engine=True)
    publish(skill_http, s.space, SECOND, "1.1.0")
    camera = next(c["pin"] for c in s.data("GET", s.route)["choices"] if c["name"] == SECOND)
    # Two Skills are offered. The answer names the one that both takes follow.
    s.paid.reply = {"skill": SKILL, "move": {**STEPS, "lead": "R", "stop_frame": 77}, "A": {**said(CALM), "gaze": "after_stop"}, "B": said(RUSH)}
    calm, rush = s.pair(feet="new", pin=camera, alternatives=[s.pin])
    assert [j["state"] for j in (calm, rush)] == ["complete", "complete"], (calm["error"], rush["error"])
    assert calm["directive"]["calls"][-1] == rush["directive"]["calls"][-1] == "compose_movement"
    assert all(j["directive"]["skill"] == SKILL and set(j["directive"]["considered"]) == {SKILL, SECOND} for j in (calm, rush))
    schema = s.paid.requests[0][2][0]["parameters"]
    assert set(schema["properties"]["skill"]["enum"]) == {SKILL, SECOND} == set(s.paid.requests[0][0]["skills"])
    assert "$ref" not in json.dumps(schema) and schema["properties"]["A"] == schema["properties"]["B"]
    assert schema["properties"]["move"]["properties"]["travel_cm"] == {**schema["properties"]["move"]["properties"]["travel_cm"], "minimum": 24, "maximum": 118}
    assert s.data("GET", s.route)["available"] and calm["directive"]["asset"] == ASSET
    s.choose(calm)
    s.adopt(s.draft(calm))
