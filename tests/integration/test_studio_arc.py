"""Exercise planning and local camera continuation through real Studio HTTP boundaries."""

import json
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from api.db.db_models import StudioMission, StudioShoot
from api.db.services import studio_planner
from tests.integration.test_studio_continuity import Reel
from tests.integration.test_studio_missions import consent
from tests.support.creative_studio import key
from tests.support.document_image_http import bootstrapped_engine as bootstrapped_engine
from tests.support.document_image_http import image_http_api as image_http_api
from tests.support.document_image_http import image_http_database as image_http_database
from tests.support.document_image_read_service import image_resources as image_resources

pytestmark = pytest.mark.integration
Json = dict[str, Any]


def sequence(b: Reel, model: str | None = None, automatic: bool = True) -> Json:
    return b.brief(
        model, targets=[b.fourth, b.second, b.clip], arc={"pace": "rise", "samples": [b.fourth, b.clip] if model else [], "auto_trial": automatic}, fields=["looks", "frames"] if model else []
    )


def suggest(content: Json) -> str:
    links = [{"scene": g["scene"], "entry": "Harbour", "exit": "Wake", "match": "Pale sky"} for g in content["sequence"]["groups"] if g["editable"]]
    beats = [{"slot": c["slot"], "option": 1, "reason": "Pull closer", "value": "", "strength": 90, "reverse": False, "mirror": False} for c in content["slots"] if c["editable"]]
    return json.dumps({"title": "Return", "overview": "Build tension", "attention": [], "beats": beats, "links": links})


def test_camera_autotrial_uses_one_receipt_and_no_network(image_http_api: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    b = Reel(image_http_api, monkeypatch)
    brief = sequence(b)
    quote = b.send("/quote", brief)
    assert quote["budget"]["calls"] == 0 and not quote["stills"]
    pkg = {"brief": brief, "expires": quote["expires"], "consent": consent(quote)}
    stamp = key()
    first = b.send("", pkg, 202, stamp)
    ready = b.done(first["id"])
    assert ready["state"] == "ready" and ready["trial_id"], ready
    batch = b.done(ready["trial_id"])
    assert batch["state"] == "complete" and batch["budget"]["calls"] == 0
    assert [s["source"] for s in batch["steps"]] == ["push", "drift", "reveal"]
    assert [s["target_id"] for s in batch["steps"]] == [b.clip, b.second, b.fourth]
    assert not b.calls
    assert b.send("", pkg, 202, stamp)["trial_id"] == batch["id"]
    with Session(b.env["engine"]) as db:
        assert len(list(db.scalars(select(StudioShoot).where(StudioShoot.project_id == b.path.split("/")[-1])))) == 3
    assert b.data("GET", b.path)["revision"]["id"] == b.rev["id"]
    assert not b.data("GET", b.map + "?revision_id=" + b.rev["id"], headers=b.match)["groups"][3]["scripted"]


def test_typed_scene_bridges_and_authorized_subset(image_http_api: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    b = Reel(image_http_api, monkeypatch)
    mid = b.chat()
    b.flags.trial_models[mid] = frozenset(["ideas", "director_vision"])

    async def model(_cfg: Json, content: Json, _rules: str, _schema: type[Any], name: str, _limit: int, *, stills: tuple[bytes, ...]) -> tuple[str, Json]:
        assert name == "studio_sequence" and len(stills) == 2
        b.calls.append(content)
        return suggest(content), {"tokens": 50, "input": 15, "output": 35}

    monkeypatch.setattr(studio_planner, "structured", model)
    brief = sequence(b, mid)
    scope = brief["scope"]
    extra: Json
    for extra in ({"image_id": key()}, {"video_id": key()}, {"arc": {**scope["arc"], "samples": [b.hidden]}}, {"fields": []}, {"arc": {**scope["arc"], "samples": [b.clip, b.clip]}}):
        b.send("/quote", {**brief, "scope": {**scope, **extra}}, 422)
    assert b.send("/quote", {**brief, "scope": {**scope, "targets": [b.clip, b.third, b.fourth]}}, 409)["detail"] == "continuity_stale"
    quote = b.send("/quote", brief)
    payload = quote["context"]
    assert len(quote["stills"]) == 2
    assert [g["slots"] for g in payload["sequence"]["groups"]] == [[1], [2], [3]]
    assert [s.get("image") for s in payload["slots"]] == [1, None, 2]
    assert payload["slots"][2]["continuity"][0]["previous_slot"] == 1
    assert all(v not in str(payload) for v in ("private note", "unpublished stage note", b.old, b.new, b.role, b.hidden, b.fourth, b.third, "private goal"))
    submit = {"brief": brief, "expires": quote["expires"], "consent": consent(quote)}
    altered = {**brief, "scope": {**scope, "arc": {**scope["arc"], "auto_trial": False}}}
    assert b.send("", {**submit, "brief": altered}, 409)["detail"] == "plan_changed"
    stamp = key()
    ready = b.done(b.send("", submit, 202, stamp)["id"])
    assert ready["state"] == "ready" and len(ready["proposal"]["links"]) == 3 and ready["trial_id"], ready
    assert b.done(ready["trial_id"])["state"] == "complete"
    assert b.calls == [{**payload, "goal": brief["goal"]}]
    assert b.send("", submit, 202, stamp)["id"] == ready["id"]
    assert b.send("", submit, 409)["detail"] == "plan_changed"
    assert len(b.calls) == 1
    with Session(b.env["engine"]) as db:
        plan = db.get(StudioMission, ready["id"])
        assert plan and all(v not in str([plan.scope, plan.receipt]) for v in ("private goal", "data:image", "/9j/"))
    b.flags.sequence = frozenset()
    assert b.send("/quote", brief, 403)["detail"] == "sequence_disabled"
