"""Crash boundaries over PostgreSQL, actual local rendering and the ordinary control API."""

import asyncio
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy.orm import Session

from api.db.db_models import StudioMission, StudioShoot
from api.db.services import studio_mission_worker as worker
from api.db.services import studio_planner, studio_runner
from api.db.services.studio_lease import Lease
from api.db.services.studio_store import Actor, Json
from api.media.studio_direction import Direction
from api.media.studio_protocol import StudioError
from common.app_config import get_app_config
from tests.integration.test_studio_arc import sequence, suggest
from tests.integration.test_studio_continuity import Reel
from tests.integration.test_studio_methods import choose
from tests.integration.test_studio_missions import Stage, consent
from tests.support.creative_studio import key
from tests.support.document_image_http import bootstrapped_engine as bootstrapped_engine
from tests.support.document_image_http import image_http_api as image_http_api
from tests.support.document_image_http import image_http_database as image_http_database
from tests.support.document_image_read_service import image_resources as image_resources

pytestmark = pytest.mark.integration


async def no_worker(*args: Any) -> None:
    pass


class Interrupted:
    def __init__(self, b: Stage, patch: pytest.MonkeyPatch, *, finish_first: bool) -> None:
        self.b = b
        methods = choose(b, patch)
        self.plan = b.propose(methods=methods)
        suffix, body, _ = b.schedule(self.plan)
        self.shots = body["shoots"]
        self.pid = b.path.rsplit("/", 1)[1]
        user = b.env["ids"]["owner"]
        self.actor = Actor(user, user)
        with patch.context() as stop:
            stop.setattr(worker, "run", no_worker)
            self.mid = b.send(suffix, body, 202)["id"]
        self.token = key()
        self.control = "/" + self.mid + "/control"
        if finish_first:
            sid, spec = self.next_item()
            asyncio.run(studio_runner.run(self.actor, self.pid, sid, spec))
            assert b.full(self.mid)["shoots"][0]["state"] == "complete"
        self.sid, self.spec = self.next_item()

    def next_item(self) -> tuple[str, Direction]:
        current = asyncio.run(worker._next(self.actor, self.pid, self.mid, self.token, 0))
        assert current and not current[2] and current[1].action == "camera"
        return current[0], current[1]

    def expire(self) -> str:
        with Session(self.b.env["engine"]) as db:
            batch = db.get(StudioMission, self.mid)
            child = db.get(StudioShoot, self.sid)
            assert batch and child and child.approval_id
            self.approval = child.approval_id
            batch.due_at = child.due_at = datetime.now(UTC) - timedelta(seconds=1)
            db.commit()
        return str(self.sid)

    def resume(self) -> Json:
        paused = self.b.full(self.mid)["mission"]
        assert paused["state"] == "paused" and paused["error"] == "job_interrupted"
        pending = [s for s in paused["steps"] if s["state"] == "pending"]
        assert pending[0]["restart_local"] and pending[0]["shoot_id"] == self.sid
        assert paused["remaining"]["budget"]["calls"] == 0
        return {"action": "resume", "epoch": paused["epoch"], "consent": consent(paused["remaining"])}


