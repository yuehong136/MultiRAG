"""HTTP, real media and isolated planner boundary tests for project-wide proposals and decisions."""

import asyncio
import base64
import json
import threading
import time
from datetime import UTC, datetime, timedelta
from io import BytesIO
from typing import Any

import pytest
from PIL import Image
from sqlalchemy.orm import Session

from api.db.db_models import StudioMission, TenantModel
from api.db.model_contract import MODEL_TYPE_BITS
from api.db.services import studio_adapters, studio_mission_worker, studio_missions, studio_planner, studio_runner
from api.media.studio_mission import Consent
from api.media.studio_protocol import StudioError
from common.app_config import get_app_config
from tests.integration.test_studio_skills import Lab
from tests.support.creative_studio import key
from tests.support.document_image_http import bootstrapped_engine as bootstrapped_engine
from tests.support.document_image_http import image_http_api as image_http_api
from tests.support.document_image_http import image_http_database as image_http_database
from tests.support.document_image_read_service import image_resources as image_resources

pytestmark = pytest.mark.integration
Json = dict[str, Any]


def consent(offer: Json, **overrides: Any) -> Json:
    return {
        "proof": offer["proof"],
        **{field: offer["budget"][field] for field in ("calls", "cny_micros", "usd_micros", "unpriced")},
        "accept_metered": True,
        "accept_unknown": True,
        "acknowledge_previous": True,
        **overrides,
    }


class Stage(Lab):
    def __init__(self, env: Json, patch: pytest.MonkeyPatch) -> None:
        super().__init__(env, patch)
        self.flags = get_app_config().creative_studio
        self.flags.director = self.flags.enabled
        self.base = self.path + "/missions"
        self.second = key()
        self.hidden = key()
        doc = self.rev["document"]
        doc["shots"][0]["note"] = "private note"
        doc["clips"].extend([{**doc["clips"][0], "id": self.second}, {**doc["clips"][0], "id": self.hidden, "locked": True}])
        self.sync()
        self.calls: list[Json] = []

        async def simulate(_cfg: Json, content: Json, _rules: str, _schema: type[Any], name: str, _limit: int, *, stills: tuple[bytes, ...]) -> tuple[str, Json]:
            assert name == "studio_treatment"
            self.calls.append({"content": content, "stills": stills, "rules": _rules})
            beats = [{"slot": c["slot"], "option": 1, "reason": "Open", "value": "", "strength": 94, "reverse": False, "mirror": False} for c in content["slots"] if c["editable"]]
            raw = {"title": "Departure", "overview": "Slow down", "attention": ["Match shots"], "beats": beats}
            return json.dumps(raw), {"tokens": 20, "input": 10, "output": 10}

        patch.setattr(studio_planner, "structured", simulate)

    def sync(self) -> None:
        self.rev = self.save(self.path, self.rev, "two beats")
        self.match = {"If-Match": '"' + self.rev["id"] + '"'}

    def brief(self, model: str | None = None, **extras: Any) -> Json:
        return {"scope": {"revision_id": self.rev["id"], "targets": [self.second, self.clip], "language": "zh", **extras}, "model_id": model, "goal": "private goal" if model else ""}

    def send(self, suffix: str, payload: Json, expected: int = 200, request: str | None = None) -> Json:
        response = self.request("POST", self.base + suffix, expected, headers={**self.match, "Idempotency-Key": request or key()}, json=payload).json()
        return response.get("data", response)

    def full(self, mid: str) -> Json:
        return self.data("GET", self.base + "/" + mid)

    def done(self, mid: str) -> Json:
        for _ in range(220):
            result = self.full(mid)["mission"]
            if result["state"] not in ("queued", "running", "sending", "stopping", "pausing"):
                return result
            time.sleep(0.07)
        pytest.fail("mission timeout")

    def prepare(self, brief: Json) -> Json:
        offer = self.send("/quote", brief)
        return {"brief": brief, "expires": offer["expires"], "consent": consent(offer)}

    def schedule(self, plan: Json, **edits: Json) -> tuple[str, Json, Json]:
        path = "/" + plan["id"]
        draft = {
            "steps": [{**{field: beat[field] for field in ("target_id", "source", "value", "controls")}, **edits.get(beat["target_id"], {})} for beat in plan["proposal"]["beats"] if beat["source"]]
        }
        quote = self.send(path + "/preflight", draft, 201)
        body = {"draft": draft, "shoots": [item["offer"]["id"] for item in quote["entries"]], "consent": consent(quote)}
        return path + "/batches", body, quote

    def propose(self, **opts: Any) -> Json:
        mission = self.send("", self.prepare(self.brief(**opts)), 202)
        return self.done(mission["id"])


