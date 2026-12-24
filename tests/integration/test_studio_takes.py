"""Two takes over real HTTP and SQL. The private server's arithmetic is kept, its process is replaced unless an engine is installed."""

import asyncio
import json
import os
import threading
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from agent.sandbox.production import broker, choreography, phrases, policy
from agent.sandbox.production.edits import compose
from api.db.db_models import StudioJob
from api.db.services import studio_performance, studio_planner
from api.media.studio_blocking import Performance
from api.media.studio_moves import Preview, preview
from common.app_config import get_app_config
from tests.integration.test_studio_production import ASSET, Scene, install, sample
from tests.support.creative_studio import key
from tests.support.skills_http import bootstrapped_engine as bootstrapped_engine
from tests.support.skills_http import image_http_api as image_http_api
from tests.support.skills_http import image_http_database as image_http_database
from tests.support.skills_http import image_resources as image_resources
from tests.support.skills_http import skill_http as skill_http

pytestmark = pytest.mark.integration
Json = dict[str, Any]
SKILL = "grounded-acting"
CALM: Json = {"label": "克制", "note": "Hold back", "strength": 70, "accents": [{"control": "look", "frame": 60, "by": -12}]}
RUSH: Json = {"label": "急切", "note": "Press on", "strength": 118, "accents": [{"control": "silk", "frame": 40, "by": 30}]}


