"""Private test identities, actual PostgreSQL, local rendering and registration checks."""

import json
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from api.db.db_models import StudioShoot, StudioSkill, TenantModel, TenantModelInstance, UserTenant
from api.db.model_contract import MODEL_TYPE_BITS
from api.db.services import studio_adapters, studio_planner
from api.media.studio_recipe import BUILTINS
from common.app_config import get_app_config
from tests.integration.test_studio_shoots import Bench
from tests.support.creative_studio import key
from tests.support.document_image_http import bootstrapped_engine as bootstrapped_engine
from tests.support.document_image_http import image_http_api as image_http_api
from tests.support.document_image_http import image_http_database as image_http_database
from tests.support.document_image_read_service import image_resources as image_resources

pytestmark = pytest.mark.integration
Json = dict[str, Any]
LIB = "/creative/skills"


class Lab(Bench):
    def __init__(self, env: Json, patch: pytest.MonkeyPatch) -> None:
        super().__init__(env, patch)
        flags = get_app_config().creative_studio
        flags.enabled = frozenset([*flags.enabled, env["ids"]["normal"], env["ids"]["admin"], env["ids"]["invite"], env["ids"]["inactive"]])
        flags.skills = flags.enabled
        flags.production = flags.enabled
        flags.collaboration = frozenset([env["ids"]["owner"]])
        self.body: Json = {"package": {"schema_version": "cairvo-skill/1", "title": "小幅推进", "recipe": BUILTINS["push"].model_dump()}, "visibility": "private"}

    def put(self, body: Json, prior: Json | None = None, *, request: str | None = None, actor: str = "owner", expected: int = 201) -> Json:
        headers = {"Idempotency-Key": request or key()}
        url = LIB
        if prior:
            url += f"/{prior['series_id']}/editions"
            headers["If-Match"] = f'"{prior["id"]}"'
        result = self.request("POST", url, expected, actor=actor, headers=headers, json=body).json()
        return result.get("data", result)

    def trial(self, source: str, expected: int = 201, value: str = "", **change: Any) -> Json:
        body = {"revision_id": self.rev["id"], "target_id": self.clip, "start": 5, "end": 21, "frame": 8, "language": "zh", "skill": {"source": source, "value": value}, **change}
        return self.request("POST", self.path + "/skill-quotes", expected, json=body, headers={**self.match, "Idempotency-Key": key()}).json().get("data", {})

    def retire(self, edition: Json) -> Json:
        return self.data("POST", LIB + "/" + edition["series_id"] + "/retire", 201, headers={"If-Match": f'"{edition["id"]}"', "Idempotency-Key": key()})

    def chat(self) -> str:
        mid = self.model()
        with Session(self.env["engine"]) as db:
            model = db.get(TenantModel, mid)
            assert model
            model.model_name = "gpt-5.4-mini"
            model.model_type = MODEL_TYPE_BITS["chat"]
            db.commit()
        get_app_config().creative_studio.trial_models[mid] = frozenset(["ideas"])
        return mid