def test_owner_controlled_scope_and_explicit_approval(image_http_api: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    b = Stage(image_http_api, monkeypatch)
    model = b.chat()
    assert b.data("GET", "/creative/capabilities")["director"]
    assert not b.data("GET", "/creative/director-models")["items"][0]["vision"]
    brief = b.brief(model, references=[b.hidden], fields=["frames"])
    assert b.send("/quote", brief, 403)["detail"] == "mission_vision"
    b.flags.trial_models[model] = frozenset(["ideas", "director_vision"])
    assert b.data("GET", "/creative/director-models")["items"][0]["vision"]
    quote = b.send("/quote", brief)
    assert not b.calls and quote["budget"]["calls"] == 1
    assert len(quote["stills"]) == 3 and [s["editable"] for s in quote["context"]["slots"]] == [True, True, False]
    assert not any(x in str(quote["context"]) for x in (model, b.image, b.clip, "private note", "private goal"))
    with Image.open(BytesIO(base64.b64decode(quote["stills"][0]))) as im:
        assert im.format == "JPEG" and max(im.size) == 512
    body = {"brief": brief, "expires": quote["expires"], "consent": consent(quote)}
    assert b.send("", {**body, "consent": consent(quote, calls=0)}, 409)["detail"] == "budget_changed"
    assert b.send("", {**body, "consent": consent(quote, accept_unknown=False, accept_metered=False)}, 409)["detail"] == "approval_required"
    assert b.send("", {**body, "brief": {**brief, "goal": "different"}}, 409)["detail"] == "plan_changed"
    assert b.send("", {**body, "expires": 1}, 409)["detail"] == "plan_expired"
    assert not b.calls
    request = key()
    plan = b.send("", body, 202, request)
    result = b.done(plan["id"])
    assert result["state"] == "ready", result
    assert result["usage"]["tokens"] == 20
    assert [o["target_id"] for o in result["proposal"]["beats"]] == [b.clip, b.second]
    assert b.send("", body, 202, request)["id"] == plan["id"]
    assert len(b.calls) == 1 and b.calls[0]["content"] == {**quote["context"], "goal": "private goal"}
    assert [base64.b64decode(s) for s in quote["stills"]] == list(b.calls[0]["stills"])
    with Session(b.env["engine"]) as db:
        row = db.get(StudioMission, plan["id"])
        assert row and not any(v in str((row.scope, row.receipt)) for v in ("private goal", "private note", "test-only-secret", quote["stills"][0][:80]))
    b.request("GET", b.base + "/" + plan["id"], 404, actor="other")
    assert b.data("GET", b.base + "?branch_id=" + b.rev["branch_id"])["items"][0]["title"] == "Departure"
    assert b.send("/quote", b.brief(model, previous_id=plan["id"]), 409)["detail"] == "mission_previous"
    follow = b.send("/quote", b.brief(model, previous_id=plan["id"], fields=["frames"], references=[b.hidden]))
    assert follow["context"]["slots"][0]["previous"]["reason"] == "Open"
    b.flags.director = frozenset()
    b.send("/quote", brief, 403)
    assert b.done(plan["id"])["state"] == "ready"


def test_local_scope_fences_and_replay(image_http_api: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    b = Stage(image_http_api, monkeypatch)
    assert b.send("/quote", b.brief(targets=[b.hidden]), 409)["detail"] == "placement_locked"
    assert b.send("/quote", b.brief(targets=[b.layer]), 409)["detail"] == "mission_no_tools"
    b.send("/quote", b.brief(references=[b.clip]), 422)
    b.send("/quote", b.brief(fields=["notes"]), 422)
    edit = b.put(b.body)
    body = b.prepare(b.brief(skills=[edit["id"]]))
    request = key()
    plan = b.send("", body, 202, request)
    assert not b.calls and not plan["sent"] and plan["state"] == "ready" and plan["budget"]["calls"] == 0
    assert plan["proposal"]["beats"][0]["source"] == edit["id"]
    b.send("", {**body, "expires": 1}, 409, request)
    b.retire(edit)
    b.send("", body, 404)
    headers = b.match
    b.sync()
    b.send("", body, 412)
    b.send("", body, 409, request)
    b.match = headers
    assert b.send("", body, 202, request)["id"] == plan["id"]


def test_unknown_planner_dispatch_needs_new_decision(image_http_api: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    b = Stage(image_http_api, monkeypatch)
    model = b.chat()

    async def interrupted(*args: Any, **kwargs: Any) -> None:
        b.calls.append({})
        raise StudioError("dispatch_unknown")

    monkeypatch.setattr(studio_planner, "structured", interrupted)
    brief = b.brief(model, fields=["notes"])
    body = b.prepare(brief)
    assert b.done(b.send("", body, 202)["id"])["state"] == "uncertain"
    assert b.send("", body, 409)["detail"] == "plan_changed"
    quote = b.send("/quote", brief)
    assert quote["budget"]["previous"]
    repeat = {**body, "expires": quote["expires"], "consent": consent(quote, acknowledge_previous=False)}
    assert b.send("", repeat, 409)["detail"] == "check_previous"
    assert len(b.calls) == 1
    assert b.done(b.send("", {**repeat, "consent": consent(quote)}, 202)["id"])["state"] == "uncertain"
    assert len(b.calls) == 2


def test_audition_is_reversible_scoped_and_editable(image_http_api: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    b = Stage(image_http_api, monkeypatch)
    fonts = b.data("GET", "/creative/capabilities")["fonts"]
    title = key()
    b.rev["document"]["board"]["layers"].append({"kind": "text", "text": "开场", "id": title, "font": fonts[0]["key"], "size": 60})
    b.sync()
    plan = b.propose(targets=[title, b.clip, b.second], references=[b.hidden])
    edits: dict[str, Json] = {title: {"value": "路过海岸"}, b.second: {"source": "reveal", "controls": {"strength": 78, "reverse": True}}}
    route, body, quote = b.schedule(plan, **edits)
    assert not b.calls and quote["budget"]["calls"] == 0 and not b.recent()["items"]
    assert [i["direction"]["target_id"] for i in quote["entries"]] == [b.clip, b.second, title]
    assert b.send("/" + plan["id"] + "/preflight", {"steps": [{"target_id": b.hidden, "source": "push"}]}, 409)["detail"] == "mission_scope"
    assert b.send(route, {**body, "shoots": list(reversed(body["shoots"]))}, 409)["detail"] == "plan_changed"
    assert b.send(route, {**body, "consent": consent(quote, usd_micros=1000)}, 409)["detail"] == "budget_changed"
    request = key()
    batch = b.send(route, body, 202, request)
    assert b.send(route, body, 202, request)["id"] == batch["id"]
    done = b.done(batch["id"])
    assert done["state"] == "complete", done
    assert not b.calls and len(b.full(done["id"])["assets"]) == 5
    assert b.send(route, body, 409)["detail"] == "already_approved"
    url = "/" + batch["id"] + "/assembly"
    payload = {"picks": [{"shoot_id": body["shoots"][2], "variant": 1}, {"shoot_id": body["shoots"][0], "variant": 0}]}
    result = b.send(url, payload)
    assert result == b.send(url, payload)
    assert result["dispatches"] == 0 and result["base"] == b.rev["id"]
    assert {u["id"] for u in result["impact"]["placements"]} == {b.clip, title}
    doc = result["document"]
    old = b.rev["document"]
    assert doc["board"]["layers"][-1]["text"] == "「路过海岸」" and doc["board"]["layers"][-1]["kind"] == "text"
    assert doc["clips"][1:] == old["clips"][1:] and doc["clips"][0]["take_id"] != old["clips"][0]["take_id"]
    assert doc["shots"][0]["takes"][:-1] == old["shots"][0]["takes"]
    assert b.data("GET", b.path)["revision"] == b.rev
    b.send(url, {"picks": [{"shoot_id": key(), "variant": 0}]}, 409)
    b.send(url, {"picks": [{"shoot_id": body["shoots"][0], "variant": 1}]}, 409)
    rev = b.save(b.path, {**b.rev, "document": doc}, "Approved")
    assert rev["document"] == doc
    b.send(url, payload, 412)
    assert b.full(batch["id"])["mission"]["state"] == "complete"


def gate(b: Stage, monkeypatch: pytest.MonkeyPatch) -> tuple[Json, threading.Event]:
    start = threading.Event()
    release = threading.Event()
    run = studio_runner.run

    async def gated(*args: Any) -> None:
        start.set()
        assert await asyncio.to_thread(release.wait, 10)
        await run(*args)

    monkeypatch.setattr(studio_runner, "run", gated)
    route, body, _ = b.schedule(b.propose())
    result = b.send(route, body, 202)
    assert start.wait(5)
    return result, release


def test_pause_resume_rechecks_remainder_and_fences_other_tabs(image_http_api: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    b = Stage(image_http_api, monkeypatch)
    batch, release = gate(b, monkeypatch)
    path = "/" + batch["id"] + "/control"
    try:
        payload = {"action": "pause", "epoch": 0}
        request = key()
        assert b.send(path, payload, request=request)["state"] == "pausing"
        assert b.send(path, payload, request=request)["epoch"] == 1
        assert b.send(path, payload, 409)["detail"] == "run_changed"
        assert b.send(path, {**payload, "action": "stop"}, 409, request)["detail"] == "request_conflict"
        assert b.send("", b.prepare(b.brief()), 409)["detail"] == "job_busy"
    finally:
        release.set()
    stopped = b.done(batch["id"])
    assert stopped["state"] == "paused"
    assert [s["state"] for s in stopped["steps"]] == ["complete", "pending"]
    resume = {"action": "resume", "epoch": 1, "consent": consent(stopped["remaining"])}
    b.send(path, {**resume, "consent": consent(stopped["remaining"], calls=1)}, 409)
    request = key()
    result = b.send(path, resume, request=request)
    assert result["epoch"] == 2
    assert b.send(path, resume, request=request)["id"] == batch["id"]
    assert b.done(batch["id"])["state"] == "complete"
    assert len(b.recent()["items"]) == 2


def test_disable_allows_stop_but_no_new_calls(image_http_api: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    b = Stage(image_http_api, monkeypatch)
    batch, release = gate(b, monkeypatch)
    try:
        b.flags.director = frozenset()
        assert b.send("/" + batch["id"] + "/control", {"action": "stop", "epoch": 0})["state"] == "stopping"
    finally:
        release.set()
    done = b.done(batch["id"])
    assert done["state"] == "stopped"
    assert done["steps"][1]["state"] == "skipped" and not b.calls
    assert len(b.recent()["items"]) == 1


def test_old_revision_between_approved_steps_stops_new_work(image_http_api: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    b = Stage(image_http_api, monkeypatch)
    batch, release = gate(b, monkeypatch)
    try:
        b.sync()
    finally:
        release.set()
    done = b.done(batch["id"])
    assert done["state"] == "failed", done
    assert done["steps"][1]["state"] == "skipped" and len(b.recent()["items"]) == 1


def test_paid_route_is_explicit_and_unknown_submission_halts_next_step(image_http_api: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    b = Stage(image_http_api, monkeypatch)
    model = b.chat()
    image = key()
    with Session(b.env["engine"]) as db:
        registration = db.get(TenantModel, model)
        assert registration
        db.add(TenantModel(id=image, provider_id=registration.provider_id, instance_id=registration.instance_id, model_name="gpt-image-2.5-flare", model_type=MODEL_TYPE_BITS["image_generation"]))
        db.commit()
    b.flags.trial_models[image] = frozenset(["whole"])
    calls = []

    async def paint(*args: Any, **opts: Any) -> tuple[str, Json]:
        beats = [{"slot": i, "option": 5, "reason": "Match time", "strength": 100, "mirror": False, "reverse": False, "value": "soft spring sun"} for i in [1, 2]]
        return json.dumps({"title": "Light", "overview": "Unify", "attention": [], "beats": beats}), {"tokens": 4}

    async def lose(*args: Any) -> None:
        calls.append(1)
        raise TimeoutError("private data")

    monkeypatch.setattr(studio_planner, "structured", paint)
    monkeypatch.setattr(studio_adapters, "edit", lose)
    invalid = b.propose(model=model)
    assert invalid["state"] == "failed" and invalid["error"] == "invalid_proposal" and invalid["usage"]["tokens"] == 4
    plan = b.propose(model=model, image_id=image)
    assert plan["state"] == "ready"
    route, body, quote = b.schedule(plan)
    assert quote["budget"]["calls"] == 2 and not calls
    b.send("/" + plan["id"] + "/preflight", {"steps": [{"target_id": b.clip, "source": "relight", "value": "changed"}]}, 409)
    assert b.send(route, {**body, "consent": consent(quote, calls=1)}, 409)["detail"] == "budget_changed"
    assert not calls
    batch = b.send(route, body, 202)
    done = b.done(batch["id"])
    assert done["state"] == "uncertain", done
    assert [s["state"] for s in done["steps"]] == ["uncertain", "skipped"]
    assert len(calls) == 1 and "private data" not in str(b.full(done["id"]))
    _, _, retry = b.schedule(plan)
    assert retry["budget"]["previous"] and len(calls) == 1


def test_planner_receipt_fences_new_keys_and_compares_only_disclosed_beats(image_http_api: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    b = Stage(image_http_api, monkeypatch)
    model = b.chat()
    first = b.prepare(b.brief(model))
    original = b.done(b.send("", first, 202)["id"])
    assert original["state"] == "ready"
    assert b.send("", first, 409)["detail"] == "plan_changed"  # A new idempotency key does not buy another call.
    assert len(b.calls) == 1
    following = b.propose(model=model, previous_id=original["id"], targets=[b.clip], references=[b.second])
    detail = b.full(following["id"])
    assert following["parent_id"] == original["id"]
    assert detail["baseline"] == original["proposal"]["beats"][:1]
    assert len(b.calls) == 2
    assert b.send("/quote", b.brief(key(), previous_id=original["id"]), 409)["detail"] == "mission_previous"
    again = b.prepare(b.brief(model))
    assert first["consent"]["proof"] != again["consent"]["proof"]
    assert b.done(b.send("", again, 202)["id"])["state"] == "ready"
    assert len(b.calls) == 3


def test_expired_final_checkpoint_projects_settled_children_without_dispatch(image_http_api: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    b = Stage(image_http_api, monkeypatch)
    route, body, _ = b.schedule(b.propose())
    result = b.done(b.send(route, body, 202)["id"])
    assert result["state"] == "complete"
    with Session(b.env["engine"]) as db:
        row = db.get(StudioMission, result["id"])
        assert row
        # Simulate the process exiting after the last child committed, before acknowledging the final step.
        a, z = row.receipt["steps"]
        row.receipt = {**row.receipt, "steps": [a, {**z, "state": "active"}]}
        row.state = "running"
        row.due_at = datetime.now(UTC) - timedelta(minutes=1)
        db.commit()
    recovered = b.full(result["id"])["mission"]
    assert recovered["state"] == "complete" and not recovered["remaining"] and not recovered["error"]
    assert recovered["steps"] == result["steps"]
    latest = b.data("GET", b.base + "?branch_id=" + b.rev["branch_id"])["items"][0]
    assert (latest["state"], latest["completed"]) == ("complete", 2)
    assert not b.calls and len(b.recent()["items"]) == 2
    with Session(b.env["engine"]) as db:
        row = db.get(StudioMission, result["id"])
        assert row and row.state == "running"  # Observing the task must not acquire or extend its lease.


def test_lost_planner_dispatch_is_never_silently_retried(image_http_api: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    b = Stage(image_http_api, monkeypatch)
    model = b.chat()
    brief = b.brief(model)
    body = b.prepare(brief)
    request = key()

    async def lost(*args: Any) -> None:
        return None

    monkeypatch.setattr("api.db.services.studio_director.run", lost)
    queued = b.send("", body, 202, request)
    with Session(b.env["engine"]) as db:
        row = db.get(StudioMission, queued["id"])
        assert row and row.state == "queued"
        row.state = "sending"
        row.receipt = {"sent": True}
        row.due_at = datetime.now(UTC) - timedelta(seconds=1)
        db.commit()
    assert b.send("", body, 202, request)["state"] == "uncertain"
    assert b.send("", body, 409)["detail"] == "plan_changed"
    next_offer = b.send("/quote", brief)
    assert next_offer["budget"]["previous"] and not b.calls
    assert b.full(queued["id"])["mission"]["error"] == "job_interrupted"


def test_paused_reservations_disclose_route_but_cannot_be_approved_separately(image_http_api: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    b = Stage(image_http_api, monkeypatch)
    model = b.chat()
    image = key()
    with Session(b.env["engine"]) as db:
        registration = db.get(TenantModel, model)
        assert registration
        db.add(TenantModel(id=image, provider_id=registration.provider_id, instance_id=registration.instance_id, model_name="gpt-image-2.5-flare", model_type=MODEL_TYPE_BITS["image_generation"]))
        db.commit()
    b.flags.trial_models[image] = frozenset(["whole"])

    async def paint(*args: Any, **opts: Any) -> tuple[str, Json]:
        beat = {"slot": 1, "option": 5, "reason": "Dawn", "strength": 100, "mirror": False, "reverse": False, "value": "soft spring sun"}
        return json.dumps({"title": "Light", "overview": "Unify", "attention": [], "beats": [beat]}), {"tokens": 4}

    async def delay(*args: Any) -> None:
        return None

    monkeypatch.setattr(studio_planner, "structured", paint)
    monkeypatch.setattr(studio_mission_worker, "run", delay)
    route, body, offer = b.schedule(b.propose(model=model, image_id=image, targets=[b.clip]))
    result = b.send(route, body, 202)
    path = "/" + result["id"] + "/control"
    b.send(path, {"action": "pause", "epoch": 0})
    info = b.full(result["id"])
    remaining = info["mission"]["remaining"]
    assert not info["shoots"] and not info["assets"]
    [target] = remaining["routes"]
    assert target["name"] == "gpt-image-2.5-flare" and target["provider"] and target["instance"]
    assert set(target) == {"shoot_id", "name", "provider", "instance", "seconds"}
    [item] = offer["entries"]
    assert b.approve(item["offer"], item["direction"], 409)["detail"] == "already_approved"
    b.flags.trial_models[image] = frozenset()
    assert b.send(path, {"action": "resume", "epoch": 1, "consent": consent(remaining)}, 409)["detail"] == "route_unavailable"
    assert b.send(path, {"action": "stop", "epoch": 1})["state"] == "stopped"
    assert not b.recent()["items"]


def test_metered_lines_without_a_price_require_both_decisions() -> None:
    costs: list[Json] = [
        {"basis": "local", "calls": 0},
        {"basis": "estimate", "currency": "USD", "calls": 1, "amount_micros": 2700},
        {"basis": "estimate", "currency": "CNY", "calls": 1, "amount_micros": 1100},
        {"basis": "metered", "currency": "USD", "calls": 1, "amount_micros": None},
    ]
    amount = studio_missions.budget(costs, False)
    assert amount == {"usd_micros": 2700, "cny_micros": 1100, "calls": 3, "unpriced": 1, "unknown": True, "metered": True, "previous": False}
    proof = "b" * 64
    grant = consent({"proof": proof, "budget": amount})
    for flag in ("accept_unknown", "accept_metered"):
        with pytest.raises(StudioError) as err:
            studio_missions.authorize(Consent.model_validate({**grant, flag: False}), proof, amount)
        assert err.value.code == "approval_required"
    studio_missions.authorize(Consent.model_validate(grant), proof, amount)
