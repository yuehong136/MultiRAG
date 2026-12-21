"""Generated evidence, exact frame disclosure, paid read boundaries and scoped repair."""

import base64
import hashlib
import json
from typing import Any

import pytest
from sqlalchemy.orm import Session

from api.db.db_models import StudioMission, StudioShoot
from api.db.services import studio_planner
from tests.integration.test_studio_arc import sequence
from tests.integration.test_studio_continuity import Reel
from tests.integration.test_studio_missions import consent
from tests.support.creative_studio import key
from tests.support.document_image_http import bootstrapped_engine as bootstrapped_engine
from tests.support.document_image_http import image_http_api as image_http_api
from tests.support.document_image_http import image_http_database as image_http_database
from tests.support.document_image_read_service import image_resources as image_resources

pytestmark = pytest.mark.integration
Json = dict[str, Any]


def assessment(content: Json) -> str:
    findings: Json = {"title": "Compare takes", "overview": "Check the horizon"}
    for slot in content["slots"]:
        active = slot["slot"] == 2
        findings["shot_" + str(slot["slot"])] = {
            "subject": "unknown",
            "framing": {"concern": "watch", "reframe": {"option": 3, "strength": 78, "mirror": False, "reverse": False}} if active else "clear",
            "continuity": "clear",
            "primary": slot["evidence"][-1]["image"],
            "supporting": [slot["image"]],
            "observation": "A tight crop",
            "recommendation": "Allow more space",
        }
    return json.dumps(findings)


def test_grounded_review_checks_actual_candidate_and_repair_scope(image_http_api: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    b = Reel(image_http_api, monkeypatch)
    first = b.done(b.send("", b.prepare(sequence(b)), 202)["id"])
    batch = b.done(first["trial_id"])
    assert batch["state"] == "complete"
    mid = b.chat()

    async def review(_cfg: Json, content: Json, _rules: str, _schema: type[Any], name: str, _limit: int, *, stills: tuple[bytes, ...]) -> tuple[str, Json]:
        assert name == "studio_critique"
        schema = _schema.model_json_schema()
        assert schema["$defs"]["Shot2"]["properties"]["primary"]["enum"] == [6, 7, 8]
        assert set(schema["required"]) == {"title", "overview", "shot_1", "shot_2"}
        assert _schema.model_validate_json(assessment(content)).shot_2.primary == 8
        b.calls.append({"content": content, "images": stills})
        return assessment(content), {"tokens": 33, "input": 13, "output": 20}

    monkeypatch.setattr(studio_planner, "structured", review)
    b.flags.trial_models[mid] = frozenset(["ideas", "director_vision"])
    brief = b.brief(mid, inspect_id=batch["id"], fields=["frames", "looks"])
    scope = brief["scope"]
    assert b.send("/quote", brief, 403)["detail"] == "mission_vision"
    b.flags.trial_models[mid] = frozenset(["ideas", "director_vision", "director_review"])
    extra: Json
    for extra in ({"fields": []}, {"previous_id": first["id"]}, {"references": [b.hidden]}, {"image_id": key()}, {"fields": ["frames", "notes"]}):
        b.send("/quote", {**brief, "scope": {**scope, **extra}}, 422)
    for extra in ({"inspect_id": first["id"]}, {"targets": [b.third]}):
        b.send("/quote", {**brief, "scope": {**scope, **extra}}, 409)
    b.send("/quote", {**brief, "scope": {**scope, "inspect_id": key()}}, 404)
    b.request("POST", b.base + "/quote", 404, actor="other", headers=b.match, json=brief)
    q = b.send("/quote", brief)
    assert not b.calls and q["budget"]["calls"] == 1 and len(q["stills"]) == 8
    assert [s["image"] for s in q["context"]["slots"]] == [1, 5]
    assert [s["image"] for s in q["context"]["slots"][1]["evidence"]] == [6, 7, 8]
    assert all(v not in str(q["context"]) for v in ("private note", b.old, b.third, b.fourth, b.clip, b.role, b.image, batch["id"], mid))
    body = {"brief": brief, "expires": q["expires"], "consent": consent(q)}
    b.flags.trial_models[mid] = frozenset(["ideas", "director_vision"])
    b.send("", body, 403)
    b.flags.trial_models[mid] = frozenset(["ideas", "director_vision", "director_review"])
    assert not b.calls
    request = key()
    report = b.done(b.send("", body, 202, request)["id"])
    assert report["state"] == "ready" and report["parent_id"] == batch["id"], report
    assert len(b.calls) == 1 and b.calls[0]["content"] == {**q["context"], "goal": brief["goal"]}
    assert list(b.calls[0]["images"]) == [base64.b64decode(s) for s in q["stills"]]
    findings = report["proposal"]["findings"]
    assert [f["verdict"] for f in findings] == ["unknown", "watch"]
    assert [f["target_id"] for f in findings] == [b.clip, b.second]
    for f in findings:
        assert f["variant"] == 0
        for sample in f["samples"]:
            digest = hashlib.sha256(b.calls[0]["images"][sample["image"] - 1]).hexdigest()
            assert digest == sample["sha256"]
            citation = b.base + "/" + report["id"] + "/samples/" + str(sample["image"])
            assert b.request("GET", citation, params={"proof": digest}).content == b.calls[0]["images"][sample["image"] - 1]
        frame = f["samples"][-1]
        url = b.path + "/shoots/" + f["shoot_id"] + "/variants/0/frame"
        resp = b.request("GET", url, params={"at": frame["frame"], "proof": f["proxy_digest"]})
        assert hashlib.sha256(resp.content).hexdigest() == frame["sha256"]
    assert b.send("", body, 202, request)["id"] == report["id"]
    b.send("", body, 409)
    sid = report["id"]
    citation = b.base + "/" + sid + "/samples/1"
    proof = findings[0]["samples"][0]["sha256"]
    b.request("GET", citation, 404, actor="other", params={"proof": proof})
    b.request("GET", citation, 409, params={"proof": "0" * 64})
    b.request("GET", b.base + "/" + batch["id"] + "/samples/1", 409, params={"proof": proof})
    b.request("GET", b.base + "/" + sid + "/samples/9", 409, params={"proof": proof})
    b.send("/" + sid + "/preflight", {"steps": [{"target_id": b.clip, "source": "push"}]}, 409)
    path, repair, offer = b.schedule(report)
    assert [e["direction"]["target_id"] for e in offer["entries"]] == [b.second] and offer["budget"]["calls"] == 0
    with Session(b.env["engine"]) as db:
        job = db.get(StudioMission, sid)
        assert job and "private goal" not in str(job.scope) and "/9j/" not in str(job.receipt)
        shot = db.get(StudioShoot, findings[1]["shoot_id"])
        assert shot
        original = shot.receipt
        item = original["items"][0]
        shot.receipt = {**original, "items": [{**item, "inspection": {**item["inspection"], "proxy_digest": "0" * 64}}]}
        db.commit()
    assert b.send(path, repair, 409)["detail"] == "evidence_changed"
    b.request("GET", citation, 409, params={"proof": proof})
    with Session(b.env["engine"]) as db:
        shot = db.get(StudioShoot, findings[1]["shoot_id"])
        assert shot
        shot.receipt = original
        db.commit()
    fixed = b.done(b.send(path, repair, 202)["id"])
    assert fixed["state"] == "complete" and len(fixed["steps"]) == 1 and len(b.calls) == 1
    assert b.data("GET", b.path)["revision"]["id"] == b.rev["id"]
