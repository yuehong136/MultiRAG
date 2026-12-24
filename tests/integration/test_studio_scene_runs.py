"""HTTP reservations, isolated storage, leases and static context. Only the providers are stand-ins."""

import asyncio
import json
import threading
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy.orm import Session

from api.db.db_models import StudioSceneRun, TenantModel, TenantModelInstance
from api.db.model_contract import MODEL_TYPE_BITS
from api.db.provider_catalog import public_factories
from api.db.services import studio_planner, studio_scene_worker
from common.app_config import get_app_config
from tests.support.creative_studio import Workbench, key, registered
from tests.support.document_image_http import bootstrapped_engine as bootstrapped_engine
from tests.support.document_image_http import image_http_api as image_http_api
from tests.support.document_image_http import image_http_database as image_http_database
from tests.support.document_image_read_service import image_resources as image_resources
from tests.support.live_transcription import listening_in_a_thread
from tests.support.spoken import SECONDS_PER_CHARACTER, SpeechService
from tests.support.studio_bench import picture

pytestmark = pytest.mark.integration
Json = dict[str, Any]


class Scenes:
    def __init__(self, env: Json, patch: pytest.MonkeyPatch, speech: str = "https://example.invalid/v1") -> None:
        self.s = s = Workbench(env, patch)
        self.pid = path = s.start()
        self.path = path + "/scene-runs"
        self.a, self.b, self.cue = key(), key(), key()
        self.model = registered(s, patch)
        # A connection made from the catalogue today, and a model that was registered before its service gave it up.
        (preset,) = [factory for factory in public_factories() if factory["name"] == "OpenAI"]
        listed = [model["llm_name"] for model in preset["llm"] if model["mdl_type"] == "tts"]
        voices, instance, retired = {key(): name for name in listed}, key(), key()
        self.tts = next(iter(voices))
        with Session(env["engine"]) as db:
            first = db.get(TenantModel, self.model)
            assert first
            db.add(TenantModelInstance(id=instance, provider_id=first.provider_id, instance_name="voices", api_key="upstream-key", base_url=speech))
            db.flush()
            for mid, name in {**voices, retired: "tts-1"}.items():
                db.add(TenantModel(id=mid, provider_id=first.provider_id, instance_id=instance, model_name=name, model_type=MODEL_TYPE_BITS["tts"]))
            db.commit()
        config = get_app_config().creative_studio
        s.request("GET", "/creative/scene-models", 403)
        patch.setattr(
            get_app_config(),
            "creative_studio",
            config.model_copy(update={"production": config.enabled, "trial_models": {self.model: frozenset(["ideas"]), **dict.fromkeys([*voices, retired], frozenset(["voice"]))}}),
        )
        offered = s.data("GET", "/creative/scene-models")["items"]
        assert [m["name"] for m in offered if m["modes"] == ["voice"]] == listed == ["gpt-realtime-2.1-mini", "gpt-realtime-2.1"]
        assert {m["id"] for m in offered} == {self.model, *voices}
        self.retired = retired
        rev = s.data("GET", path)["revision"]
        doc = rev["document"]
        asset = s.data("POST", path + "/uploads", 201, files={"file": ("plane.png", picture("navy"))}, headers={"Idempotency-Key": key()})
        shot, take = key(), key()
        doc["book"] = {
            "episodes": [
                {"id": key(), "title": "Dawn", "scenes": [{"id": self.a, "title": "First", "note": "private first"}]},
                {"id": key(), "title": "Night", "scenes": [{"id": self.b, "title": "Second", "note": "private second"}]},
            ]
        }
        doc["shots"] = [{"id": shot, "title": "Pier", "note": "secret note", "takes": [{"id": take, "asset_id": asset["id"]}]}]
        doc["clips"] = [
            {
                "id": key(),
                "shot_id": shot,
                "take_id": take,
                "frames": 24,
                "script": {"scene_id": sid, "lines": [{"id": self.cue if sid == self.a else key(), "text": "Hello" if sid == self.a else "Goodbye", "start": 0, "end": 48000}]},
            }
            for sid in [self.a, self.b]
        ]
        self.rev = s.save(path, rev)
        self.url = self.path + "?branch_id=" + rev["branch_id"]
        self.headers = {"If-Match": '"' + self.rev["id"] + '"', "Idempotency-Key": key()}

    def plan(self, mode: str = "script", count: int = 1) -> Json:
        spec: Json = {"revision_id": self.rev["id"], "mode": mode, "targets": [self.b, self.a]}
        if mode == "script":
            spec.update(model_id=self.model, fields=["dialogue"])
        if mode == "voice":
            spec.update(model_id=self.tts, targets=[self.cue], voice="marin")
        self.headers["Idempotency-Key"] = key()
        quote = self.s.data("POST", self.path + "/quote", headers=self.headers, json=spec)
        assert quote["dispatches"] == 0 and "media_key" not in quote["steps"][0]
        assert quote["steps"][0]["scene_id"] == self.a
        if mode == "voice":
            # 205 tokens of text in, 5 of text and 20 of sound out, at the prices listed for the model.
            assert quote["steps"][0]["estimate_micros"] == 535
        return {"selection": spec, "count": count, "calls": 0 if mode == "preview" else count, "proof": quote["proof"]}

    def start(self, body: Json) -> Json:
        return self.s.data("POST", self.path, 202, headers=self.headers, json=body)

    def wait(self, rid: str, state: str) -> Json:
        for _ in range(120):
            row = next(i for i in self.s.data("GET", self.url)["items"] if i["id"] == rid)
            if row["state"] not in ["queued", "running", "pausing", "stopping"] or row["state"] == state:
                assert row["state"] == state, (row["state"], row["error"])
                return row
            time.sleep(0.075)
        pytest.fail("no scene checkpoint")

    def command(self, item: Json, action: str = "resume", status: int = 200) -> None:
        auth = {"proof": item["proof"], "count": 1, "calls": int(bool(item["model"]))} if action == "resume" else None
        body = {"epoch": item["epoch"], "action": action, "approval": auth}
        self.s.request("POST", self.path + "/" + item["id"] + "/control", status, headers={**self.headers, "Idempotency-Key": key()}, json=body)


