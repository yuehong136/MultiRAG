"""Phase three across authenticated HTTP, physical storage and a scratch PostgreSQL schema."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import timedelta
from io import BytesIO
from typing import Any
from zipfile import ZipFile

import pytest
import sqlalchemy as sa
from PIL import Image
from sqlalchemy.orm import Session

from api.db.db_models import ImageLayoutDraft, ImageVersion
from api.db.services import layout_background, layout_delivery
from api.db.services.file_service import FileService
from api.media.layout_protocol import SIZES
from common.app_config import get_app_config
from tests.integration.test_image_artworks import BATCH, ROOT, VERSION, Studio, _input, key
from tests.support.document_image_http import bootstrapped_engine as bootstrapped_engine
from tests.support.document_image_http import image_http_api as image_http_api
from tests.support.document_image_http import image_http_database as image_http_database
from tests.support.document_image_read_service import image_resources as image_resources

pytestmark = pytest.mark.integration


def setup(env: dict[str, Any], patch: pytest.MonkeyPatch, *, flat: bool = False) -> tuple[Studio, str, str, dict[str, Any]]:
    studio = Studio(env, patch)
    access = get_app_config().image_artwork
    initial = studio.generate(studio.payload())
    artwork = initial["artwork"]["id"]
    work = ROOT + "/" + artwork
    source = initial if flat else studio.generate(studio.payload(work=artwork, inputs=[_input(initial)], operation="split"))
    base = source["artwork"]["version_ids"][0]
    studio.request("GET", work + "/drafts", 403, params={"base_version_id": base})
    for option in ("layouts", "background"):
        patch.setattr(access, option, access.read)
    output = None if flat else studio.data("GET", work + "/versions/" + base)["output"]
    state: dict[str, Any] = {"output": output, "boards": [{"id": name, "selected": name != "wide"} for name in SIZES]}
    return studio, work, base, {"request_id": key(), "base_version_id": base, "state": state}


def draft(s: Studio, work: str, new: dict[str, Any]) -> tuple[str, dict[str, Any], dict[str, str]]:
    response = s.request("POST", work + "/drafts", 201, json=new)
    data = response.json()["data"]
    return work + "/drafts/" + data["id"], data, {"If-Match": response.headers["etag"]}


def test_revision_conflict_fork_deletion_and_original_checks(image_http_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    s, w, base, new = setup(image_http_api, monkeypatch)
    path, current, etag = draft(s, w, new)
    assert draft(s, w, new)[0] == path and current["revision"] == 1
    s.request("POST", w + "/drafts", 412, json={**new, "request_id": key()})
    s.request("GET", path, 404, "other")
    s.request("GET", path, 403, "api")
    bad = deepcopy(current["state"])
    bad["output"]["layers"][1]["source_file_id"] = key()
    s.request("PATCH", path, 422, json={"state": bad}, headers=etag)
    s.request("PATCH", path, 428, json={"state": current["state"]})
    changed = deepcopy(current["state"])
    changed["locked"] = [changed["output"]["layers"][1]["layer_id"]]
    changed["boards"][1]["selected"] = True
    with ThreadPoolExecutor(2) as pool:
        bodies = [deepcopy(changed), deepcopy(changed)]
        bodies[0]["boards"][1]["focus_x"] = 0.83

        def update(value: dict[str, Any]) -> int:
            import requests

            return requests.patch(s.env["base"] + "/api/v1" + path, headers={"Authorization": "Bearer " + s.env["tokens"]["owner"], **etag}, json={"state": value}, timeout=10).status_code

        assert sorted(pool.map(update, bodies)) == [200, 412]
    restored = s.data("GET", path)
    assert restored["revision"] == 2 and restored["state"] in bodies
    alt, _, other_etag = draft(s, w, {"state": changed, "base_version_id": base, "request_id": key(), "fork": True})
    assert alt != path
    assert len(s.data("GET", w + "/drafts", params={"base_version_id": base})["items"]) == 2
    s.request("DELETE", alt, 412, headers=etag)
    s.request("DELETE", alt, headers=other_etag)
    s.request("GET", alt, 404)
    current_work = s.wait(w, ready=True)
    s.request("DELETE", w + "/versions/" + base, headers={"If-Match": f'"artwork-{current_work["revision"]}"', "Idempotency-Key": key()})
    s.request("GET", path, 404)
    with Session(s.env["engine"]) as db:
        assert not db.get(ImageLayoutDraft, current["id"])


def test_atomic_derivations_and_export_without_generation(image_http_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    s, w, base, new = setup(image_http_api, monkeypatch)
    caps = s.data("GET", ROOT + "/capabilities")
    assert caps["layouts"] and caps["background"]
    state = new["state"]
    layers = state["output"]["layers"]
    if caps["fonts"]:
        layers[1].update(mode="text", text={"value": "A", "font_key": caps["fonts"][0]["key"], "size_px": 32, "line_height_px": 40, "align": "center", "color": "#223344"})
        state["headline_id"] = layers[1]["layer_id"]
        state["boards"][1]["title"] = "B"
    state["locked"] = [layers[-1]["layer_id"]]
    for board in state["boards"]:
        board["fit"] = "follow"
    path, current, _ = draft(s, w, new)
    start = s.data("GET", w)
    preview = s.data("POST", path + "/plans", json={"revision": 1})
    assert preview["provider_calls"] == 0 and preview["can_publish"] and preview["deliverables"] == 2
    assert all(i["png"] and not i["error"] for i in preview["boards"])
    command = {"draft_id": current["id"], "revision": 1, "request_id": key(), "plan_digest": preview["plan_digest"]}
    s.request("POST", w + "/derivations", 412, json={**command, "plan_digest": "1" * 64})
    captures = []
    original = layout_delivery.store_runtime_image

    def fail(*args: Any, **kwargs: Any) -> dict[str, Any]:
        if len(captures) == 2:
            raise layout_delivery.PixelError("render_failed")
        result = original(*args, **kwargs)
        captures.append(result["id"])
        return result

    with monkeypatch.context() as local:
        local.setattr(layout_delivery, "store_runtime_image", fail)
        s.request("POST", w + "/derivations", 422, json=command)
    assert len(captures) == 2
    for file_id in captures:
        with pytest.raises(layout_delivery.RuntimeAttachmentError):
            FileService.resolve_runtime_upload(s.owner, file_id)
    assert s.data("GET", w)["version_count"] == start["version_count"]

    def publish(request: str) -> dict[str, Any]:
        return s.data("POST", w + "/derivations", 201, json={**command, "request_id": request})

    other_id = key()
    with ThreadPoolExecutor(2) as pool:
        a, b = pool.map(publish, [command["request_id"], other_id])
    for reserved in (command["request_id"], other_id):
        s.request("POST", w + "/derivations", 409, json={**command, "request_id": reserved, "revision": 2})
    assert a == b == publish(command["request_id"])
    assert s.data("POST", path + "/plans", json={"revision": 1})["delivery"] == a
    assert set(a["boards"]) == {"square", "story"}
    assert len(a["version_ids"]) == 2
    after = s.wait(w, ready=True)
    assert after["version_count"] == start["version_count"] + 2 and after["primary_version_id"] == start["primary_version_id"]
    assert after["revision"] == start["revision"] + 1 and len(s.calls) == 2
    for name, version in a["boards"].items():
        child = s.data("GET", w + "/versions/" + version)
        VERSION.validate(child)
        assert child["operation"] == "compose" and child["parent_version_id"] == base and not child["inputs"]
        output = child["output"]
        assert (output["canvas"]["width"], output["canvas"]["height"]) == SIZES[name]
        assert [layer["source_file_id"] for layer in output["layers"][1:]] == [layer["source_file_id"] for layer in layers[1:]]
        assert output["layers"][0]["source_file_id"] != layers[0]["source_file_id"]
        assert s.image(output["layers"][0]["source_file_id"])
        s.image(output["layers"][0]["source_file_id"], 404, "other")
        s.request("POST", w + "/versions", 422, json={"parent_version_id": base, "request_id": key(), "operation": "compose", "output": output})
    zip_req = {"version_ids": a["version_ids"]}
    s.request("POST", w + "/export-packs", 404, "other", json=zip_req)
    s.request("POST", w + "/export-packs", 422, json={"version_ids": a["version_ids"] * 2})
    archive = s.request("POST", w + "/export-packs", json=zip_req).content
    assert archive == s.request("POST", w + "/export-packs", json=zip_req).content
    with ZipFile(BytesIO(archive)) as pack:
        assert all(info.date_time == (1980, 1, 1, 0, 0, 0) for info in pack.infolist())
        assert len(pack.namelist()) == 2 and pack.testzip() is None
        for file, expected in zip(pack.namelist(), [(1080, 1080), (1080, 1920)], strict=True):
            with Image.open(BytesIO(pack.read(file))) as decoded:
                assert decoded.size == expected
    with Session(s.env["engine"]) as db:
        assert len(db.scalars(sa.select(ImageVersion).where(ImageVersion.parent_version_id == base)).all()) == 2


def test_flat_fit_and_disabled_paid_plan(image_http_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    s, w, _, new = setup(image_http_api, monkeypatch, flat=True)
    new["state"]["boards"][0].update(fit="contain", color="#ff0000")
    path, current, _ = draft(s, w, new)
    s.request("POST", path + "/background-plans", 409, json={"revision": 1, "model_id": s.openai, "prompt": "test"})
    plan = s.data("POST", path + "/plans", json={"revision": 1})
    command = {"draft_id": current["id"], "revision": 1, "request_id": key(), "plan_digest": plan["plan_digest"]}
    result = s.data("POST", w + "/derivations", 201, json=command)
    for v in result["version_ids"]:
        child = s.data("GET", w + "/versions/" + v)
        VERSION.validate(child)
        assert len(child["output"]["layers"]) == 2
    assert len(s.calls) == 1


@pytest.mark.parametrize("factory", ["openai", "volc"])
def test_one_paid_background_replay_review_and_stale_guard(image_http_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch, factory: str) -> None:
    s, w, _, new = setup(image_http_api, monkeypatch)
    path, row, etag = draft(s, w, new)
    options = {"model_id": getattr(s, factory), "prompt": "test", "revision": 1}
    plan = s.data("POST", path + "/background-plans", json=options)
    assert plan["sent_images"] == 0 and plan["provider_calls"] == plan["billable_image_limit"] == 1 and len(s.calls) == 2
    if factory == "volc":
        assert plan["estimated_cost_cny"] == 0.13
    run = {**options, "request_id": key(), "max_calls": 1, "plan_id": plan["plan_id"], "plan_digest": plan["plan_digest"], "confirm_unpriced": True}
    url = path + "/background-runs"
    s.request("POST", url, 422, json={**run, "max_calls": 2})
    s.request("POST", url, 409, json={**run, "prompt": "changed"})
    if plan["quote_kind"] != "per_image":
        s.request("POST", url, 409, json={**run, "confirm_unpriced": False})
    later = layout_background.now() + timedelta(minutes=6)
    with monkeypatch.context() as local:
        local.setattr(layout_background, "now", lambda: later)
        assert s.request("POST", url, 409, json=run).json()["detail"] == "plan_expired"
    assert len(s.calls) == 2
    job = s.data("POST", url, 202, json=run)
    assert job == s.data("POST", url, 202, json=run)
    s.request("POST", url, 409, json={**run, "request_id": key()})
    result = s.wait(BATCH + "/" + job["batch_id"])
    assert result["background_candidate"] and not result["image_ids"] and result["mask_file_id"] is None
    assert len(s.calls) == 3 and len(result["images"]) == 1 and "artwork" not in result
    assert s.data("GET", w)["version_count"] == 2
    assert result["layout_target"] == {"artwork_id": w.split("/")[-1], "version_id": row["base_version_id"], "draft_id": row["id"]}
    assert s.data("GET", BATCH)["items"][0]["layout_target"] == result["layout_target"]
    with monkeypatch.context() as local:
        local.setattr(get_app_config().image_artwork, "layouts", frozenset())
        disabled = s.data("GET", BATCH + "/" + job["batch_id"])
        assert disabled["background_candidate"] and "layout_target" not in disabled
    pending = s.data("POST", path + "/plans", json={"revision": 1})
    assert not pending["can_publish"] and not pending["delivery"]
    s.request("POST", w + "/derivations", 409, json={"request_id": key(), "draft_id": row["id"], "revision": 1, "plan_digest": pending["plan_digest"]})
    assert s.request("POST", ROOT + "/import", 409, json={"batch_id": result["id"], "output_index": 0, "request_id": key()}).json()["detail"] == "candidate_unavailable"
    candidate = s.data("GET", path)["candidate"]
    command = {"candidate_id": candidate["id"], "decision": "accept"}
    state = row["state"]
    state["boards"][0]["focus_x"] = 0.82
    write = s.request("PATCH", path, headers=etag, json={"state": state})
    assert write.json()["data"]["candidate"]["stale"]
    match = {"If-Match": write.headers["ETag"]}
    s.request("POST", path + "/candidate", 412, headers=match, json=command)
    renewed = s.request("POST", path + "/candidate", headers=match, json={**command, "decision": "review"})
    before = s.data("POST", path + "/plans", json={"revision": 3, "candidate_id": candidate["id"]})
    assert not before["can_publish"]
    accepted = s.data("POST", path + "/candidate", headers={"If-Match": renewed.headers["etag"]}, json=command)
    assert accepted["candidate"]["accepted"]
    review = s.data("POST", path + "/plans", json={"revision": 4})
    assert before["boards"] == review["boards"]
    delivered = s.data("POST", w + "/derivations", 201, json={"draft_id": row["id"], "revision": 4, "plan_digest": review["plan_digest"], "request_id": key()})
    assert delivered["background_batch_id"] == result["id"] and len(delivered["version_ids"]) == 2
    assert s.data("POST", path + "/plans", json={"revision": 4})["delivery"] == delivered
    s.data("POST", path + "/candidate", headers={"If-Match": f'"draft-{row["id"]}-4"'}, json={**command, "decision": "discard"})
    unlinked = s.data("GET", BATCH + "/" + job["batch_id"])
    assert unlinked["background_candidate"] and "layout_target" not in unlinked
    assert not s.data("POST", path + "/plans", json={"revision": 5})["delivery"]
    assert len(s.calls) == 3


def test_no_billing_with_invalid_proof_and_no_deletion_while_running(image_http_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio
    from threading import Event

    from core.llm.image_generation import ImageResult, OpenAIImage

    s, w, base, new = setup(image_http_api, monkeypatch)
    valid = deepcopy(new["state"])
    layer = valid["output"]["layers"][1]["layer_id"]
    new["state"]["boards"][0]["positions"] = [{"layer_id": layer, "x": 0, "y": 0, "scale": 1}]
    path, _, match = draft(s, w, new)
    options = {"model_id": s.openai, "prompt": "test", "revision": 1}
    assert s.request("POST", path + "/background-plans", 422, json=options).json()["detail"] == "invalid_geometry"
    with Session(s.env["engine"]) as db:
        assert not db.scalars(sa.select(ImageLayoutDraft).where(ImageLayoutDraft.base_version_id == base)).one().offer
    updated = s.request("PATCH", path, json={"state": valid}, headers=match)
    options["revision"] = 2
    plan = s.data("POST", path + "/background-plans", json=options)
    run = {**options, "request_id": key(), "max_calls": 1, "plan_id": plan["plan_id"], "plan_digest": plan["plan_digest"], "confirm_unpriced": True}
    entered, release = Event(), Event()
    vendor = OpenAIImage.async_generate

    async def hold(driver: OpenAIImage, *args: Any, **kwargs: Any) -> ImageResult:
        entered.set()
        assert await asyncio.to_thread(release.wait, 15)
        return await vendor(driver, *args, **kwargs)

    monkeypatch.setattr(OpenAIImage, "async_generate", hold)
    work = s.wait(w, ready=True)
    job = s.data("POST", path + "/background-runs", 202, json=run)
    try:
        assert entered.wait(5)
        assert s.data("GET", path)["candidate"]["state"] == "running"
        assert s.data("GET", w + "/deletion-impact", params={"version_id": base})["pending_tasks"] == 1
        s.request("DELETE", path, 409, headers={"If-Match": updated.headers["etag"]})
        assert s.request("DELETE", w + "/versions/" + base, 409, headers={"If-Match": f'"artwork-{work["revision"]}"', "Idempotency-Key": key()}).json()["detail"] == "artwork_busy"
        assert len(s.calls) == 2
    finally:
        release.set()
    assert s.wait(BATCH + "/" + job["batch_id"])["state"] == "succeeded"
    assert s.data("GET", w + "/deletion-impact", params={"version_id": base})["pending_tasks"] == 0
    assert len(s.calls) == 3


def test_draft_migration_is_additive_repeatable_and_non_destructive(bootstrapped_engine: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from alembic.script import ScriptDirectory

    from tests.support.database import _alembic_config

    script = ScriptDirectory.from_config(_alembic_config())
    rev = script.get_revision("ea3280bf6217")
    assert rev and rev.down_revision == "da679b141f03"
    schema = "studio_" + key()
    with bootstrapped_engine.begin() as db:
        db.execute(sa.schema.CreateSchema(schema))
        parent = script.get_revision(rev.down_revision).module
        for migration in (parent, rev.module):
            monkeypatch.setattr(migration, "_SCHEMA", schema)
            monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(db)))
            migration.upgrade()
            migration.upgrade()
        assert len(sa.inspect(db).get_table_names(schema=schema)) == 7
        rev.module.downgrade()
        assert len(sa.inspect(db).get_table_names(schema=schema)) == 6
        rev.module.upgrade()
        meta = sa.MetaData(schema=schema)
        draft_table = sa.Table("t_ai_image_layout_draft", meta, autoload_with=db)
        assert set(draft_table.c.keys()) == set(ImageLayoutDraft.__table__.c.keys())
        w, v = key(), key()
        base = {"tenant_id": key(), "owner_id": key()}
        db.execute(meta.tables[f"{schema}.t_ai_image_artwork"].insert().values(**base, id=w, title="", revision=1, state="active", updated_at=sa.func.now()))
        db.execute(
            meta.tables[f"{schema}.t_ai_image_version"]
            .insert()
            .values(**base, id=v, artwork_id=w, operation="generate", state="active", batch_id=key(), output_index=0, output={}, created_at=sa.func.now())
        )
        db.execute(draft_table.insert().values(**base, id=key(), artwork_id=w, base_version_id=v, revision=1, updated_at=sa.func.now(), content={}, offer={}, candidate={}))
        with pytest.raises(RuntimeError, match="drafts exist"):
            rev.module.downgrade()
        assert db.scalar(sa.select(sa.func.count()).select_from(draft_table)) == 1
        db.execute(sa.schema.DropSchema(schema, cascade=True))
