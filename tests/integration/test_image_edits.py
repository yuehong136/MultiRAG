"""Only the image provider is substituted. Exercise authenticated HTTP, PostgreSQL and blob storage."""

import asyncio
import time
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import timedelta
from io import BytesIO
from pathlib import Path
from threading import Event
from typing import Any

import pytest
import sqlalchemy as sa
from PIL import Image
from sqlalchemy.orm import Session

from api.db.db_models import ImageArtwork, ImageArtworkCommand, ImageBatch, ImageEditDraft, ImageEditItem, ImageVersion, PlatformImageUsage
from api.db.services import edit_plans, edit_worker
from api.db.services.artwork_store import Owner, now
from common.app_config import get_app_config
from core.llm.image_generation import GeneratedImage, ImageResult, InputImage, OpenAIImage
from tests.integration import test_image_artworks as cases
from tests.integration.test_image_artworks import BATCH, ROOT, Studio, key
from tests.support.document_image_http import bootstrapped_engine as bootstrapped_engine
from tests.support.document_image_http import image_http_api as image_http_api
from tests.support.document_image_http import image_http_database as image_http_database
from tests.support.document_image_read_service import image_resources as image_resources

pytestmark = pytest.mark.integration


class Edits(Studio):
    def __init__(self, env: dict[str, Any], patch: pytest.MonkeyPatch) -> None:
        super().__init__(env, patch)
        raw = cases._png
        patch.setattr(cases, "_png", lambda w, h, color: raw(1024, 1024, color))
        root = self.generate(self.payload(n=2))
        self.work = ROOT + "/" + root["artwork"]["id"]
        self.base, self.second = root["artwork"]["version_ids"]
        self.path = self.work + "/edits"
        self.request("GET", self.path, 403, params={"base_version_id": self.base})
        access = get_app_config().image_artwork
        patch.setattr(access, "edits", access.read)
        self.new = {
            "base_version_id": self.base,
            "request_id": key(),
            "state": {
                "model_id": self.openai,
                "tasks": [
                    {
                        "id": key(),
                        "version_id": self.base,
                        "mode": "guide",
                        "marks": [{"kind": "pin", "points": [{"x": 1200, "y": 1400}], "note": "blue"}, {"kind": "arrow", "points": [{"x": 6100, "y": 3000}, {"x": 8000, "y": 4000}], "note": "orange"}],
                    },
                    {
                        "id": key(),
                        "version_id": self.second,
                        "mode": "strict",
                        "feather_px": 24,
                        "marks": [{"kind": "box", "points": [{"x": 5000, "y": 5000}, {"x": 8000, "y": 8000}], "note": "green"}],
                    },
                ],
            },
        }
        res = self.request("POST", self.path, 201, json=self.new)
        self.doc: dict[str, Any] = res.json()["data"]
        self.match = {"If-Match": res.headers["etag"]}
        self.d = self.path + "/" + self.doc["id"]
        self.sent: list[tuple[str, dict[str, Any]]] = []
        vendor = OpenAIImage.async_generate

        async def record(driver: OpenAIImage, prompt: str, images: list[InputImage] | None = None, **params: Any) -> ImageResult:
            self.sent.append((prompt, params))
            assert images and len(images) == 1
            return await vendor(driver, prompt, images, **params)

        patch.setattr(OpenAIImage, "async_generate", record)

    def plan(self, *positions: int) -> tuple[dict[str, Any], dict[str, Any]]:
        current = self.data("GET", self.d)
        latest = {i["task_id"]: i["id"] for i in current["items"]}
        ids = [current["state"]["tasks"][i]["id"] for i in positions]
        request = {"revision": current["revision"], "targets": [{"task_id": i, "previous_id": latest.get(i)} for i in ids]}
        quote = self.data("POST", self.d + "/plans", json=request)
        return quote, {**request, "request_id": key(), "max_calls": len(ids), "plan_id": quote["plan_id"], "plan_digest": quote["plan_digest"], "confirm_unpriced": True}

    def wait_edits(self) -> list[dict[str, Any]]:
        for _ in range(160):
            items = self.data("GET", self.d)["items"]
            if items and all(t["state"] not in {"waiting", "running"} for t in items):
                return items
            time.sleep(0.07)
        raise AssertionError([(t["state"], t["error_code"]) for t in items])

    def change(self, state: dict[str, Any]) -> dict[str, Any]:
        res = self.request("PATCH", self.d, json={"state": state}, headers=self.match)
        self.match = {"If-Match": res.headers["etag"]}
        self.doc = res.json()["data"]
        return self.doc

    def action(self, decision: str, items: list[dict[str, Any]], **extra: Any) -> dict[str, Any]:
        return {"request_id": key(), "decision": decision, "item_ids": [i["id"] for i in items], "revision": self.doc["revision"], **extra}