def test_skill_library_and_disclosure(image_http_api: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    b = Lab(image_http_api, monkeypatch)
    assert b.data("GET", "/creative/capabilities")["skills"]
    assert "push" in b.data("GET", LIB)["builtins"]
    offline = b.request("GET", LIB + "/cli")
    assert offline.headers["content-type"] == "application/octet-stream"
    assert "cairvo_skill.py" in offline.headers["content-disposition"] and b"def project" in offline.content
    once = key()
    mine = b.put(b.body, request=once)
    assert b.put(b.body, request=once) == mine and mine["number"] == 1
    assert b.put({**b.body, "visibility": "team"}, request=once, expected=409)["detail"] == "request_conflict"
    series = LIB + "/" + mine["series_id"] + "/editions"
    assert not b.data("GET", LIB, actor="normal")["items"]
    b.request("POST", series, 428, json=b.body, headers={"Idempotency-Key": key()})
    team = b.put({**b.body, "visibility": "team"}, mine)
    assert team["number"] == 2
    for who in ("other", "invite", "inactive"):
        assert b.data("GET", LIB, actor=who)["items"] == []
    assert b.data("GET", LIB, actor="normal")["items"] == [{**team, "mine": False}]
    b.request("GET", series, 404, actor="normal")
    b.put(b.body, team, actor="normal", expected=404)
    b.put(b.body, mine, expected=412)
    b.put({**b.body, "visibility": "team"}, team, expected=409)
    with Session(b.env["engine"]) as db:
        grant = db.scalar(select(UserTenant).where(UserTenant.user_id == b.env["ids"]["admin"]))
        assert grant
        grant.status = "0"
        db.commit()
    assert b.data("GET", LIB, actor="admin")["items"] == []
    private = b.put(b.body, team)
    assert not b.data("GET", LIB, actor="normal")["items"]
    assert b.data("GET", series)["items"] == [private, team, mine]
    assert b.data("GET", series + "?before=2")["items"] == [mine]
    for extra in ({"prompt": "do not store"}, {"script": "example"}, {"source_id": b.clip}):
        b.put({**b.body, **extra}, expected=422)
    with Session(b.env["engine"]) as db:
        assert len(list(db.scalars(select(StudioSkill).where(StudioSkill.owner_id == b.env["ids"]["owner"])))) == 3
    get_app_config().creative_studio.skills = frozenset()
    b.request("GET", LIB, 403)
    b.request("GET", LIB + "/cli", 403)
    assert not b.data("GET", "/creative/capabilities")["skills"]


def test_camera_and_retirement(image_http_api: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    b = Lab(image_http_api, monkeypatch)
    camera = b.put(b.body)
    result = b.trial(camera["id"])
    shot, direction = result["offer"], result["direction"]
    assert shot["scope"]["cost"]["calls"] == 0
    assert shot["scope"]["skill"]["id"] == camera["id"]
    assert [x["at"] for x in direction["keys"]] == [5, 8, 17, 20]
    tampered = {**direction, "keys": [*direction["keys"][:-1], {**direction["keys"][-1], "zoom": 172}]}
    b.request("POST", b.runs, 409, headers={**b.match, "Idempotency-Key": key()}, json=tampered)
    assert b.approve(shot, direction, expected=409, max_calls=1)["detail"] == "budget_changed"
    completed = b.wait(b.approve(shot, direction))
    assert completed["state"] == "complete"
    evidence = b.data("GET", LIB)["evidence"][camera["id"]]
    assert evidence["completed"] == evidence["projects"] == 1
    assert not b.data("GET", LIB, actor="other")["evidence"]
    quoted = b.trial(camera["id"])
    retired = b.retire(camera)
    assert retired["visibility"] == "retired" and retired["number"] == 2
    b.approve(quoted["offer"], quoted["direction"], expected=404)
    b.trial(retired["id"], 409)
    b.trial(camera["id"], 404)
    assert b.recent()["items"] == [completed]
    assert b.data("GET", b.path)["revision"] == b.rev
    assert b.put(b.body, retired)["number"] == 3
    b.trial("drift", 422, end=7, frame=5)
    with Session(b.env["engine"]) as db:
        unapproved = db.get(StudioShoot, quoted["offer"]["id"])
        assert unapproved and not unapproved.approval_id


def test_assistant_scope_and_rebinding(image_http_api: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    b = Lab(image_http_api, monkeypatch)
    model = b.chat()
    calls = []

    async def simulate(_cfg: Json, content: Json, _rules: str, _schema: type[Any], name: str, _limit: int) -> tuple[str, Json]:
        calls.append((name, content))
        return json.dumps({"label": "Tilt", "points": BUILTINS["reveal"].model_dump()["points"]}), {"tokens": 10}

    monkeypatch.setattr(studio_planner, "structured", simulate)
    entry = {"visibility": "team", "model_id": model, "package": {**b.body["package"], "recipe": {"tool": "choreo/1", "guide": "Keep the horizon stable"}}}
    item = b.put(entry)
    visible = b.data("GET", LIB, actor="normal")
    assert visible["items"][0]["binding"] is None and visible["needs_binding"] == [item["id"]]
    assert model not in str(visible)
    assert not b.data("GET", LIB)["needs_binding"]
    b.trial(item["id"], 409, model_id=key(), value="private")
    offer = b.trial(item["id"], model_id=model, value="private")
    quote, command = offer["offer"], offer["direction"]
    assert not calls and "private" not in str(quote)
    assert quote["scope"]["skill"]["tool"] == "choreo/1"
    assert b.approve(quote, command, 409, accept_metered=False, accept_unknown=False)["detail"] == "approval_required"
    assert not calls
    approval = key()
    result = b.wait(b.approve(quote, command, request=approval))
    assert result["state"] == "complete" and "private" not in str(result)
    assert result["items"][0]["move"]["recipe"] == BUILTINS["reveal"].model_dump()
    b.approve(quote, command, request=approval)
    assert calls == [("studio_camera", {"brief": "Keep the horizon stable\n\nprivate", "language": "zh", "seconds": 16 / 24})]
    with Session(b.env["engine"]) as db:
        stored = db.get(StudioShoot, quote["id"])
        assert stored and "private" not in str((stored.scope, stored.receipt))
        instance = db.scalar(select(TenantModelInstance).join(TenantModel, TenantModelInstance.id == TenantModel.instance_id).where(TenantModel.id == model))
        assert instance
        instance.base_url = "https://example.invalid/v1"
        db.commit()
    shelf = b.data("GET", LIB)
    assert shelf["needs_binding"] == [item["id"]] and "example.invalid" not in str(shelf)
    b.trial(item["id"], 409, model_id=model, value="again")
    rebound = b.put(entry, item)
    assert rebound["number"] == 2 and b.data("GET", LIB)["needs_binding"] == []
    second = b.trial(rebound["id"], model_id=model, value="again")
    get_app_config().creative_studio.trial_models.clear()
    b.approve(second["offer"], second["direction"], expected=409)
    assert b.recent()["items"] == [result] and len(calls) == 1


def test_previous_receipts_and_feature_pause(image_http_api: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    b = Lab(image_http_api, monkeypatch)
    req = b.trial("drift")
    legacy = b.quote(b.initial)
    assert "skill" not in legacy["scope"] and "skill" not in legacy["scope"]["direction"]
    get_app_config().creative_studio.skills = frozenset()
    b.approve(req["offer"], req["direction"], expected=403)
    assert b.wait(b.approve(legacy, b.initial))["state"] == "complete"
    assert len(b.recent()["items"]) == 1


def test_compare_models_without_billing_or_reading_media(image_http_api: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    b = Lab(image_http_api, monkeypatch)
    model = b.chat()
    route = b.path + "/skill-check"
    info = {"revision_id": b.rev["id"], "target_id": b.clip, "model_id": model, "tool": "choreo/1", "start": 8, "end": 36}

    def unexpected(*args: Any) -> None:
        raise AssertionError("A metadata check cannot invoke a provider or read media")

    monkeypatch.setattr(studio_planner, "structured", unexpected)
    monkeypatch.setattr("api.media.studio_storage.restore", unexpected)
    counts = [select(func.count()).select_from(model) for model in (StudioShoot, StudioSkill)]
    with Session(b.env["engine"]) as db:
        before = [db.scalar(q) for q in counts]
    inspected = b.data("POST", route, json=info, headers=b.match)
    assert inspected["model"] == "gpt-5.4-mini" and inspected["cost"]["calls"] == 1 and inspected["route"] == "ideas"
    assert not {"proof", "registration", "asset_id", "source_id", "prompt", "api_base", "receipt"}.intersection(inspected)
    b.request("POST", route, 412, json=info, headers={"If-Match": f'"{key()}"'})
    b.request("POST", route, 404, json=info, actor="other", headers=b.match)
    b.request("POST", route, 422, json={**info, "end": 9}, headers=b.match)
    b.request("POST", route, 422, json={**info, "value": "should never be sent"}, headers=b.match)
    b.request("POST", route, 404, json={**info, "tool": "look/1"}, headers=b.match)
    with Session(b.env["engine"]) as db:
        assert [db.scalar(q) for q in counts] == before
        assert db.scalar(select(func.count()).select_from(StudioShoot).where(StudioShoot.project_id == b.path.rsplit("/", 1)[-1])) == 0


def test_uncertain_repeat_across_forks_and_manual_retries(image_http_api: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    b = Lab(image_http_api, monkeypatch)
    mid = b.model()
    calls = []

    async def interrupted(*args: Any) -> None:
        calls.append(True)
        raise TimeoutError

    monkeypatch.setattr(studio_adapters, "edit", interrupted)
    entry = {"visibility": "private", "model_id": mid, "package": {**b.body["package"], "recipe": {"tool": "look/1", "guide": ""}}}
    stored = b.put(entry)
    original = b.trial("relight", value="original", model_id=mid)
    manual = {k: v for k, v in original["direction"].items() if k != "skill"}
    early = b.quote(manual)
    assert "repeat_key" not in original["offer"]["scope"]
    assert b.wait(b.approve(original["offer"], original["direction"]))["state"] == "uncertain"
    assert b.approve(early, manual, 409)["detail"] == "check_previous"
    repeat = b.trial(stored["id"], value="original", model_id=mid)
    assert repeat["offer"]["scope"]["previous_unknown"]
    assert b.approve(repeat["offer"], repeat["direction"], 409)["detail"] == "check_previous"
    another = b.trial(stored["id"], value="brand new", model_id=mid)
    assert not another["offer"]["scope"]["previous_unknown"]
    changed = {**manual, "variants": [{"prompt": "from manual"}]}
    assert b.wait(b.approve(b.quote(changed), changed))["state"] == "uncertain"
    assert b.trial("relight", value="from manual", model_id=mid)["offer"]["scope"]["previous_unknown"]
    assert len(calls) == 2


def test_title_skill_renders_editable_variants_without_mutating_the_source(image_http_api: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    b = Lab(image_http_api, monkeypatch)
    fonts = b.data("GET", "/creative/capabilities")["fonts"]
    layer = key()
    b.rev["document"]["board"]["layers"].append({"id": layer, "kind": "text", "text": "迎风", "font": fonts[0]["key"], "size": 64, "width": 840, "height": 280, "x": 48, "y": 48})
    b.rev = b.save(b.path, b.rev, "Title")
    b.match = {"If-Match": '"' + b.rev["id"] + '"'}
    recipe = {"tool": "title/1", "patterns": ["{text} · I", "「{text}」", "— {text} —"]}
    title = b.put({"package": {**b.body["package"], "title": "主标题", "recipe": recipe}, "visibility": "team"})
    target: Json = {"target_id": layer, "start": 0, "end": 1, "frame": 0}
    trial = b.trial(title["id"], value="乘风入港", **target)
    shot, direction = trial["offer"], trial["direction"]
    assert shot["scope"]["track"] == "board" and shot["scope"]["cost"]["calls"] == 0
    assert direction["text_id"] == layer and direction["target_id"] == layer
    assert [v["caption"] for v in direction["variants"]] == ["乘风入港 · I", "「乘风入港」", "— 乘风入港 —"]
    assert "value" not in shot["scope"]["direction"]["skill"]
    completed = b.wait(b.approve(shot, direction))
    assert completed["state"] == "complete"
    assert len({item["asset_id"] for item in completed["items"]}) == 3
    assert b.data("GET", b.path)["revision"] == b.rev
    owner_view = b.data("GET", LIB)
    assert owner_view["evidence"][title["id"]]["completed"] == 1
    shared_view = b.data("GET", LIB, actor="normal")
    assert "乘风入港" not in str(shared_view) and not shared_view["evidence"]
    b.trial(title["id"], 422, value="X" * 280, **target)
    b.trial(title["id"], 422, value="Wrong target")
    assert [row["id"] for row in b.recent()["items"]] == [shot["id"]]


def test_source_link_resolves_exact_editions_without_granting_access_to_history(image_http_api: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    b = Lab(image_http_api, monkeypatch)
    model = b.chat()
    private = b.put(b.body)
    shared = {"model_id": model, "visibility": "team", "package": {**b.body["package"], "recipe": {"tool": "choreo/1", "guide": "Keep moving"}}}
    team = b.put(shared, private)
    url = LIB + "/" + private["id"] + "/editions/"
    first = b.data("GET", url + private["id"])
    assert first == {"latest": team, "selected": private, "evidence": {}}
    visible = b.data("GET", url + team["id"], actor="normal")
    assert visible["selected"] == visible["latest"] == {**team, "mine": False, "binding": None}
    assert model not in str(visible)
    b.request("GET", url + private["id"], 404, actor="normal")
    b.request("GET", url + team["id"], 404, actor="other")
    another = b.put(b.body)
    b.request("GET", url + another["id"], 404)
    newer = b.put({**b.body, "visibility": "team"}, team)
    b.request("GET", url + team["id"], 404, actor="normal")
    current = b.data("GET", url + team["id"])
    assert current["selected"] == team and current["latest"] == newer
    retired = b.retire(newer)
    assert b.data("GET", url + private["id"])["latest"] == retired
    b.request("GET", url + newer["id"], 404, actor="normal")
    get_app_config().creative_studio.skills = frozenset()
    b.request("GET", url + team["id"], 403)


def test_protected_hold_is_checked_at_save_quote_and_execution(image_http_api: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    b = Lab(image_http_api, monkeypatch)
    recipe = b.body["package"]["recipe"]
    recipe["hold"] = {"edge": "end", "frames": 12}
    b.put(b.body, expected=422)
    keys = recipe["points"]
    recipe["points"] = [keys[0], {**keys[-1], "at": 8842}, keys[-1]]
    camera = b.put(b.body)
    assert b.data("GET", LIB)["items"][0]["package"] == b.body["package"]
    b.trial(camera["id"], 422, end=17)
    quoted = b.trial(camera["id"])
    shot, direction = quoted["offer"], quoted["direction"]
    assert shot["scope"]["cost"]["calls"] == 0
    assert [k["at"] for k in direction["keys"]] == [5, 9, 20]
    modified = {**direction, "keys": [direction["keys"][0], {**direction["keys"][1], "at": 10}, direction["keys"][2]]}
    b.request("POST", b.runs, 409, headers={**b.match, "Idempotency-Key": key()}, json=modified)
    assert b.wait(b.approve(shot, direction))["state"] == "complete"
    reverse = b.trial(camera["id"], skill={"source": camera["id"], "controls": {"reverse": True}})
    assert [k["at"] for k in reverse["direction"]["keys"]] == [5, 16, 20]
