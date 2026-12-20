"""HTTP reservations, isolated storage, leases and static context. Only provider transport is fake."""

import asyncio
import json
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.orm import Session

from api.db.db_models import StudioSceneRun, TenantModel
from api.db.services import studio_dailies, studio_planner, studio_scene_worker
from api.media.studio_codec import ffmpeg
from common.app_config import get_app_config
from tests.integration.test_creative_assets import picture
from tests.integration.test_creative_jobs import registered
from tests.support.creative_studio import Workbench, key
from tests.support.document_image_http import bootstrapped_engine as bootstrapped_engine
from tests.support.document_image_http import image_http_api as image_http_api
from tests.support.document_image_http import image_http_database as image_http_database
from tests.support.document_image_read_service import image_resources as image_resources

pytestmark = pytest.mark.integration
Json = dict[str, Any]


class Scenes:
    def __init__(self, env: Json, patch: pytest.MonkeyPatch) -> None:
        self.s = s = Workbench(env, patch)
        self.pid = path = s.start()
        self.path = path + "/scene-runs"
        self.a, self.b, self.cue = key(), key(), key()
        self.model = registered(s, patch)
        self.tts = key()
        with Session(env["engine"]) as db:
            first = db.get(TenantModel, self.model)
            assert first
            db.add(TenantModel(id=self.tts, provider_id=first.provider_id, instance_id=first.instance_id, model_name="tts-1", model_type=32))
            db.commit()
        config = get_app_config().creative_studio
        s.request("GET", "/creative/scene-models", 403)
        patch.setattr(get_app_config(), "creative_studio", config.model_copy(update={"production": config.enabled, "trial_models": {self.model: frozenset(["ideas"]), self.tts: frozenset(["voice"])}}))
        assert {m["id"] for m in s.data("GET", "/creative/scene-models")["items"]} == {self.tts, self.model}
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
            spec.update(model_id=self.tts, targets=[self.cue], voice="nova")
        self.headers["Idempotency-Key"] = key()
        quote = self.s.data("POST", self.path + "/quote", headers=self.headers, json=spec)
        assert quote["dispatches"] == 0 and "media_key" not in quote["steps"][0]
        assert quote["steps"][0]["scene_id"] == self.a
        if mode == "voice":
            assert quote["steps"][0]["estimate_micros"] == 75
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


def test_one_line_audio_and_no_auto_adoption(image_http_api: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    t = Scenes(image_http_api, monkeypatch)
    spoken = []

    async def voice(route: studio_dailies.Route, voice: str, text: str, path: Path) -> None:
        spoken.append((route.name, voice, text))
        await asyncio.to_thread(ffmpeg, ["-f", "lavfi", "-i", "sine=frequency=320:sample_rate=48000", "-t", "0.8", "-f", "mp3", str(path)])

    monkeypatch.setattr(studio_dailies, "speak", voice)
    body = t.plan("voice")
    item = t.start(body)
    row = t.wait(item["id"], "complete")["steps"][0]
    assert row["characters"] == 5 and spoken == [("tts-1", "nova", "Hello")]
    snapshot = t.s.data("GET", t.pid)
    assert snapshot["revision"] == t.rev
    audio = next(a for a in snapshot["assets"] if a["id"] == row["asset_id"])
    assert audio["kind"] == "audio" and audio["origin"]["source_id"] == t.cue
    assert audio["properties"]["waveform"] and "files" not in row and "audio" not in row
    assert audio["properties"]["audio_samples"] > audio["properties"]["frames"] * 2000
    assert t.start(body)["state"] == "complete" and len(spoken) == 1

    def quote(voice: str = "nova") -> Json:
        spec = {**body["selection"], "revision_id": t.rev["id"], "voice": voice}
        result = t.s.data("POST", t.path + "/quote", headers={"Idempotency-Key": key(), "If-Match": '"' + t.rev["id"] + '"'}, json=spec)
        assert result["dispatches"] == 0
        return dict(result["steps"][0])

    expected = {"asset_id": audio["id"], "version": t.rev["number"]}
    assert quote()["alternative"] == expected
    assert "alternative" not in quote("alloy")
    t.rev["document"]["clips"][0]["script"]["lines"][0]["start"] = 1000
    t.rev = t.s.save(t.pid, t.rev)
    assert quote()["alternative"] == expected
    t.rev["document"]["clips"][0]["script"]["lines"][0]["speaker"] = "Bob"
    t.rev = t.s.save(t.pid, t.rev)
    assert "alternative" not in quote()
    t.rev["document"]["clips"][0]["script"]["lines"][0].update(speaker="", text="Changed")
    t.rev = t.s.save(t.pid, t.rev)
    assert "alternative" not in quote()
    assert len(spoken) == 1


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