def test_multi_comment_approval_concurrency_lineage_and_strict_exterior(image_http_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    s = Edits(image_http_api, monkeypatch)
    assert s.data("GET", ROOT + "/capabilities")["edits"]
    assert s.data("POST", s.path, 201, json=s.new)["id"] == s.doc["id"]
    s.request("GET", s.d, 404, "other")
    s.request("GET", s.d, 403, "api")
    s.request("GET", s.d + "/usage", 404, "other")
    s.request("GET", s.d + "/usage", 403, "api")
    assert s.data("GET", s.d + "/usage")["requests"] == 0
    before = s.data("GET", s.work)
    plan, body = s.plan(0, 1)
    assert plan["provider_calls"] == plan["sent_images"] == plan["billable_image_limit"] == 2
    assert [t["method"] for t in plan["items"]] == ["markup", "mask"]
    assert plan["items"][0]["mark_count"] == 2 and plan["items"][0]["preview"].startswith("iVBOR")
    assert plan["items"][0]["selected_pixels"] is None and not plan["items"][0]["feather_px"]
    assert plan["items"][1]["selected_pixels"] == 308**2 and plan["items"][1]["feather_px"] == 24
    for bad in ({"confirm_unpriced": False}, {"max_calls": 1}, {"plan_digest": "0" * 64}, {"targets": list(reversed(body["targets"]))}):
        s.request("POST", s.d + "/runs", 409, json={**body, **bad})
    assert not s.sent
    with ThreadPoolExecutor(2) as pool:
        r1, r2 = pool.map(lambda _: s.data("POST", s.d + "/runs", 202, json=body), range(2))
    assert r1 == r2
    items = s.wait_edits()
    assert len(items) == 2 and all(t["state"] == "ready" for t in items)
    assert len(s.sent) == 2 and "blue" in s.sent[0][0] and "orange" in s.sent[0][0]
    assert "markup" in s.sent[0][1] and "mask" not in s.sent[0][1] and "mask" in s.sent[1][1] and "markup" not in s.sent[1][1]
    assert s.data("GET", s.work)["version_count"] == before["version_count"]
    strict = next(t for t in items if t["version_id"] == s.second)
    with Image.open(BytesIO(s.image(strict["file_id"]))) as image:
        assert image.getpixel((600, 600)) == (0, 128, 0, 255) and image.getpixel((511, 600)) == (255, 255, 0, 255)
    for trial in items:
        record = s.data("GET", BATCH + "/" + trial["batch_id"])
        assert record["edit_candidate"] and record["edit_target"]["edit_id"] == s.doc["id"] and not record.get("artwork") and record["prompt"] == ""
        s.request("POST", ROOT + "/import", 409, json={"request_id": key(), "batch_id": trial["batch_id"], "output_index": 0})
        paid = {"request_id": key(), "model_id": s.openai, "image_ids": [trial["file_id"]], "prompt": "not accepted"}
        assert s.request("POST", BATCH, 422, json=paid).json()["detail"] == "invalid_reference"
        s.image(trial["file_id"], 404, "other")
    decision = s.action("accept", items)
    accepted = s.data("POST", s.d + "/decisions", json=decision)
    assert accepted == s.data("POST", s.d + "/decisions", json=decision)
    assert s.data("GET", s.work)["version_count"] == 4 and len(accepted["version_ids"]) == 2
    assert s.data("GET", s.work)["primary_version_id"] == before["primary_version_id"]
    for trial, version in zip(items, accepted["version_ids"], strict=True):
        child = s.data("GET", s.work + "/versions/" + version)
        assert child["parent_version_id"] == trial["version_id"] and child["output"] == {"kind": "flat", "file_id": trial["file_id"]} and child["operation"] == "edit"
        assert child["inputs"][0]["version_id"] == trial["version_id"]
        s.request("DELETE", BATCH + "/" + trial["batch_id"])
        assert s.image(trial["file_id"])
    s.request("POST", s.d + "/plans", 409, json={"revision": 1, "targets": [{"task_id": items[0]["task_id"], "previous_id": items[0]["id"]}]})
    with Session(s.env["engine"]) as db:
        ledger = list(db.scalars(sa.select(PlatformImageUsage).where(PlatformImageUsage.run_id.in_([t["batch_id"] for t in items]))))
        assert len(ledger) == 2 and {r.operation for r in ledger} == {"edit", "mask"}
    usage = s.data("GET", s.d + "/usage")
    assert usage["draft_id"] == s.doc["id"] and usage["requests"] == usage["successful"] == usage["generated_images"] == 2
    assert len(s.sent) == 2


def test_edit_migration_repeatable_and_guarded(bootstrapped_engine: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from alembic.script import ScriptDirectory

    from tests.support.database import _alembic_config

    script = ScriptDirectory.from_config(_alembic_config())
    rev = script.get_revision("f38edc4b716a")
    assert rev and rev.down_revision == "ea3280bf6217"
    schema = "edits_" + key()
    with bootstrapped_engine.begin() as db:
        db.execute(sa.schema.CreateSchema(schema))
        for name in ["da679b141f03", "ea3280bf6217", "f38edc4b716a"]:
            mod = script.get_revision(name).module
            monkeypatch.setattr(mod, "_SCHEMA", schema)
            monkeypatch.setattr(mod, "op", Operations(MigrationContext.configure(db)))
            mod.upgrade()
            mod.upgrade()
        assert len(sa.inspect(db).get_table_names(schema=schema)) == 9
        for model in (ImageEditDraft, ImageEditItem):
            columns = sa.inspect(db).get_columns(model.__tablename__, schema=schema)
            assert {c["name"] for c in columns} == set(model.__table__.c.keys())
            indexes = {i["name"] for i in sa.inspect(db).get_indexes(model.__tablename__, schema=schema)}
            table = model.__table__
            assert isinstance(table, sa.Table)
            assert all(index.name in indexes for index in table.indexes)
        rev.module.downgrade()
        assert len(sa.inspect(db).get_table_names(schema=schema)) == 7
        rev.module.upgrade()
        meta = sa.MetaData(schema=schema)
        draft = sa.Table("t_ai_image_edit_draft", meta, autoload_with=db)
        w, v = key(), key()
        base = {"tenant_id": key(), "owner_id": key()}
        db.execute(meta.tables[f"{schema}.t_ai_image_artwork"].insert().values(**base, id=w, title="", revision=1, state="active", updated_at=sa.func.now()))
        db.execute(
            meta.tables[f"{schema}.t_ai_image_version"]
            .insert()
            .values(**base, id=v, artwork_id=w, operation="generate", state="active", batch_id=key(), output_index=0, output={}, created_at=sa.func.now())
        )
        db.execute(draft.insert().values(**base, id=key(), artwork_id=w, base_version_id=v, revision=1, updated_at=sa.func.now(), content={}, offer={}))
        with pytest.raises(RuntimeError, match="attempts exist"):
            rev.module.downgrade()
        assert db.scalar(sa.select(sa.func.count()).select_from(draft)) == 1
        db.execute(sa.schema.DropSchema(schema, cascade=True))


def test_reject_stale_price_expired_tickets_and_unrecognized_inputs(image_http_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    s = Edits(image_http_api, monkeypatch)
    s.request("POST", s.path, 412, json={**s.new, "request_id": key()})
    s.request("PATCH", s.d, 428, json={"state": s.doc["state"]})
    future = deepcopy(s.doc["state"])
    future["tasks"][1]["version_id"] = key()
    s.request("PATCH", s.d, 404, json={"state": future}, headers=s.match)
    invalid = deepcopy(s.doc["state"])
    invalid["tasks"][0]["marks"][0]["url"] = "private-string"
    assert b"private-string" not in s.request("PATCH", s.d, 422, json={"state": invalid}, headers=s.match).content
    plan, run = s.plan(0)
    with monkeypatch.context() as local:
        local.setattr(edit_plans, "now", lambda: now() + timedelta(minutes=6))
        assert s.request("POST", s.d + "/runs", 409, json=run).json()["detail"] == "plan_expired"
    with monkeypatch.context() as local:
        original = edit_plans.price_for

        async def changed(*a: Any, **k: Any) -> dict[str, Any]:
            return {**await original(*a, **k), "price_digest": "0" * 64}

        local.setattr(edit_plans, "price_for", changed)
        assert s.request("POST", s.d + "/runs", 409, json=run).json()["detail"] == "plan_changed"
    old = s.match
    state = deepcopy(s.doc["state"])
    state["tasks"][0]["marks"].append(deepcopy(state["tasks"][0]["marks"][0]))
    s.change(state)
    s.request("PATCH", s.d, 412, json={"state": state}, headers=old)
    s.request("POST", s.d + "/runs", 409, json=run)
    overlap, start = s.plan(0)
    assert overlap["items"][0]["overlap"]
    assert s.request("POST", s.d + "/runs", 409, json=start).json()["detail"] == "overlap_confirmation"
    state["model_id"] = s.volc
    s.change(state)
    req = {"revision": s.doc["revision"], "targets": start["targets"]}
    assert s.request("POST", s.d + "/plans", 422, json=req).json()["detail"] == "edit_unsupported"
    state["tasks"][0].update(marks=[], prompt="blue")
    s.change(state)
    volc, _ = s.plan(0)
    assert volc["items"][0]["estimated_cost_cny"] == 0.18 and volc["items"][0]["method"] == "whole"
    s.request("DELETE", s.d, headers=s.match)
    s.request("GET", s.d, 404)
    assert not s.sent


def test_cancel_only_waiting_and_original_branch_after_change(image_http_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    s = Edits(image_http_api, monkeypatch)
    entered, release = Event(), Event()
    vendor = OpenAIImage.async_generate

    async def hold(driver: OpenAIImage, *a: Any, **kwargs: Any) -> ImageResult:
        entered.set()
        assert await asyncio.to_thread(release.wait, 15)
        return await vendor(driver, *a, **kwargs)

    monkeypatch.setattr(OpenAIImage, "async_generate", hold)
    _, command = s.plan(0, 1)
    try:
        run = s.data("POST", s.d + "/runs", 202, json=command)
        assert entered.wait(6)
        assert s.data("GET", s.work + "/deletion-impact", params={"version_id": s.base})["pending_tasks"] >= 1
        s.request("DELETE", s.d, 409, headers=s.match)
        s.request("POST", s.d + "/decisions", 409, json=s.action("cancel", [run["items"][0]]))
        cancel = s.action("cancel", [run["items"][1]])
        assert s.data("POST", s.d + "/decisions", json=cancel) == s.data("POST", s.d + "/decisions", json=cancel)
        state = deepcopy(s.doc["state"])
        state["tasks"][0]["prompt"] = "changed while running"
        s.change(state)
        assert s.doc["revision"] == 2
    finally:
        release.set()
    items = s.wait_edits()
    assert {t["state"] for t in items} == {"ready", "cancelled"}
    item = next(t for t in items if t["state"] == "ready")
    assert item["stale"] and item["original"]["prompt"] == ""
    s.request("POST", s.d + "/decisions", 412, json=s.action("accept", [item]))
    version = s.data("POST", s.d + "/decisions", json=s.action("accept", [item], accept_original=True))["version_ids"][0]
    assert s.data("GET", s.work + "/versions/" + version)["parent_version_id"] == s.base
    assert len(s.sent) == 1


def test_unknown_freezes_queue_requires_new_offer_and_explicit_ack(image_http_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    s = Edits(image_http_api, monkeypatch)
    state = deepcopy(s.doc["state"])
    state["tasks"][0].update(prompt="timeout", marks=[])
    s.change(state)
    _, run = s.plan(0, 1)
    first = s.data("POST", s.d + "/runs", 202, json=run)
    items = s.wait_edits()
    assert {t["state"] for t in items} == {"unknown", "cancelled"}
    assert s.data("POST", s.d + "/runs", 202, json=run) == first
    assert len(s.sent) == 1
    state["tasks"][0]["prompt"] = "retry manually"
    s.change(state)
    proof, second = s.plan(0)
    assert proof["items"][0]["unknown_retry"]
    assert s.request("POST", s.d + "/runs", 409, json=second).json()["detail"] == "unknown_confirmation"
    s.data("POST", s.d + "/runs", 202, json={**second, "confirm_unknown": True})
    after = s.wait_edits()
    assert {t["state"] for t in after} == {"ready", "cancelled"} and len(s.sent) == 2
    old = next(i["batch_id"] for i in items if i["state"] == "unknown")
    assert "edit_target" not in s.data("GET", BATCH + "/" + old)
    ready = next(t for t in after if t["state"] == "ready")
    s.data("POST", s.d + "/decisions", json=s.action("discard", [ready]))
    s.image(ready["file_id"], 404)
    public = s.data("GET", BATCH + "/" + ready["batch_id"])
    assert public["edit_candidate"] and "edit_target" not in public
    s.request("POST", s.d + "/decisions", 409, json=s.action("accept", [ready]))
    assert len(s.sent) == 2


def test_failure_and_only_retry_failed_item(image_http_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    s = Edits(image_http_api, monkeypatch)
    vendor = OpenAIImage.async_generate

    async def shifted(driver: OpenAIImage, *a: Any, **kwargs: Any) -> ImageResult:
        if "mask" in kwargs:
            return ImageResult([GeneratedImage(cases.png(Image.new("RGB", (1000, 1000), "red")), "image/png")])
        return await vendor(driver, *a, **kwargs)

    with monkeypatch.context() as local:
        local.setattr(OpenAIImage, "async_generate", shifted)
        _, run = s.plan(0, 1)
        s.data("POST", s.d + "/runs", 202, json=run)
        items = s.wait_edits()
    assert {i["state"] for i in items} == {"ready", "failed"}
    failed = next(i for i in items if i["state"] == "failed")
    assert failed["error_code"] == "selection_mismatch" and failed["file_id"] is None
    s.request("POST", s.d + "/decisions", 409, json=s.action("accept", items))
    assert s.data("GET", s.work)["version_count"] == 2
    proof, retry = s.plan(1)
    assert proof["provider_calls"] == 1 and proof["items"][0]["task_id"] == failed["task_id"]
    s.data("POST", s.d + "/runs", 202, json=retry)
    final = s.wait_edits()
    assert all(t["state"] == "ready" for t in final) and len(s.sent) == 2
    assert s.data("GET", s.d + "/usage")["requests"] == 3
    assert next(t["id"] for t in items if t["state"] == "ready") in {t["id"] for t in final}
    assert len(s.data("POST", s.d + "/decisions", json=s.action("accept", final))["version_ids"]) == 2


def test_restart_recovers_unclaimed_tasks_and_fences_abandoned_payment(image_http_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    s = Edits(image_http_api, monkeypatch)

    async def dropped(*args: Any) -> None:
        pass

    with monkeypatch.context() as local:
        local.setattr(edit_worker, "dispatch", dropped)
        _, command = s.plan(0, 1)
        run = s.data("POST", s.d + "/runs", 202, json=command)
        assert not s.sent

    async def flush() -> None:
        async with asyncio.TaskGroup() as group:
            await edit_worker.recover_once(group, set())

    owner = Owner(s.owner, s.owner)
    first = asyncio.run(edit_worker._claim(owner, run["run_id"]))
    assert isinstance(first, tuple)
    assert asyncio.run(edit_worker._claim(owner, run["run_id"])) is False
    with Session(s.env["engine"]) as db:
        db.execute(sa.update(ImageBatch).where(ImageBatch.id == first[0]).values(state="running", created_at=now() - timedelta(hours=1)))
        db.commit()
    asyncio.run(flush())
    assert not s.sent and {i["state"] for i in s.wait_edits()} == {"unknown", "cancelled"}
    with monkeypatch.context() as local:
        local.setattr(edit_worker, "dispatch", dropped)
        _, retry = s.plan(1)
        s.data("POST", s.d + "/runs", 202, json=retry)
    asyncio.run(flush())
    asyncio.run(flush())
    assert len(s.sent) == 1 and {i["state"] for i in s.wait_edits()} == {"unknown", "ready"}


def test_review_only_until_accepted_and_reanchor_after_source_deletion(image_http_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    from sqlalchemy.ext.asyncio import AsyncSession

    from api.db.services.platform_videos import _hold
    from api.media.video_jobs import VideoOwner
    from common.video_protocol import VideoError

    s = Edits(image_http_api, monkeypatch)
    _, run = s.plan(0, 1)
    s.data("POST", s.d + "/runs", 202, json=run)
    trials = {t["version_id"]: t for t in s.wait_edits()}
    lost, kept = trials[s.base], trials[s.second]

    async def hold(tenant: str, file_id: str) -> None:
        async with AsyncSession(s.env["async_engine"]) as db:
            await _hold(db, VideoOwner("platform", tenant, s.owner), file_id)

    with pytest.raises(VideoError, match="invalid_video_frame"):
        asyncio.run(hold(s.owner, kept["file_id"]))
    before = s.data("GET", s.work)
    headers = {"If-Match": f'"artwork-{before["revision"]}"', "Idempotency-Key": key()}
    s.data("DELETE", s.work + "/versions/" + s.base, headers=headers)
    s.image(lost["file_id"], 404)
    s.request("GET", s.path, 404, params={"base_version_id": s.base})
    assert s.data("GET", s.path, params={"base_version_id": s.second})["items"][0]["id"] == s.doc["id"]
    s.request("PATCH", s.d, 412, json={"state": s.doc["state"]}, headers=s.match)
    s.doc = s.data("GET", s.d)
    assert s.doc["base_version_id"] == s.second and s.doc["revision"] == 2
    assert [r["version_id"] for r in s.doc["state"]["tasks"]] == [s.second]
    assert [i["id"] for i in s.doc["items"]] == [kept["id"]]
    assert not s.doc["items"][0]["stale"]
    s.data("POST", s.d + "/decisions", json=s.action("accept", [kept]))
    with pytest.raises(VideoError, match="invalid_video_frame"):
        asyncio.run(hold(s.env["ids"]["other"], kept["file_id"]))
    asyncio.run(hold(s.owner, kept["file_id"]))
    assert len(s.sent) == 2


@pytest.mark.parametrize("start", ["ea3280bf6217", "b2e8c43d610a", "f38edc4b716a"])
def test_independent_editor_and_compilation_branches_merge_without_rewriting_history(tmp_path: Path, start: str) -> None:
    from alembic import command
    from alembic.script import ScriptDirectory

    from tests.support.database import _alembic_config, scratch_database

    cfg = _alembic_config()
    graph = ScriptDirectory.from_config(cfg)
    assert len(graph.get_heads()) == 1
    joined = "9fc732adf816"
    parents = graph.get_revision(joined).down_revision
    assert isinstance(parents, (list, tuple)) and len(parents) == 2
    assert set(parents) == {"f38edc4b716a", "b2e8c43d610a"}
    with scratch_database(tmp_path, bootstrap=False) as isolated, isolated.begin() as db:
        cfg.attributes["connection"] = db
        db.execute(sa.schema.CreateSchema("usr_ai"))
        db.execute(sa.text("CREATE TABLE usr_ai.t_ai_knowledgebases (id varchar(32) PRIMARY KEY)"))
        db.execute(sa.text("INSERT INTO usr_ai.t_ai_knowledgebases VALUES ('existing')"))
        command.stamp(cfg, "fa7298cbe416")
        command.upgrade(cfg, start)
        tables = set(sa.inspect(db).get_table_names(schema="usr_ai"))
        if start == "ea3280bf6217":
            assert "t_ai_image_layout_draft" in tables
            assert "t_ai_image_edit_draft" not in tables and "t_ai_compilation_rows" not in tables
        command.upgrade(cfg, joined)
        command.upgrade(cfg, joined)
        assert db.execute(sa.text("SELECT version_num FROM usr_ai.alembic_version")).scalars().all() == [joined]
        assert db.execute(sa.text("SELECT id, skill_task_id, artifact_task_id, skill_task_finish_at, artifact_task_finish_at FROM usr_ai.t_ai_knowledgebases")).one() == (
            "existing",
            None,
            None,
            None,
            None,
        )
        after = set(sa.inspect(db).get_table_names(schema="usr_ai"))
        assert {"t_ai_compilation_template_groups", "t_ai_compilation_rows", "t_ai_compilation_versions", "t_ai_image_edit_draft", "t_ai_image_edit_item"} <= after
        assert not tables - after


def test_recovery_respects_tenant_slots_before_applying_the_scan_limit(bootstrapped_engine: Any) -> None:
    # Deliberately keep more than one recovery page queued for the oldest tenant.
    # All synthetic rows remain inside this transaction and cannot be dispatched.
    with Session(bootstrapped_engine) as db:
        stamp = now()

        def enqueue(tenant: str, count: int, busy: int) -> list[str]:
            nonlocal stamp
            pending = []
            for pos in range(count):
                stamp += timedelta(milliseconds=1)
                scope = Owner(tenant, key()).keys()
                work, version, run, draft = (key() for _ in range(4))
                db.add(ImageArtwork(**scope, id=work, state="active", updated_at=stamp))
                db.flush()
                db.add(ImageVersion(**scope, id=version, artwork_id=work, operation="generate", batch_id=key(), output_index=0, output={}, created_at=stamp))
                db.add(ImageArtworkCommand(**scope, id=run, artwork_id=work, operation="edit_run", request_id=key(), fingerprint="a" * 64, state="ready", updated_at=stamp))
                db.flush()
                db.add(ImageEditDraft(**scope, id=draft, artwork_id=work, base_version_id=version, revision=1, updated_at=stamp, content={}))
                db.flush()
                for i in range(2):
                    state = "running" if pos < busy and not i else "waiting"
                    db.add(ImageEditItem(**scope, draft_id=draft, task_id=key(), run_id=run, version_id=version, created_at=stamp, updated_at=stamp, revision=1, position=i, snapshot={}, state=state))
                if pos >= busy:
                    pending.append(run)
            db.flush()
            return pending

        enqueue(key(), 21, 3)
        a, b, c = enqueue(key(), 4, 0), enqueue(key(), 4, 0), enqueue(key(), 4, 2)
        assert [row.run_id for row in db.execute(edit_worker._due_runs())] == [a[0], b[0], a[1], b[1], a[2], b[2], c[0]]
