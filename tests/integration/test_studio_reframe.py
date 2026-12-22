"""Real local camera takes of Lan with a controlled visual reviewer and no network inference."""

import json
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from api.db.db_models import StudioMission, StudioShoot, TenantModel
from api.db.services import studio_planner, studio_reframe
from api.db.services.studio_store import Json
from api.media import studio_character
from common.app_config import get_app_config
from tests.integration.test_studio_arc import sequence
from tests.integration.test_studio_continuity import Reel
from tests.integration.test_studio_critic import assessment
from tests.integration.test_studio_missions import consent
from tests.support.creative_studio import key
from tests.support.document_image_http import bootstrapped_engine as bootstrapped_engine
from tests.support.document_image_http import image_http_api as image_http_api
from tests.support.document_image_http import image_http_database as image_http_database
from tests.support.document_image_read_service import image_resources as image_resources

pytestmark = pytest.mark.integration


def character(b: Reel) -> None:
    doc = b.rev["document"]
    doc["shots"][0]["title"] = "星引 · 岚"
    for clip, pose in zip((doc["clips"][i] for i in (0, 1, 3)), studio_character.POSES, strict=True):
        asset = b.data(
            "POST", b.path + "/uploads", 201, files={"file": ("lan.webp", b.request("GET", "/creative/samples/lan/" + pose + "/poster").content, "image/webp")}, headers={"Idempotency-Key": key()}
        )
        take = key()
        doc["shots"][0]["takes"].append({"id": take, "asset_id": asset["id"]})
        clip["take_id"] = take
    b.sync()


def defect(content: Json) -> str:
    out = json.loads(assessment(content))
    for index in range(len(content["slots"])):
        finding = out[f"shot_{index + 1}"]
        finding["subject"] = {"grade": "clear", "image": content["slots"][index]["image"]}
        finding["continuity"] = {"grade": "clear", "image": 6 if index == 0 else 2}
    out["shot_2"]["framing"]["concern"] = "defect"
    return json.dumps(out)


def review(b: Reel, monkeypatch: pytest.MonkeyPatch) -> tuple[Json, Json]:
    character(b)
    plan = b.done(b.send("", b.prepare(sequence(b)), 202)["id"])
    before = b.full(b.done(plan["trial_id"])["id"])
    assert before["mission"]["state"] == "complete"
    mid = b.chat()
    b.flags.trial_models[mid] = frozenset(["ideas", "director_vision", "director_review"])
    monkeypatch.setattr(get_app_config().skill_use, "discovery", b.flags.enabled)
    monkeypatch.setattr(get_app_config().skill_use, "repair", b.flags.enabled)

    async def judge(cfg: Json, content: Json, *args: Any, stills: tuple[bytes, ...]) -> tuple[str, Json]:
        b.calls.append({"count": len(stills)})
        return defect(content), {"tokens": 43, "input": 19, "output": 24}

    monkeypatch.setattr(studio_planner, "structured", judge)
    brief = b.brief(mid, targets=[b.clip, b.second, b.fourth], inspect_id=plan["trial_id"], fields=["frames"], reframe=[b.second])
    return before, brief