@pytest.mark.parametrize("finish_first", [True, False])
def test_resume_same_local_approval_after_crash(image_http_api: Json, monkeypatch: pytest.MonkeyPatch, finish_first: bool) -> None:
    b = Stage(image_http_api, monkeypatch)
    case = Interrupted(b, monkeypatch, finish_first=finish_first)
    before = b.full(case.mid)
    assert before["mission"]["state"] == "running"
    old = None
    if finish_first:
        claimed = asyncio.run(Lease.claim(case.actor, case.pid, case.sid, copy=False))
        assert claimed
        old = claimed[0]
        asyncio.run(old.scene(case.spec, dispatch=0))
    case.expire()
    body = case.resume()
    assert case.resume() == body
    with Session(b.env["engine"]) as db:
        batch = db.get(StudioMission, case.mid)
        assert batch and batch.state == "running" and batch.epoch == 0
        assert batch.receipt["steps"][-1 if finish_first else 0]["state"] == "active"
    flags = get_app_config().skill_use
    with monkeypatch.context() as disabled:
        disabled.setattr(flags, "activation", frozenset())
        assert b.send(case.control, body, 409)["detail"] == "method_unavailable"
    assert b.send(case.control, {**body, "consent": {**body["consent"], "calls": 1}}, 409)["detail"] == "budget_changed"
    run = studio_runner.run
    seen: list[str] = []

    async def resume(actor: Actor, pid: str, sid: str, spec: Direction, **opts: Any) -> None:
        seen.append(sid)
        if sid == case.sid:
            assert opts == {"restart_epoch": 1}
            assert await Lease.claim(actor, pid, sid, copy=False) is None
        await run(actor, pid, sid, spec, **opts)

    monkeypatch.setattr(studio_runner, "run", resume)
    stamp = key()
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: b.send(case.control, body, request=stamp), range(2)))
    assert {v["epoch"] for v in results} == {1}
    assert b.send(case.control, body, 409)["detail"] == "run_changed"
    assert b.done(case.mid)["state"] == "complete"
    assert asyncio.run(worker._next(case.actor, case.pid, case.mid, case.token, 0)) is None
    if old:
        with pytest.raises(StudioError):
            asyncio.run(old.update(0, state="failed"))
    result = b.full(case.mid)
    base = f"{b.base}/{case.mid}/events?branch_id="
    url = base + b.rev["branch_id"]
    b.request("GET", url, 404, actor="other")
    b.request("GET", base + key(), 404)
    trail = b.data("GET", url)
    cursor = trail["cursor"]
    assert trail["mission_id"] == case.mid and trail["revision_id"] == b.rev["id"] and not trail["truncated"]
    assert cursor == result["mission"]["event_seq"]
    assert [item["seq"] for item in trail["events"]] == list(range(1, cursor + 1))
    assert all(set(item) == {"seq", "at", "state", "completed", "pending", "action", "target_id"} for item in trail["events"])
    assert trail["events"][-1]["completed"] == 2
    assert b.data("GET", f"{url}&after={cursor}")["events"] == []
    b.request("GET", f"{url}&after={cursor + 1}", 409)
    delta = b.data("GET", f"{url}&after={before['mission']['event_seq']}")["events"]
    assert [item["action"] for item in delta if item["action"]] == ["resume", "restart_local"]
    assert delta[1]["target_id"] == case.spec.target_id and delta[1]["completed"] == int(finish_first)
    assert seen == case.shots[int(finish_first) :]
    assert [s["id"] for s in result["shoots"]] == case.shots
    assert len(b.recent()["items"]) == 2 and not b.calls
    assert len(result["assets"]) == 2
    if finish_first:
        assert before["shoots"][0] == result["shoots"][0]
    with Session(b.env["engine"]) as db:
        child = db.get(StudioShoot, case.sid)
        assert child and child.approval_id == case.approval and child.receipt["restart_count"] == 1
        assert child.receipt["reservation"] == case.mid


def test_expired_lease_is_not_permission_to_restart_an_unknown_dispatch(image_http_api: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    b = Stage(image_http_api, monkeypatch)
    case = Interrupted(b, monkeypatch, finish_first=False)
    case.expire()
    body = case.resume()
    with Session(b.env["engine"]) as db:
        child = db.get(StudioShoot, case.sid)
        assert child
        child.receipt = {**child.receipt, "items": [{"state": "sending", "submitted": True}]}
        db.commit()
    receipt = b.full(case.mid)["mission"]
    assert receipt["state"] == "uncertain" and not receipt["remaining"]
    assert b.send(case.control, body, 409)["detail"] == "mission_replan"
    assert case.sid == b.recent()["items"][0]["id"]
    assert not b.calls


def test_closing_an_interrupted_batch_is_terminal(image_http_api: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    b = Stage(image_http_api, monkeypatch)
    case = Interrupted(b, monkeypatch, finish_first=False)
    case.expire()
    body = case.resume()
    assert b.send(case.control, {"action": "stop", "epoch": 0})["state"] == "stopped"
    after = b.full(case.mid)["mission"]
    assert not after["remaining"] and after["state"] == "stopped"
    assert b.send(case.control, body, 409)["detail"] == "run_changed"
    assert not b.calls


def test_late_dispatch_returns_accounting_and_proposal_without_auto_submitting(image_http_api: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    b = Reel(image_http_api, monkeypatch)
    model = b.chat()
    entered = threading.Event()
    release = threading.Event()

    async def slow(cfg: Json, content: Json, *args: Any, **kwargs: Any) -> tuple[str, Json]:
        b.calls.append(content)
        entered.set()
        assert await asyncio.to_thread(release.wait, 12)
        return suggest(content), {"tokens": 25, "input": 15, "output": 10}

    monkeypatch.setattr(studio_planner, "structured", slow)
    brief = sequence(b, model)
    brief["scope"].update(fields=[])
    brief["scope"]["arc"]["samples"] = []
    offer = b.prepare(brief)
    request = key()
    mid = b.send("", offer, 202, request)["id"]
    try:
        assert entered.wait(8)
        with Session(b.env["engine"]) as db:
            row = db.get(StudioMission, mid)
            assert row and row.state == "sending"
            row.due_at = datetime.now(UTC) - timedelta(seconds=1)
            db.commit()
        assert b.full(mid)["mission"]["state"] == "uncertain"
        assert b.send("", offer, 202, request)["state"] == "uncertain"
    finally:
        release.set()
    for _ in range(100):
        result = b.full(mid)["mission"]
        if result["usage"]:
            break
        time.sleep(0.05)
    assert result["state"] == "ready" and result["proposal"] and not result["trial_id"]
    assert len(b.calls) == 1 and result["usage"]["tokens"] == 25
    assert not b.recent()["items"]