def test_approval_isolation_and_resume(image_http_api: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    t = Scenes(image_http_api, monkeypatch)
    calls: list[Json] = []

    async def model(config: Json, content: Json, *args: Any) -> tuple[str, Json]:
        calls.append(content)
        return json.dumps({"summary": "Ready", "attention": [], "suggestions": [{"shot": 1, "line": 1, "text": "Welcome!"}]}), {"tokens": 80, "input": 50, "output": 30}

    monkeypatch.setattr(studio_planner, "structured", model)
    body = t.plan()
    t.s.request("POST", t.path, 409, json={**body, "calls": 2}, headers=t.headers)
    t.s.request("POST", t.path, 409, json={**body, "selection": {**body["selection"], "fields": ["notes"]}}, headers=t.headers)
    t.s.request("POST", t.path, 428, json=body, headers={"Idempotency-Key": key()})
    t.s.request("GET", t.url, 404, actor="other")
    assert not calls
    item = t.start(body)
    rid = item["id"]
    paused = t.wait(rid, "paused")
    assert len(calls) == 1 and calls[0]["scene"] == "First" and "Hello" in str(calls) and "Goodbye" not in str(calls) and "note" not in str(calls)
    assert paused["steps"][0]["notes"]["suggestions"][0]["cue_id"] == t.cue
    assert paused["steps"][0]["tokens"] == 80
    assert t.start(body)["id"] == rid
    t.command(paused)
    t.command(paused, status=409)
    final = t.wait(rid, "complete")
    assert len(calls) == 2 and calls[-1]["scene"] == "Second"
    assert "secret" not in str(final) and t.s.data("GET", t.pid)["revision"] == t.rev
    with Session(t.s.env["engine"]) as db:
        run = db.get(StudioSceneRun, rid)
        assert run and "Hello" not in str(run.receipt) + str(run.scope) and "private" not in str(run.receipt) + str(run.scope)


def test_local_range_and_reuse(image_http_api: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    t = Scenes(image_http_api, monkeypatch)
    item = t.start(t.plan("preview", 2))
    result = t.wait(item["id"], "complete")
    assert all(u["state"] == "ready" and u["bytes"] > 0 and not u["cached"] and "file" not in u for u in result["steps"])
    url = t.path + "/" + item["id"] + "/content/" + t.a
    assert b"ftyp" in t.s.request("GET", url, 206, headers={"Range": "bytes=0-51"}).content
    t.s.request("GET", url, 404, actor="other")
    t.rev["document"]["clips"][1]["script"]["lines"][0]["text"] = "Change"
    t.rev = t.s.save(t.pid, t.rev)
    t.headers["If-Match"] = '"' + t.rev["id"] + '"'
    second = t.start(t.plan("preview", 2))
    assert [u["cached"] for u in t.wait(second["id"], "complete")["steps"]] == [True, False]


@pytest.fixture
def speech() -> Iterator[tuple[SpeechService, str]]:
    service = SpeechService()
    with listening_in_a_thread(service) as root:
        yield service, root


def test_one_line_audio_and_no_auto_adoption(image_http_api: Json, monkeypatch: pytest.MonkeyPatch, speech: tuple[SpeechService, str]) -> None:
    service, root = speech
    t = Scenes(image_http_api, monkeypatch, root)
    body = t.plan("voice")
    assert service.handshakes == []
    item = t.start(body)
    row = t.wait(item["id"], "complete")["steps"][0]
    assert row["characters"] == 5 and service.texts == ["Hello"]
    assert service.handshakes[0].path == "/v1/realtime?model=gpt-realtime-2.1-mini" and service.session["audio"]["output"]["voice"] == "marin"
    # What the service counted, in place of the estimate: 100 tokens of text in, 10 of text and 10 of sound out.
    assert (row["tokens"], row["cost_usd"], row["price_source"]) == (120, 0.000284, "litellm")
    snapshot = t.s.data("GET", t.pid)
    assert snapshot["revision"] == t.rev
    audio = next(a for a in snapshot["assets"] if a["id"] == row["asset_id"])
    assert audio["kind"] == "audio" and audio["origin"]["source_id"] == t.cue
    assert audio["properties"]["waveform"] and "files" not in row and "audio" not in row
    assert audio["properties"]["audio_samples"] == pytest.approx(5 * SECONDS_PER_CHARACTER * 48000, abs=0.1 * 48000)
    assert t.start(body)["state"] == "complete" and len(service.texts) == 1

    def quote(voice: str = "marin", status: int = 200, model: str = t.tts) -> Json:
        spec = {**body["selection"], "revision_id": t.rev["id"], "voice": voice, "model_id": model}
        answer = t.s.request("POST", t.path + "/quote", status, headers={"Idempotency-Key": key(), "If-Match": '"' + t.rev["id"] + '"'}, json=spec)
        if status != 200:
            return {}
        result = answer.json()["data"]
        assert result["dispatches"] == 0
        return dict(result["steps"][0])

    expected = {"asset_id": audio["id"], "version": t.rev["number"]}
    assert quote()["alternative"] == expected
    assert "alternative" not in quote("alloy")
    # Neither a voice no session has nor a model without sessions can be asked for.
    quote("nova", 422)
    quote("alloy", 404, t.retired)
    t.rev["document"]["clips"][0]["script"]["lines"][0]["start"] = 1000
    t.rev = t.s.save(t.pid, t.rev)
    assert quote()["alternative"] == expected
    t.rev["document"]["clips"][0]["script"]["lines"][0]["speaker"] = "Bob"
    t.rev = t.s.save(t.pid, t.rev)
    assert "alternative" not in quote()
    t.rev["document"]["clips"][0]["script"]["lines"][0].update(speaker="", text="Changed")
    t.rev = t.s.save(t.pid, t.rev)
    assert "alternative" not in quote()
    t.rev["document"]["clips"][0]["script"]["lines"][0]["text"] = "……"
    t.rev = t.s.save(t.pid, t.rev)
    quote(status=422)
    assert len(service.texts) == 1


def test_a_take_in_a_voice_that_is_gone_is_shown_and_adopted_but_not_continued(image_http_api: Json, monkeypatch: pytest.MonkeyPatch, speech: tuple[SpeechService, str]) -> None:
    service, root = speech
    t = Scenes(image_http_api, monkeypatch, root)
    row = t.wait(t.start(t.plan("voice"))["id"], "complete")
    take = row["steps"][0]["asset_id"]

    def saved_before(state: str, step: str) -> None:
        """The run as an earlier release left it."""
        with Session(t.s.env["engine"]) as db:
            run = db.get(StudioSceneRun, row["id"])
            assert run
            run.model_id, run.state = t.retired, state
            run.scope = {**run.scope, "model": "tts-1", "selection": {**run.scope["selection"], "voice": "nova", "model_id": t.retired}}
            run.receipt = {**run.receipt, "steps": [{**run.receipt["steps"][0], "state": step}]}
            db.commit()

    saved_before("complete", "ready")
    shown = t.s.data("GET", t.url)
    assert [(r["model"], r["selection"]["voice"], r["steps"][0]["asset_id"]) for r in shown["items"]] == [("tts-1", "nova", take)]
    assert [a["id"] for a in shown["assets"]] == [take]
    past = t.s.data("GET", t.path + "/history?mode=voice&branch_id=" + t.rev["branch_id"])["items"]
    assert [(r["model"], r["voice"], r["ready"]) for r in past] == [("tts-1", "nova", 1)]

    saved_before("paused", "pending")
    paused = t.s.data("GET", t.url)["items"][0]
    t.command(paused, status=409)
    t.command(paused, "stop")
    assert t.wait(row["id"], "stopped")

    t.rev["document"]["clips"][0]["script"]["lines"][0]["voice"] = {"asset_id": take, "samples": 24000}
    t.rev = t.s.save(t.pid, t.rev)
    assert t.s.data("GET", t.pid)["revision"]["document"]["clips"][0]["script"]["lines"][0]["voice"]["asset_id"] == take
    assert service.texts == ["Hello"]


def test_a_reading_that_broke_off_keeps_its_cost_and_is_not_repeated(image_http_api: Json, monkeypatch: pytest.MonkeyPatch, speech: tuple[SpeechService, str]) -> None:
    service, root = speech
    service.on_ask = "fail"
    t = Scenes(image_http_api, monkeypatch, root)
    step = t.wait(t.start(t.plan("voice"))["id"], "partial")["steps"][0]
    assert (step["state"], step["error"], step["tokens"]) == ("uncertain", "dispatch_unknown", 118)
    assert step["cost_usd"] > 0 and "asset_id" not in step and len(service.texts) == 1


def test_pause_during_provider_then_change_revision(image_http_api: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    t = Scenes(image_http_api, monkeypatch)
    entered, release = threading.Event(), threading.Event()
    calls = []

    async def blocked(_config: Json, content: Json, *args: Any) -> tuple[str, Json]:
        calls.append(content["scene"])
        entered.set()
        await asyncio.to_thread(release.wait, 12)
        return json.dumps({"summary": "First ready", "attention": [], "suggestions": []}), {}

    monkeypatch.setattr(studio_planner, "structured", blocked)
    row = t.start(t.plan(count=2))
    try:
        assert entered.wait(6)
        t.command(row, "pause")
        assert t.wait(row["id"], "pausing")["until"] == 2
        t.s.request("POST", t.path, 409, json=t.plan("preview"), headers=t.headers)
    finally:
        release.set()
    paused = t.wait(row["id"], "paused")
    assert [x["state"] for x in paused["steps"]] == ["ready", "pending"]
    t.s.save(t.pid, t.rev, "Restructured")
    t.command(paused, status=412)
    t.command(paused, "stop")
    assert t.wait(row["id"], "stopped") and calls == ["First"]


def test_lost_lease_cannot_reissue_paid_work(image_http_api: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    t = Scenes(image_http_api, monkeypatch)
    calls = []

    async def model(config: Json, content: Json, *args: Any) -> tuple[str, Json]:
        calls.append(content["scene"])
        return json.dumps({"summary": "Second ready", "attention": [], "suggestions": []}), {}

    async def crash(*args: Any) -> None:
        return

    monkeypatch.setattr(studio_planner, "structured", model)
    with monkeypatch.context() as patch:
        patch.setattr(studio_scene_worker, "run", crash)
        row = t.start(t.plan(count=2))
    with Session(t.s.env["engine"]) as db:
        run = db.get(StudioSceneRun, row["id"])
        assert run
        run.state = "running"
        run.due_at = datetime.now(UTC) - timedelta(minutes=1)
        first, second = run.receipt["steps"]
        run.receipt = {**run.receipt, "steps": [{**first, "state": "active"}, second]}
        db.commit()
    paused = t.wait(row["id"], "paused")
    assert paused["steps"][0]["state"] == "uncertain"
    t.command(paused)
    assert t.wait(row["id"], "partial")["steps"][1]["state"] == "ready"
    assert calls == ["Second"]
    # A fresh quote for the exact uncertain step cannot silently pay a second time.
    fresh = t.plan()
    preview = t.s.data("POST", t.path + "/quote", json=fresh["selection"], headers=t.headers)
    assert [step.get("previous_unknown", False) for step in preview["steps"]] == [True, False]
    t.s.request("POST", t.path, 409, headers=t.headers, json=fresh)
    assert calls == ["Second"]
    retry = t.start({**fresh, "acknowledge_previous": True})
    t.wait(retry["id"], "paused")
    assert calls == ["Second", "First"]
    committed = t.s.data("POST", t.path + "/quote", json=fresh["selection"], headers=t.headers)
    assert not any("previous_unknown" in unit for unit in committed["steps"])


def test_stable_history_and_archived_receipt_are_branch_scoped(image_http_api: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    t = Scenes(image_http_api, monkeypatch)
    url = t.path + "/history?branch_id=" + t.rev["branch_id"]
    s = t.s
    calls: list[int] = []

    async def model(*args: Any) -> tuple[str, Json]:
        calls.append(1)
        return json.dumps({"summary": "Private notes", "attention": [], "suggestions": []}), {}

    monkeypatch.setattr(studio_planner, "structured", model)
    row = t.wait(t.start(t.plan())["id"], "paused")
    with Session(s.env["engine"]) as db:
        item = db.get(StudioSceneRun, row["id"])
        assert item
        # Same creation timestamp tests the ID tie breaker. Updating a record
        # later must not invalidate the immutable chronological boundary.
        stamp = item.created_at + timedelta(seconds=5)
        ids = sorted([key() for _ in range(28)], reverse=True)
        for rid in ids:
            db.add(
                StudioSceneRun(
                    id=rid,
                    request_id=key(),
                    fingerprint=item.fingerprint,
                    tenant_id=item.tenant_id,
                    owner_id=item.owner_id,
                    project_id=item.project_id,
                    revision_id=item.revision_id,
                    model_id=item.model_id,
                    state="stopped",
                    epoch=1,
                    stored_bytes=0,
                    scope=item.scope,
                    receipt=item.receipt,
                    created_at=stamp,
                    updated_at=stamp,
                )
            )
        db.commit()
    first = s.data("GET", url)
    assert first["next"] == ids[15] and [x["id"] for x in first["items"]] == ids[:16]
    assert all(x["number"] == t.rev["number"] for x in first["items"])
    assert all(k not in str(first) for k in ("Private notes", "proof", "target_id", "steps", "media_key"))
    assert row["id"] not in [r["id"] for r in s.data("GET", t.url)["items"]]
    one = s.data("GET", t.url + "&run_id=" + row["id"])
    assert len(one["items"]) == 1 and one["items"][0]["steps"][0]["notes"]["summary"] == "Private notes"
    assert s.data("GET", url + "&mode=voice")["items"] == []
    assert s.data("GET", url + "&mode=script&attention=true")["items"][0]["id"] == row["id"]
    assert s.data("GET", url + "&revision_id=" + key())["items"] == []
    s.request("GET", url, 404, actor="other")
    s.request("GET", url + "&mode=unknown", 422)
    alt = s.data("POST", t.pid + "/branches", 201, json={"revision_id": t.rev["id"], "title": "Other"}, headers={"Idempotency-Key": key()})
    s.request("GET", t.path + "?branch_id=" + alt["id"] + "&run_id=" + row["id"], 404)
    s.request("GET", t.path + "/history?branch_id=" + alt["id"] + "&before=" + ids[15], 404)
    assert calls == [1]
    t.command(row, "stop")
    assert s.data("GET", url + "&attention=true")["items"] == []
    last = s.data("GET", url + "&before=" + first["next"])
    assert last["next"] is None and [x["id"] for x in last["items"]] == [*ids[16:], row["id"]]
    assert last["items"][-1]["state"] == "stopped" and calls == [1]