def test_single_bound_reframe_only_after_explicit_grant(image_http_api: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    b = Reel(image_http_api, monkeypatch)
    before, brief = review(b, monkeypatch)
    prev = before["mission"]["id"]

    def selected(*targets: str) -> Json:
        return {**brief, "scope": {**brief["scope"], "reframe": list(targets)}}

    b.send("/quote", selected(b.third), 422)
    b.send("/quote", selected(b.second, b.second), 422)
    assert b.send("/quote", selected(b.fourth), 409)["detail"] == "repair_protected"
    assert b.data("GET", "/creative/director-models")["items"][0]["repair"]
    offer = b.send("/quote", brief)
    assert offer["reframe"] == [b.second] and offer["repair_rule"] == "framing/1"
    assert offer["budget"]["calls"] == 1 and len(offer["stills"]) == 12
    request = {"brief": brief, "expires": offer["expires"], "consent": consent(offer)}
    assert b.send("", {**request, "brief": selected(b.clip)}, 409)["detail"] == "plan_changed"
    with monkeypatch.context() as denied:
        denied.setattr(get_app_config().skill_use, "repair", frozenset())
        assert b.send("", request, 403)["detail"] == "repair_disabled"
    assert not b.calls
    stamp = key()
    result = b.done(b.send("", request, 202, stamp)["id"])
    assert result["state"] == "ready" and result["trial_id"], result["error"]
    assert b.send("", request, 202, stamp)["trial_id"] == result["trial_id"]
    fixed = b.done(result["trial_id"])
    assert fixed["parent_id"] == result["id"] and fixed["state"] == "complete", fixed["error"]
    assert fixed["budget"]["calls"] == 0 and [s["target_id"] for s in fixed["steps"]] == [b.second]
    assert b.full(prev) == before and b.data("GET", b.path)["revision"] == b.rev
    assert b.calls == [{"count": 12}]
    assert b.send("/quote", brief, 409)["detail"] == "repair_spent"
    again = {**brief, "scope": {**brief["scope"], "targets": [b.second], "inspect_id": fixed["id"]}}
    assert b.send("/quote", again, 409)["detail"] == "repair_spent"
    with Session(b.env["engine"]) as db:
        model = db.get(TenantModel, brief["model_id"])
        assert model and model.used_tokens == result["usage"]["tokens"] == 43
        row = db.get(StudioMission, result["id"])
        assert row and [e["state"] for e in row.receipt["events"]] == ["queued", "sending", "running", "ready"]
        children = list(db.scalars(select(StudioShoot).where(StudioShoot.project_id == row.project_id)))
        assert len(children) == 4 and sum(bool(c.receipt.get("reframe_owner")) for c in children) == 1
        old = next(c for c in children if c.receipt.get("reframe_owner"))
        new = next(c for c in children if c.receipt.get("repair_from"))
        assert old.receipt["reframe_owner"] == fixed["id"] and new.receipt["repair_from"]["source"] == old.id
        assert new.receipt["items"][0]["inspection"]["digest"] != old.receipt["items"][0]["inspection"]["digest"]
        assert new.receipt["items"][0]["inspection"]["frames"] == 72
    assert len(b.calls) == 1


def test_citations_and_concern_are_not_blanket_permission(image_http_api: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    b = Reel(image_http_api, monkeypatch)
    before, brief = review(b, monkeypatch)

    async def cautious(cfg: Json, content: Json, *args: Any, stills: tuple[bytes, ...]) -> tuple[str, Json]:
        out = json.loads(defect(content))
        out["shot_2"]["subject"] = "unknown"
        b.calls.append({"count": len(stills)})
        return json.dumps(out), {"tokens": 45, "input": 19, "output": 26}

    monkeypatch.setattr(studio_planner, "structured", cautious)
    plan = b.done(b.send("", b.prepare(brief), 202)["id"])
    assert plan["state"] == "ready" and not plan["trial_id"]
    finding = plan["proposal"]["findings"][1]
    assert finding["framing"] == "defect" and finding["subject"] == "unknown"
    assert not studio_reframe.qualified(plan["proposal"], [b.second])
    finding["subject"] = "clear"
    finding["evidence"].append(5)
    assert not studio_reframe.qualified(plan["proposal"], [b.clip])
    assert studio_reframe.qualified(plan["proposal"], [b.second]) == [b.second]
    finding["framing"] = "watch"
    assert not studio_reframe.qualified(plan["proposal"], [b.second])
    assert len(b.calls) == 1 and b.full(before["mission"]["id"]) == before


def test_repair_denied_after_review_is_preserved_as_advice(image_http_api: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    b = Reel(image_http_api, monkeypatch)
    before, brief = review(b, monkeypatch)

    async def revoked(cfg: Json, content: Json, *args: Any, stills: tuple[bytes, ...]) -> tuple[str, Json]:
        monkeypatch.setattr(get_app_config().skill_use, "repair", frozenset())
        b.calls.append({"count": len(stills)})
        return defect(content), {"tokens": 32, "input": 20, "output": 12}

    monkeypatch.setattr(studio_planner, "structured", revoked)
    plan = b.done(b.send("", b.prepare(brief), 202)["id"])
    assert plan["state"] == "ready" and not plan["trial_id"] and plan["error"] == "repair_disabled", plan["error"]
    assert plan["usage"]["tokens"] == 32 and plan["proposal"]["findings"][1]["framing"] == "defect"
    assert b.full(before["mission"]["id"]) == before and len(b.calls) == 1
    with Session(b.env["engine"]) as db:
        model = db.get(TenantModel, brief["model_id"])
        assert model and model.used_tokens == 32
        children = list(db.scalars(select(StudioShoot).where(StudioShoot.project_id == b.path.split("/")[-1])))
        assert len(children) == 3 and not any(c.receipt.get("reframe_owner") for c in children)


def test_compare_and_audition_do_not_replace_verified_placements(image_http_api: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    b = Reel(image_http_api, monkeypatch)
    before, brief = review(b, monkeypatch)
    report = b.done(b.send("", b.prepare(brief), 202)["id"])
    fixed = b.done(report["trial_id"])
    base = "/" + fixed["id"]
    url = b.base + base + "/comparison?branch_id="
    page = url + b.rev["branch_id"]
    b.request("GET", url + key(), 404)
    b.request("GET", page, 404, actor="other")
    b.request("GET", page.replace(fixed["id"], report["id"]), 409)
    comparison = b.data("GET", page)
    assert comparison["findings"] == report["proposal"]["findings"]
    assert comparison["origin_id"] == before["mission"]["id"] and comparison["report_id"] == report["id"]
    assert comparison["rule"] == "framing/1" and comparison["automatic"]
    originals = [child["items"][0]["inspection"] for child in before["shoots"]]
    assert comparison["before"] == originals
    assert [a["digest"] for a in comparison["assets"]] == [r["digest"] for r in originals]
    assert comparison["exceptions"] == [b.fourth]
    assert comparison["retainable"] == [b.clip, b.fourth], [(f["verdict"], f["target_id"], v["flags"]) for f, v in zip(comparison["findings"], originals, strict=True)]
    (new,) = comparison["after"]
    assert new["target_id"] == b.second and new["digest"] != originals[1]["digest"]
    assemble = base + "/assembly"
    pick = {"picks": [{"shoot_id": new["shoot_id"], "variant": 0}], "comparison": comparison["proof"]}
    joined = {**pick, "keep": [b.fourth, b.clip]}
    b.send(assemble, {**joined, "comparison": None}, 422)
    b.send(assemble, {**joined, "keep": [b.clip, b.clip]}, 422)
    b.send(assemble, {**joined, "keep": [b.second]}, 409)
    b.send(assemble, {**joined, "keep": [b.third]}, 409)
    b.send(assemble, {**joined, "comparison": key() * 2}, 409)
    b.send(assemble, {**joined, "picks": [{"shoot_id": originals[0]["shoot_id"], "variant": 0}]}, 409)
    changed = b.send(assemble, pick)
    assert [p["id"] for p in changed["impact"]["placements"]] == [b.second]
    audition = b.send(assemble, joined)
    assert audition == b.send(assemble, {**joined, "keep": list(reversed(joined["keep"]))})
    assert audition["dispatches"] == 0 and {p["id"] for p in audition["impact"]["placements"]} == {b.clip, b.second, b.fourth}
    previous = b.rev["document"]
    cut = audition["document"]
    assert cut["audio"] == previous["audio"] and cut["book"] == previous["book"]
    assert [c.get("script") for c in cut["clips"]] == [c.get("script") for c in previous["clips"]]
    assets = {take["id"]: take["asset_id"] for take in cut["shots"][0]["takes"]}
    assert [assets[cut["clips"][i]["take_id"]] for i in (0, 1, 3)] == [originals[0]["asset_id"], new["asset_id"], originals[2]["asset_id"]]
    assert b.full(before["mission"]["id"]) == before and b.data("GET", b.path)["revision"] == b.rev
    with Session(b.env["engine"]) as db:
        child = db.get(StudioShoot, new["shoot_id"])
        assert child
        child.receipt = {**child.receipt, "repair_from": {**child.receipt["repair_from"], "binding": key() * 2}}
        db.commit()
    b.request("GET", page, 409)
    assert b.send(assemble, joined, 409)["detail"] == "evidence_changed"
    assert b.calls == [{"count": 12}]