class Stage:
    """The calculation of the private server without its process. A test may break or hold one call."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.broken: set[str] = set()
        self.wrong: set[str] = set()
        self.held: str | None = None
        self.release = threading.Event()

    @asynccontextmanager
    async def connect(self, root: Path, spec: Json, guides: dict[str, bytes]) -> AsyncIterator[Any]:
        stage = self

        class Take(broker.Session):
            instructions = {name: text.decode() for name, text in guides.items()}

            def __init__(self) -> None:
                self.spec = spec

            def trace(self, name: str) -> Json:
                method = spec["methods"][0]
                return {
                    "protocol": "test",
                    "skill": name,
                    **{k: method[k] for k in ("version", "digest")},
                    "considered": [name],
                    **{k: spec[k] for k in ("engine", "build", "asset")},
                    "calls": ["compose_movement"],
                }

            async def call(self, tool: str, args: Json, progress: Any = None) -> Json:
                assert tool == "compose_movement"
                stage.calls.append(args["note"])
                if stage.held == args["note"]:
                    await asyncio.to_thread(stage.release.wait, 30)
                if args["note"] in stage.broken:
                    raise broker.Unavailable
                result = choreography.proposal(spec, tool, phrases.Phrase.model_validate(args))
                return {**result, "approval": "0" * 64} if args["note"] in stage.wrong else result

        yield Take()


class Pair(Scene):
    def __init__(self, env: Json, patch: pytest.MonkeyPatch, *, engine: bool = False) -> None:
        super().__init__(env, patch)
        self.stage = Stage()
        if not engine:
            patch.setattr(studio_performance, "ready", lambda: True)
            patch.setattr(policy, "asset_file", lambda _p, _d: Path("/unused"))
            patch.setattr(broker, "connect", self.stage.connect)

        async def paid(*args: Any, **kwargs: Any) -> None:
            pytest.fail("A model was called")

        for name in ("choose", "structured", "invoke"):
            patch.setattr(studio_planner, name, paid)
        install(env, self.space, SKILL)
        self.pin = next(c["pin"] for c in self.data("GET", self.route)["choices"] if c["name"] == SKILL)
        walk = phrases.Score.model_validate({"action": "approach", "travel_cm": 80, "beat": 33, "strength": 94, "lead": "L", "facing": 0, "accents": []})
        self.source = preview(Preview(source=Performance.model_validate({**sample(), "frames": 120, "pins": ["distance"]}), preset=walk))
        self.rev = self.data("GET", self.path)["revision"]
        self.rev["document"]["clips"][0].update(frames=120, performance=self.source)
        self.rev = self.save(self.path, self.rev)
        self.url = self.path + "/takes"

    def body(self, **changes: Any) -> Json:
        move = {"action": "approach", "travel_cm": 40, "beat": 33, "lead": "R", "facing": 0}
        base = {"revision_id": self.rev["id"], "clip_id": self.clip, "asset": ASSET, "pin": self.pin, "source": self.source, "feet": "source", "move": move, "versions": [CALM, RUSH]}
        return {**base, **changes}

    def order(self, body: Json | None = None, unique: str | None = None) -> list[Json]:
        items = self.data("POST", self.url, 202, json=body or self.body(), headers={"Idempotency-Key": unique or key()})["items"]
        assert [i["group"]["key"] for i in items] == ["A", "B"] and {i["group"]["id"] for i in items} == {items[0]["id"]}
        return items

    def pair(self, **changes: Any) -> list[Json]:
        return [self.finish(item["id"]) for item in self.order(self.body(**changes))]

    def draft(self, job: Json) -> Json:
        patch = job["motion"]["patch"]
        take = compose(self.source, patch["tracks"], None, patch["contacts"])
        assert policy.digest(take) == job["directive"]["approval"]
        return take

    def choose(self, job: Json, previous: str | None = None, expected: int = 200, **changes: Any) -> Json:
        body = {"job_id": job["id"], "approval": job["directive"]["approval"], "previous": previous, **changes}
        return self.request("POST", f"{self.url}/{job['group']['id']}/choice", expected, json=body).json()

    def edit(self, take: Json, expected: int = 200) -> Json:
        """Only the preflight, which is where a page first learns of a refusal."""
        document = json.loads(json.dumps(self.rev["document"]))
        document["clips"][0]["performance"] = take
        reply = self.request("POST", self.mine + "/preview", expected, json={"label": "Take", "document": document}, headers={"If-Match": '"' + self.rev["id"] + '"'})
        return reply.json()

    def adopt(self, take: Json) -> Json:
        self.rev["document"]["clips"][0]["performance"] = take
        self.rev = self.save(self.path, self.rev, "Adopted")
        return self.rev


@pytest.fixture
def pair(skill_http: Json, monkeypatch: pytest.MonkeyPatch) -> Pair:
    return Pair(skill_http, monkeypatch)


def test_only_the_chosen_take_reaches_the_cut(pair: Pair) -> None:
    s = pair
    calm, rush = s.pair()
    assert [j["state"] for j in (calm, rush)] == ["complete", "complete"], (calm["error"], rush["error"])
    assert [j["group"]["label"] for j in (calm, rush)] == ["克制", "急切"]
    assert calm["tokens"] is None and calm["model"] is None and "motion_phase" not in calm
    first, second = s.draft(calm), s.draft(rush)
    assert first != second and first["contacts"]["floor"] == second["contacts"]["floor"] == s.source["contacts"]["floor"]
    assert first["tracks"]["distance"] == second["tracks"]["distance"] == s.source["tracks"]["distance"]
    # Listed like any other receipt, in one place, without the frozen score.
    listed = {j["id"]: j for j in s.data("GET", s.job.rstrip("/") + "?branch_id=" + s.bid)["items"]}
    assert listed[rush["id"]] == rush and "choice" not in listed[calm["id"]]["group"]
    assert "gait" not in str(listed)
    for take in (first, second):
        assert s.edit(take, 409)["detail"] == "take_not_chosen"
    bake = {"revision_id": s.rev["id"], "clip_id": s.clip, "pin": s.pin, "asset": ASSET, "source": first, "quality": "review", "approve": True}
    for extra in ({}, {"plan_id": calm["id"]}):
        assert s.request("POST", s.route + "s", 409, json={**bake, **extra}, headers={"Idempotency-Key": key()}).json()["detail"] == "take_not_chosen"

    items = s.choose(rush)["data"]["items"]
    assert items[0]["group"]["choice"] == {"job_id": rush["id"], "approval": rush["directive"]["approval"]}
    assert s.edit(first, 409)["detail"] == "take_not_chosen"
    assert s.data("GET", s.path)["revision"]["document"]["clips"][0]["performance"] == s.source, "Choosing alone never edits the cut"
    assert s.edit(second)["data"]["impact"]["takes"] == [{"clip_id": s.clip, "job_id": rush["id"], "group": calm["id"], "key": "B", "label": "急切"}]
    # The director's own correction is their work, not the take.
    own = {**first, "tracks": {**first["tracks"], "nod": [{"frame": 0, "value": 5, "ease": "smooth"}]}}
    assert "takes" not in s.edit(own)["data"]["impact"]

    saved = s.adopt(second)
    assert s.data("GET", s.path)["revision"]["document"]["clips"][0]["performance"] == second
    assert s.data("GET", f"{s.path}/revisions/{saved['id']}")["impact"]["takes"][0]["key"] == "B"
    assert s.choose(calm, rush["id"], 412)["detail"] == "revision_changed"
    assert s.data("GET", s.job + calm["id"])["group"]["choice"]["job_id"] == rush["id"]


def test_the_same_request_is_the_same_pair(pair: Pair) -> None:
    s = pair
    unique = key()
    first = s.order(unique=unique)
    done = [s.finish(item["id"]) for item in first]
    assert s.order(unique=unique) == done and len(s.stage.calls) == 2
    headers = {"Idempotency-Key": unique}
    changed = s.body(versions=[CALM, {**RUSH, "strength": 90}])
    assert s.request("POST", s.url, 409, json=changed, headers=headers).json()["detail"] == "request_conflict"
    assert len(s.data("GET", s.job.rstrip("/"))["items"]) == 2
    fresh = {"Idempotency-Key": key()}
    s.request("POST", s.url, 404, json=s.body(), actor="other", headers=fresh)
    s.request("POST", s.url, 403, json=s.body(), actor="api", headers=fresh)
    s.choose(done[0], expected=404, job_id=key())
    s.request("POST", f"{s.url}/{key()}/choice", 404, json={"job_id": done[0]["id"], "approval": "a" * 64, "previous": None})
    s.request("POST", f"{s.url}/{done[0]['id']}/choice", 404, actor="other", json={"job_id": done[0]["id"], "approval": done[0]["directive"]["approval"], "previous": None})
    for fields, code, detail in (
        ({"feet": "new", "versions": [CALM, {**CALM, "label": "Again"}]}, 422, "takes_identical"),
        ({"move": {**s.body()["move"], "action": "cross"}}, 422, "feet_mismatch"),
        ({"versions": [CALM]}, 422, "invalid_studio_request"),
        ({"asset": "a" * 64}, 409, "performance_asset_changed"),
        ({"clip_id": key()}, 422, "invalid_plan"),
        ({"revision_id": s.rev["parent_id"]}, 412, "revision_changed"),
    ):
        assert s.request("POST", s.url, code, json=s.body(**fields), headers=fresh).json()["detail"] == detail
    assert len(s.stage.calls) == 2


def test_one_take_stops_and_continues_without_the_other(pair: Pair) -> None:
    s = pair
    s.stage.broken.add("Press on")
    calm, rush = s.pair()
    assert calm["state"] == "complete" and (rush["state"], rush["error"]) == ("interrupted", "job_interrupted")
    s.choose(calm)
    s.stage.broken.clear()
    s.request("POST", s.job + rush["id"] + "/resume", 404, actor="other")
    s.data("POST", s.job + rush["id"] + "/resume", 202)
    again = s.finish(rush["id"])
    assert again["state"] == "complete", again["error"]
    assert s.data("GET", s.job + calm["id"])["directive"] == calm["directive"]
    untouched = s.pair()[1]
    assert again["directive"]["approval"] == untouched["directive"]["approval"], "A continued take is the take it would have been"
    assert s.stage.calls == ["Hold back", "Press on", "Press on", "Hold back", "Press on"]
    # Finished work is not run twice.
    s.request("POST", s.job + rush["id"] + "/resume", 409)


def test_a_wrong_or_cancelled_take_leaves_its_partner_usable(pair: Pair) -> None:
    s = pair
    s.stage.wrong.add("Hold back")
    calm, rush = s.pair()
    assert (calm["state"], calm["error"], rush["state"]) == ("failed", "invalid_proposal", "complete")
    s.choose({**calm, "directive": rush["directive"]}, expected=409)
    assert s.choose(rush)["data"]["items"][0]["group"]["choice"]["job_id"] == rush["id"]

    s.stage.wrong.clear()
    s.stage.held = "Hold back"
    first, second = s.order()
    end = time.monotonic() + 20
    while len(s.stage.calls) < 3 and time.monotonic() < end:
        time.sleep(0.05)
    busy = s.request("POST", s.url, 409, json=s.body(), headers={"Idempotency-Key": key()}).json()
    assert busy["detail"] == "job_busy"
    assert s.data("POST", s.job + first["id"] + "/cancel")["state"] == "cancelled"
    s.stage.release.set()
    done = s.finish(second["id"])
    late = s.data("GET", s.job + first["id"])
    assert done["state"] == "complete" and late["state"] == "cancelled" and late["motion"]["patch"] is None
    assert s.edit(s.draft(done), 200), "The earlier pair already chose this very take"


def test_a_take_continues_while_its_partner_is_running(pair: Pair) -> None:
    s = pair
    s.stage.broken.add("Hold back")
    s.stage.held = "Press on"
    first, second = s.order()
    paused = s.finish(first["id"])
    assert paused["state"] == "interrupted"
    s.stage.broken.clear()
    s.data("POST", s.job + first["id"] + "/resume", 202)
    assert s.finish(first["id"])["state"] == "complete"
    assert s.data("GET", s.job + second["id"])["state"] == "running"
    s.stage.release.set()
    assert s.finish(second["id"])["state"] == "complete"


def test_a_brief_in_the_same_project_is_not_a_take(pair: Pair) -> None:
    """A review brief is a plan too, and keeps a digest of its own under `group`."""
    s = pair
    s.stage.broken.add("Press on")
    calm, rush = s.pair()
    with Session(s.env["engine"]) as db:
        row = db.get(StudioJob, calm["id"])
        assert row
        same = {k: getattr(row, k) for k in ("tenant_id", "owner_id", "project_id", "revision_id", "kind", "fingerprint", "created_at")}
        brief = StudioJob(**same, id=key(), request_id=key(), state="running", due_at=row.created_at + timedelta(hours=1), payload={"clip_id": None, "review_id": key(), "group": "a" * 64}, result={})
        db.add(brief)
        db.commit()
        found = brief.id
    assert {calm["id"], rush["id"]} <= {j["id"] for j in s.data("GET", s.job.rstrip("/") + "?branch_id=" + s.bid)["items"]}
    assert "group" not in s.data("GET", s.job + found)
    s.choose(calm)
    assert s.edit(s.draft(calm))["data"]["impact"]["takes"][0]["key"] == "A"
    # Only the other take of the pair may run beside this one.
    assert s.request("POST", s.job + rush["id"] + "/resume", 409).json()["detail"] == "job_busy"


def test_changing_the_choice_needs_the_one_on_screen(pair: Pair) -> None:
    s = pair
    calm, rush = s.pair()
    s.choose(calm)
    s.choose(calm)
    assert s.choose(rush, expected=409)["detail"] == "choice_changed"
    s.choose(rush, calm["id"])
    assert s.choose(calm, calm["id"], 409)["detail"] == "choice_changed"
    assert s.choose(calm, rush["id"], 409, approval="0" * 64)["detail"] == "performance_changed"
    assert s.edit(s.draft(rush))["data"]["impact"]["takes"][0]["job_id"] == rush["id"]
    s.edit(s.draft(calm), 409)


def test_lost_worker_and_revoked_grant(pair: Pair) -> None:
    s = pair
    s.stage.broken.add("Press on")
    calm, rush = s.pair()
    with Session(s.env["engine"]) as db:
        row = db.scalars(select(StudioJob).where(StudioJob.id == rush["id"])).one()
        assert row.payload["gait"]["usage"] == {} and row.payload["pair"]["feet"]["floor"] == s.source["contacts"]["floor"]
        # A process that died keeps its lease until it expires. The page then offers to continue.
        db.execute(update(StudioJob).where(StudioJob.id == rush["id"]).values(state="running", lease=key(), due_at=row.created_at))
        db.commit()
    s.stage.broken.clear()
    assert s.data("GET", s.job + rush["id"])["state"] == "interrupted"
    get_app_config().creative_studio.blender_rigs = ()
    assert s.choose(calm, expected=409)["detail"] == "performance_asset_changed"
    s.request("POST", s.job + rush["id"] + "/resume", 409)
    get_app_config().creative_studio.blender_rigs = (s.grant,)
    s.data("POST", s.job + rush["id"] + "/resume", 202)
    assert s.finish(rush["id"])["state"] == "complete"
    s.rev["document"]["clips"][0]["locked"] = True
    s.rev = s.save(s.path, s.rev, "Lock")
    assert s.choose(calm, expected=412)["detail"] == "revision_changed"
    assert s.request("POST", s.url, 409, json=s.body(), headers={"Idempotency-Key": key()}).json()["detail"] == "placement_locked"


@pytest.mark.skipif(not os.getenv("STUDIO_BLENDER_ROOT"), reason="Needs an isolated installed Studio engine")
def test_two_takes_through_the_private_server(skill_http: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    s = Pair(skill_http, monkeypatch, engine=True)
    calm, rush = s.pair()
    for job in (calm, rush):
        assert job["state"] == "complete", job["error"]
        assert job["directive"]["calls"][-1] == "compose_movement"
    assert s.draft(calm)["contacts"]["floor"] == s.draft(rush)["contacts"]["floor"] == s.source["contacts"]["floor"]
    assert calm["directive"]["approval"] != rush["directive"]["approval"]
    s.choose(calm)
    s.adopt(s.draft(calm))
