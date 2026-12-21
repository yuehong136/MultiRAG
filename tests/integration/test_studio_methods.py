"""Use exactly one copy of a method across ordinary tasks, Studio, interrupted execution and adoption."""

import asyncio
import threading
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from api.db.db_models import StudioMission, StudioShoot
from api.db.services import studio_runner
from common.app_config import get_app_config
from tests.integration.test_skill_use import call, grant
from tests.integration.test_studio_arc import sequence
from tests.integration.test_studio_continuity import Reel
from tests.integration.test_studio_missions import Stage, consent
from tests.support.creative_studio import key
from tests.support.skills_http import bootstrapped_engine as bootstrapped_engine
from tests.support.skills_http import image_http_api as image_http_api
from tests.support.skills_http import image_http_database as image_http_database
from tests.support.skills_http import image_resources as image_resources
from tests.support.skills_http import install, skill_complete, skill_request
from tests.support.skills_http import skill_http as skill_http

pytestmark = pytest.mark.integration
Json = dict[str, Any]


def choose(b: Stage, patch: pytest.MonkeyPatch) -> Json:
    grant(b.env, patch)
    row = b.put(b.body)
    where = {"provider": "studio", "space_id": row["series_id"], "skill_id": row["id"]}
    item = call(b.env, "/skill-use/preview", json={"host": "agent", "address": where})
    return {"host": "agent", "uses": [{"pin": item["pin"], "implicit": False, "files": []}]}


def test_agent_operation_auto_trials_and_reopens_in_studio(image_http_api: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    b = Reel(image_http_api, monkeypatch)
    methods = choose(b, monkeypatch)
    brief = sequence(b)
    brief["scope"]["methods"] = methods
    offer = b.send("/quote", brief)
    assert not offer["budget"]["calls"] and offer["context"]["methods"][0]["operation"] == b.body["package"]["recipe"]
    body = {"brief": brief, "expires": offer["expires"], "consent": consent(offer)}
    stamp = key()
    ready = b.done(b.send("", body, 202, stamp)["id"])
    assert ready["scope"]["methods"] == methods and ready["trial_id"]
    batch = b.done(ready["trial_id"])
    assert batch["state"] == "complete" and batch["scope"]["methods"] == methods
    assert [x["source"] for x in batch["steps"]] == [methods["uses"][0]["pin"]["skill_id"]] * 3
    assert b.send("", body, 202, stamp)["id"] == ready["id"]
    assert not b.calls
    assert b.full(batch["id"])["mission"]["parent_id"] == ready["id"]
    pick = {"picks": [{"shoot_id": batch["steps"][1]["shoot_id"], "variant": 0}]}
    audition = b.send("/" + batch["id"] + "/assembly", pick)
    assert audition["dispatches"] == 0 and audition["document"]["audio"] == b.rev["document"]["audio"]
    assert b.data("GET", b.path)["revision"] == b.rev
    changed = {**brief, "scope": {**brief["scope"], "methods": {**methods, "host": "studio"}}}
    assert b.send("/quote", changed)["context"]["methods"] == offer["context"]["methods"]
    assert b.send("", {**body, "brief": changed}, 409)["detail"] == "plan_changed"
    with Session(b.env["engine"]) as db:
        jobs = db.scalars(select(StudioShoot).where(StudioShoot.project_id == b.path.split("/")[-1])).all()
        assert len(jobs) == 3 and all(j.receipt["reservation"] == batch["id"] for j in jobs)


def test_guidance_is_disclosed_and_not_copied_into_receipts(skill_http: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    b = Stage(skill_http, monkeypatch)
    methods = choose(b, monkeypatch)
    space = skill_request(b.env, "POST", "/spaces", body={"name": "Personal rules"})
    release = skill_complete(b.env, install(b.env, space["id"], "1.0.0"))["result"]
    where = {"provider": "assets", "space_id": space["id"], "skill_id": release["skill_id"]}
    method = call(b.env, "/skill-use/preview", json={"address": where, "host": "chat"})
    methods["uses"].append({"pin": method["pin"], "implicit": False, "files": []})
    b.send("/quote", b.brief(methods=methods), 422)
    brief = b.brief(b.chat(), methods=methods)
    payload = b.prepare(brief)
    quoted = b.send("/quote", brief)["context"]
    assert "Orange manual" in quoted["methods"][1]["instructions"] and "nested bytes" not in str(quoted)
    ready = b.done(b.send("", payload, 202)["id"])
    assert ready["state"] == "ready" and len(b.calls) == 1
    assert b.calls[0]["content"]["methods"] == quoted["methods"]
    assert [o["tool"] for o in b.calls[0]["content"]["options"]] == ["camera/1"]
    assert "at/100 percent" in b.calls[0]["rules"] and "never milliseconds" in b.calls[0]["rules"]
    with Session(b.env["engine"]) as db:
        row = db.get(StudioMission, ready["id"])
        assert row and "Orange manual" not in str((row.scope, row.receipt))
    route, body, _ = b.schedule(ready)
    skill_complete(b.env, install(b.env, space["id"], "2.0.0"))
    assert b.send(route, body, 409)["detail"] == "method_unavailable"
    assert len(b.calls) == 1 and not b.recent()["items"]
    history = b.data("GET", b.base + "?branch_id=" + b.rev["branch_id"])
    assert [row["id"] for row in history["items"]] == [ready["id"]]


def test_checkpoint_does_not_replay_and_revalidates_activation(image_http_api: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    b = Stage(image_http_api, monkeypatch)
    methods = choose(b, monkeypatch)
    ready = b.done(b.send("", b.prepare(b.brief(methods=methods)), 202)["id"])
    route, body, _ = b.schedule(ready)
    start = threading.Event()
    release = threading.Event()
    run = studio_runner.run
    executions = []

    async def gated(*args: Any) -> None:
        executions.append(args[2])
        start.set()
        assert await asyncio.to_thread(release.wait, 10)
        await run(*args)

    monkeypatch.setattr(studio_runner, "run", gated)
    batch = b.send(route, body, 202)
    assert start.wait(8)
    path = "/" + batch["id"] + "/control"
    try:
        assert b.send(path, {"action": "pause", "epoch": 0})["state"] == "pausing"
    finally:
        release.set()
    paused = b.done(batch["id"])
    assert paused["state"] == "paused"
    resume = {"action": "resume", "epoch": 1, "consent": consent(paused["remaining"])}
    flags = get_app_config().skill_use
    active = flags.activation
    flags.activation = frozenset()
    assert b.send(path, resume, 409)["detail"] == "method_unavailable"
    assert executions == [body["shoots"][0]]
    flags.activation = active
    stamp = key()
    assert b.send(path, resume, request=stamp)["epoch"] == 2
    assert b.send(path, resume, request=stamp)["epoch"] == 2
    assert b.done(batch["id"])["state"] == "complete"
    assert executions == body["shoots"]


def test_lost_responses_reconcile_without_a_second_purchase_across_hosts(image_http_api: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    b = Stage(image_http_api, monkeypatch)
    methods = choose(b, monkeypatch)
    brief = b.brief(b.chat(), methods=methods)
    second = {**methods, "host": "studio", "uses": [{**methods["uses"][0], "implicit": True}]}
    other = {**brief, "scope": {**brief["scope"], "methods": second}}

    def preview(value: Json) -> Json:
        offer = b.send("/quote", value)
        return {"brief": value, "consent": consent(offer), "expires": offer["expires"]}

    first, stale = preview(brief), preview(other)
    stamp, bid = key(), b.rev["branch_id"]
    query = {"request_id": stamp, "branch_id": bid}
    assert b.send("/receipt", query) == {"mission_id": None}
    mid = b.send("", first, 202, stamp)["id"]
    assert b.done(mid)["state"] == "ready"
    assert b.send("", stale, 409)["detail"] == "plan_changed"
    assert b.data("GET", b.base + f"/{mid}?branch_id={bid}")["mission"]["id"] == mid
    b.request("GET", b.base + f"/{mid}?branch_id={key()}", 404)
    b.request("POST", b.base + "/receipt", 404, actor="other", json=query)
    monkeypatch.setattr(get_app_config().skill_use, "activation", frozenset())
    for _ in range(2):
        assert b.send("/receipt", query) == {"mission_id": mid}
    assert b.send("/receipt", {**query, "request_id": key()}) == {"mission_id": None}
    b.send("/receipt", {**query, "branch_id": key()}, 404)
    b.send("/receipt", {**query, "run": True}, 422)
    assert len(b.calls) == 1


def test_recut_retains_only_bound_camera_results_without_creating_other_shoots(image_http_api: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    b = Reel(image_http_api, monkeypatch)
    brief = sequence(b)
    brief["scope"]["methods"] = choose(b, monkeypatch)
    brief["scope"]["arc"]["pace"] = "steady"
    plan = b.done(b.send("", b.prepare(brief), 202)["id"])
    orig = b.done(plan["trial_id"])
    assert orig["state"] == "complete"
    config = orig["draft"]["steps"]
    assert len(config) == 3
    assert all(step["controls"] == {"strength": 100, "mirror": False, "reverse": False} for step in config)
    draft = {"reuse_from": orig["id"], "steps": [config[0], {**config[1], "controls": {**config[1]["controls"], "strength": 73}}, config[2]]}
    path = "/" + plan["id"]
    assert b.send(path + "/preflight", {**draft, "reuse_from": key()}, 409)["detail"] == "mission_scope"
    quote = b.send(path + "/preflight", draft, 201)
    ids = [e["offer"]["id"] for e in quote["entries"]]
    assert [e["offer"]["state"] for e in quote["entries"]] == ["complete", "quoted", "complete"]
    assert [x == old["shoot_id"] for x, old in zip(ids, orig["steps"], strict=True)] == [True, False, True]
    assert not quote["budget"]["calls"]
    body = {"consent": consent(quote), "shoots": ids, "draft": draft, "expires": quote["expires"]}
    assert b.send(path + "/batches", {**body, "expires": 1}, 409)["detail"] == "plan_expired"
    assert b.send(path + "/batches", {**body, "shoots": ids[::-1]}, 409)["detail"] == "plan_changed"
    rid = key()
    edited = b.done(b.send(path + "/batches", body, 202, rid)["id"])
    assert edited["state"] == "complete"
    assert b.send(path + "/batches", body, 202, rid)["id"] == edited["id"]
    assert [step.get("reused") for step in edited["steps"]] == [e.get("reused") for e in quote["entries"]]
    take_all = {"picks": [{"shoot_id": sid, "variant": 0} for sid in ids]}
    result = b.send("/" + edited["id"] + "/assembly", take_all)
    assert result["dispatches"] == 0 and result["document"]["audio"] == b.rev["document"]["audio"]
    assert result["document"]["board"] == b.rev["document"]["board"]
    assert result["document"]["clips"][3]["script"]["pins"][0]["exception"] == "flashback"
    assert b.data("GET", b.path)["revision"] == b.rev
    assert not b.calls
    sub = {"steps": config[:1], "reuse_from": orig["id"]}
    existing = b.send(path + "/preflight", sub, 201)
    alone = b.send(path + "/batches", {"consent": consent(existing), "draft": sub, "shoots": ids[:1], "expires": existing["expires"]}, 202)
    assert alone["state"] == "complete" and alone["steps"][0]["reused"]["batch_id"] == orig["id"]
    with Session(b.env["engine"]) as db:
        shots = db.scalars(select(StudioShoot).where(StudioShoot.project_id == b.path.split("/")[-1])).all()
        assert len(shots) == 4 and all(s.approval_id for s in shots)
        assert sum(s.receipt["reservation"] == edited["id"] for s in shots) == 1
        shot = next(s for s in shots if s.id == ids[0])
        item = shot.receipt["items"][0]
        shot.receipt = {**shot.receipt, "items": [{**item, "inspection": {**item["inspection"], "proxy_digest": "0" * 64}}]}
        db.commit()
    assert b.send("/" + edited["id"] + "/assembly", take_all, 409)["detail"] == "evidence_changed"
    assert b.send(path + "/preflight", draft, 409)["detail"] == "evidence_changed"
