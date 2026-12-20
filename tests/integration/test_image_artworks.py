"""Real HTTP, authorization, ephemeral PostgreSQL and storage. Only the paid transport is substituted."""

import asyncio
import time
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from io import BytesIO
from typing import Any
from uuid import uuid4

import pytest
import requests
from PIL import Image
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.orm import Session

from api.db import db_models
from api.db.db_models import ImageArtworkCommand, ImageBatch, ImageVersion, ImageVersionRef, TenantModel, TenantModelInstance, TenantModelProvider
from api.db.model_contract import MODEL_TYPE_BITS
from api.db.services import artwork_links
from api.db.services.file_service import FileService
from api.media.artwork_pixels import png
from common.app_config import ImageArtworkConfig, get_app_config
from core.llm.image_generation import GeneratedImage, ImageResult, InputImage, OpenAIImage, VolcEngineImage
from tests.support.document_image_http import bootstrapped_engine as bootstrapped_engine
from tests.support.document_image_http import image_http_api as image_http_api
from tests.support.document_image_http import image_http_database as image_http_database
from tests.support.document_image_read_service import image_resources as image_resources
from tests.unit.test_image_artwork_protocol import VERSION

pytestmark = pytest.mark.integration
ROOT = "/image-artworks"
BATCH = "/image-generations"


def key() -> str:
    return uuid4().hex


def _png(width: int, height: int, color: str) -> bytes:
    return png(Image.new("RGBA", (width, height), color))


class Studio:
    def __init__(self, env: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
        self.env = env
        self.owner = env["ids"]["owner"]
        self.calls: list[str] = []
        self.openai, self.volc = key(), key()
        monkeypatch.setattr(db_models, "async_session_factory", async_sessionmaker(env["async_engine"], expire_on_commit=False))
        allowed = frozenset([self.owner, env["ids"]["other"]])
        monkeypatch.setattr(get_app_config(), "image_artwork", ImageArtworkConfig(read=allowed, write=allowed, render=allowed))
        with Session(env["engine"]) as db:
            for provider_name, model, name in (("OpenAI", self.openai, "gpt-image-2.6-sunburst"), ("VolcEngine", self.volc, "doubao-seedream-5-5-261028")):
                provider, instance = key(), key()
                db.add(TenantModelProvider(id=provider, tenant_id=self.owner, provider_name=provider_name))
                db.flush()
                db.add(TenantModelInstance(id=instance, provider_id=provider, instance_name="test", api_key="test-only-secret", base_url="https://example.invalid/v1"))
                db.flush()
                db.add(TenantModel(id=model, provider_id=provider, instance_id=instance, model_name=name, model_type=MODEL_TYPE_BITS["image_generation"]))
            db.commit()

        async def vendor(driver: Any, prompt: str, images: list[InputImage] | None = None, **params: Any) -> ImageResult:
            self.calls.append(driver.model_name)
            if prompt == "timeout":
                raise TimeoutError
            if params.get("layer_decomposition"):
                return ImageResult(
                    [
                        GeneratedImage(
                            _png(512, 360, "red"),
                            "image/png",
                            {"z_index": 1, "bounding_box": {"absolute": [36, 80, 292, 260]}, "text_recognition": {"text": "  FORGE\r\n2026  ", "lines": [{"font": "ignored-raw-style"}]}},
                        ),
                        GeneratedImage(_png(72, 64, "yellow"), "image/png", {"z_index": 2, "bounding_box": {"absolute": [160, 80, 232, 144]}}),
                        GeneratedImage(_png(768, 512, "blue"), "image/png", {"z_index": 0}),
                    ]
                )
            return ImageResult([GeneratedImage(_png(768, 512, color), "image/png") for color in ["green", "yellow"][: params.get("n", 1)]])

        monkeypatch.setattr(OpenAIImage, "async_generate", vendor)
        monkeypatch.setattr(VolcEngineImage, "async_generate", vendor)

    def request(self, method: str, path: str, expected: int = 200, actor: str = "owner", **args: Any) -> requests.Response:
        headers = {"Authorization": "Bearer " + self.env["tokens"][actor], **args.pop("headers", {})}
        response = requests.request(method, self.env["base"] + "/api/v1" + path, headers=headers, timeout=30, **args)
        assert response.status_code == expected, (response.status_code, response.text[:250])
        if path.startswith(ROOT):
            assert "no-store" in response.headers["cache-control"]
        return response

    def data(self, method: str, path: str, expected: int = 200, **args: Any) -> dict[str, Any]:
        data: dict[str, Any] = self.request(method, path, expected, **args).json()["data"]
        return data

    def wait(self, path: str, *, ready: bool = False) -> dict[str, Any]:
        for _ in range(120):
            row = self.data("GET", path)
            if (row["state"] not in {"queued", "running"}) if not ready else (row["versions"]["items"] and all(v["thumbnail_file_id"] for v in row["versions"]["items"])):
                return row
            time.sleep(0.08)
        raise AssertionError("Image timeout")

    def payload(self, *, work: str | None = None, inputs: list[dict[str, Any]] | None = None, operation: str = "generate", n: int = 1) -> dict[str, Any]:
        inputs = inputs or []
        split = operation == "split"
        params = {"layer_decomposition": True, "size": "1K", "layer_decomposition_options": {"max_images": 3, "text_recognition": True}} if split else {"n": n}
        return {
            "request_id": key(),
            "model_id": self.volc if split else self.openai,
            "prompt": "" if split else "test",
            "params": params,
            "image_ids": [i["file_id"] for i in inputs],
            "artwork_context": {"schema_version": 1, "operation": operation, "artwork_id": work, "parent_version_id": inputs[0]["version_id"] if operation != "generate" else None, "inputs": inputs},
        }

    def generate(self, body: dict[str, Any]) -> dict[str, Any]:
        ticket = self.data("POST", BATCH, 202, json=body)
        row = self.wait(BATCH + "/" + ticket["id"])
        assert row["state"] == "succeeded", row["error_code"]
        return row

    def image(self, file: str, status: int = 200, actor: str = "owner") -> bytes:
        return self.request("GET", f"/documents/runtime/{file}/image", status, actor).content


def _input(row: dict[str, Any], index: int = 0, role: str = "base") -> dict[str, Any]:
    return {"version_id": row["artwork"]["version_ids"][index], "file_id": row["images"][index]["id"], "role": role}


def test_branching_conditions_and_compatibility(image_http_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    s = Studio(image_http_api, monkeypatch)
    assert s.data("GET", ROOT + "/capabilities")["compose"]
    s.request("GET", ROOT + "/capabilities", 403, "api")
    raw = s.request("POST", ROOT + "/search", 422, json={"text": False, "unexpected": "private-value"})
    assert b"private-value" not in raw.content and b"unexpected" not in raw.content
    s.request("POST", ROOT + "/search", 413, data=b"a" * 262145, headers={"Content-Type": "application/json"})
    body = s.payload(n=2)
    row = s.generate(body)
    w = row["artwork"]["id"]
    a, b = row["artwork"]["version_ids"]
    work = ROOT + "/" + w
    one = s.wait(work, ready=True)
    assert one["revision"] == 1 and one["version_count"] == 2 and not one["primary_version_id"]
    cover = next(item for item in one["versions"]["items"] if item["id"] == one["cover_version_id"])
    assert one["thumbnail_file_id"] == cover["thumbnail_file_id"] and one["cover_file_id"] == cover["file_id"]
    assert row == s.data("POST", BATCH, 202, json=body)
    assert s.data("GET", BATCH)["items"][0]["artwork"] == row["artwork"]
    s.request("GET", work, 404, "other")
    s.image(one["thumbnail_file_id"], 404, "other")
    s.request("POST", BATCH, 409, json={**body, "prompt": "changed"})
    edit = s.payload(work=w, inputs=[_input(row, 1), _input(row, 0, "reference")], operation="edit")
    wrong = deepcopy(edit)
    wrong["artwork_context"]["inputs"][0]["file_id"] = row["images"][0]["id"]
    wrong["image_ids"] = wrong["image_ids"][:1]
    wrong["artwork_context"]["inputs"] = wrong["artwork_context"]["inputs"][:1]
    wrong["image_ids"][0] = row["images"][0]["id"]
    s.request("POST", BATCH, 422, json=wrong)
    c = s.generate(edit)
    d = s.generate(s.payload(work=w, inputs=[_input(row, 1)], operation="edit"))
    s.request(
        "POST",
        BATCH,
        409,
        json={**edit, "artwork_context": {**edit["artwork_context"], "operation": "generate", "parent_version_id": None, "inputs": [_input(row, 1, "reference"), _input(row, 0, "reference")]}},
    )
    assert len(s.calls) == 3
    child_id = c["artwork"]["version_ids"][0]
    version = work + "/versions/"
    child = s.data("GET", version + child_id)
    VERSION.validate(child)
    assert child["inputs"][1]["version_id"] == a and child["parent_version_id"] == b
    first = s.data("GET", work + "/versions", params={"parent_version_id": b, "limit": 1})
    assert first["items"][0]["id"] == d["artwork"]["version_ids"][0]
    assert s.data("GET", work + "/versions", params={"parent_version_id": b, "limit": 1, "cursor": first["next_cursor"]})["items"][0]["id"] == child_id
    s.request("GET", work + "/versions", 422, params={"parent_version_id": a, "limit": 1, "cursor": first["next_cursor"]})
    fav = version + b + "/favorite"
    assert s.data("PUT", fav, json={"favorite": True}) == s.data("PUT", fav, json={"favorite": True})
    assert not s.data("POST", ROOT + "/search", json={"favorite": False})["items"]
    current = s.request("GET", work)
    pin = {"request_id": key(), "title": "Alpha %", "primary_version_id": child_id}
    s.request("PATCH", work, 428, json=pin)
    s.request("PATCH", work, 412, json=pin, headers={"If-Match": '"artwork-1"'})
    header = {"If-Match": current.headers["ETag"]}
    updated = s.data("PATCH", work, json=pin, headers=header)
    assert updated == s.data("PATCH", work, json=pin, headers=header)
    assert updated["primary_version_id"] == child_id and updated["revision"] == 5
    s.request("POST", BATCH, 409, json={**body, "request_id": pin["request_id"]})
    search = s.data("POST", ROOT + "/search", json={"text": "%", "favorite": True, "source": "studio", "model_id": s.openai, "from": "2020-01-01T00:00:00Z"})
    assert [item["id"] for item in search["items"]] == [w] and "prompt" not in search["items"][0]
    s.request("DELETE", version + child_id, 409, headers={"If-Match": '"artwork-5"', "Idempotency-Key": key()})
    assert s.data("GET", work + "/deletion-impact", params={"version_id": b})["children"] == 2
    delete = {"If-Match": '"artwork-5"', "Idempotency-Key": key()}
    result = s.data("DELETE", version + b, headers=delete)
    assert result["retained_file_count"] >= 1 and result == s.data("DELETE", version + b, headers=delete)
    s.request("POST", BATCH, 409, json=body)
    s.request("GET", version + b, 404)
    assert s.data("GET", BATCH + "/" + row["id"])["artwork"] == {"id": w, "link_state": "ready", "version_ids": [a, None], "removed_indexes": [1]}
    s.request("POST", ROOT + "/import", 409, json={"request_id": key(), "batch_id": row["id"], "output_index": 1})
    assert s.data("GET", work)["versions"]["items"][0]["parent_removed"]
    assert s.data("GET", version + child_id) == child
    s.request("DELETE", BATCH + "/" + row["id"])
    s.image(row["images"][0]["id"])
    s.image(row["images"][1]["id"])
    assert len(s.calls) == 3


def test_layer_branches_renders_and_safe_removal(image_http_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    s = Studio(image_http_api, monkeypatch)
    row = s.generate(s.payload())
    artwork = row["artwork"]["id"]
    split = s.generate(s.payload(work=artwork, inputs=[_input(row)], operation="split"))
    assert len(split["images"]) == 3 and len(split["artwork"]["version_ids"]) == 1
    parent = split["artwork"]["version_ids"][0]
    work = ROOT + "/" + artwork
    versions = work + "/versions"
    root = s.data("GET", versions + "/" + parent)
    VERSION.validate(root)
    assert root["output"]["kind"] == "layers"
    layers = root["output"]["layers"]
    suggestion = versions + "/" + parent + "/layers/" + layers[1]["layer_id"] + "/text-suggestion"
    assert "FORGE" not in str(split) + str(root) + str(s.data("GET", work))
    assert s.data("GET", suggestion) == {"text": "FORGE\n2026"}
    s.request("GET", suggestion, 404, "other")
    s.request("GET", suggestion.replace(layers[1]["layer_id"], layers[0]["layer_id"]), 404)
    assert s.data("GET", suggestion.replace(layers[1]["layer_id"], layers[2]["layer_id"])) == {"text": None}
    with Session(s.env["engine"]) as db:
        result = db.scalar(select(ImageArtworkCommand.result).where(ImageArtworkCommand.batch_id == split["id"]))
        assert result and "ignored-raw-style" not in str(result)
    preview = versions + "/" + parent + "/layers/" + layers[1]["layer_id"] + "/preview"
    raw = s.request("POST", preview, json={})
    assert raw.headers["content-type"] == "image/png" and raw.headers["x-content-type-options"] == "nosniff"
    with Image.open(BytesIO(raw.content)) as source:
        assert source.size == (512, 360) and source.getpixel((0, 0)) == (255, 0, 0, 255)
    s.request("POST", preview, 404, actor="other", json={})
    s.request("POST", preview, 422, json={"source_file_id": key()})
    text = {"value": "Test", "font_key": "unknown", "size_px": 24, "line_height_px": 32, "color": "#bb4411", "align": "center"}
    assert s.request("POST", preview, 422, json={"text": text}).json()["detail"] == "font_unavailable"
    s.request("POST", preview.replace(layers[1]["layer_id"], layers[0]["layer_id"]), 404, json={"text": text})
    faces = s.data("GET", ROOT + "/capabilities")["fonts"]
    if faces:
        text["font_key"] = faces[0]["key"]
        result = s.request("POST", preview, json={"text": text})
        with Image.open(BytesIO(result.content)) as caption:
            assert caption.size == (256, 180) and caption.getbbox() and caption.getpixel((0, 0)) == (0, 0, 0, 0)
        s.request("POST", preview, 422, json={"text": {**text, "line_height_px": 181}})
    assert len(s.calls) == 2 and s.data("GET", versions + "/" + parent) == root
    body = {"request_id": key(), "parent_version_id": parent, "operation": "compose", "output": deepcopy(root["output"])}
    body["output"]["layers"][1]["transform"]["dx"] = 120
    body["output"]["layers"][1]["z_index"] = 2
    body["output"]["layers"][2]["z_index"] = 1
    bad = deepcopy(body)
    bad["output"]["layers"][1]["source_file_id"] = key()
    assert s.request("POST", versions, 422, json=bad).json()["detail"] == "immutable_layer_source"
    s.request("POST", versions, 404, actor="other", json=body)
    pin = {"request_id": key(), "primary_version_id": parent}
    s.request("PATCH", work, 409, json=pin, headers={"If-Match": '"artwork-2"'})
    with ThreadPoolExecutor(2) as pool:
        children = list(pool.map(lambda command: s.data("POST", versions, 201, json=command), [body, {**body, "request_id": key()}]))
    assert children[0]["version_id"] != children[1]["version_id"]
    assert s.data("POST", versions, 201, json=body) == children[0]
    assert s.data("GET", versions + "/" + parent) == root
    s.request("POST", versions, 409, json={**body, "output": root["output"]})
    child = children[0]
    VERSION.validate(child)
    assert child["operation"] == "compose" and child["batch_id"] is None
    assert [i["layer_id"] for i in child["output"]["layers"]] == [i["layer_id"] for i in layers]
    assert [i["z_index"] for i in s.data("GET", versions + "/" + child["version_id"])["output"]["layers"]] == [0, 2, 1]
    tree = s.wait(work, ready=True)
    assert tree["revision"] == 4 and tree["version_count"] == 4
    target = versions + "/" + child["version_id"]
    assert s.data("GET", suggestion.replace(parent, child["version_id"])) == {"text": "FORGE\n2026"}
    thumb = next(i["thumbnail_file_id"] for i in tree["versions"]["items"] if i["id"] == child["version_id"])
    assert Image.open(BytesIO(s.image(thumb))).size == (480, 320)
    spec = {"request_id": key(), "purpose": "export", "format": "png"}
    job = s.data("POST", target + "/renders", 202, json=spec)
    job_url = work + "/renders/" + job["id"]
    s.request("GET", job_url, 404, "other")
    done = s.wait(job_url)
    assert done["state"] == "ready"
    image = Image.open(BytesIO(s.image(done["file_id"])))
    assert image.size == (768, 512) and image.getpixel((45, 90)) == (0, 0, 255, 255) and image.getpixel((165, 90)) == (255, 0, 0, 255)
    assert s.data("POST", target + "/renders", json=spec) == s.data("POST", target + "/renders", json={**spec, "request_id": key()}) == done
    s.request("POST", target + "/renders", 409, json={**spec, "purpose": "video_frame"})
    frame = s.data("POST", target + "/renders", 202, json={**spec, "request_id": key(), "purpose": "video_frame"})
    frame_id = s.wait(work + "/renders/" + frame["id"])["file_id"]
    assert frame_id != done["file_id"] and s.image(frame_id) == s.image(done["file_id"])
    new = s.data("PATCH", work, json={"request_id": key(), "primary_version_id": child["version_id"]}, headers={"If-Match": '"artwork-4"'})
    assert new["cover_file_id"] == done["file_id"] and new["revision"] == 5
    s.request("POST", BATCH, 422, json=s.payload(work=artwork, inputs=[{"file_id": thumb, "version_id": child["version_id"], "role": "base"}], operation="edit"))
    assert len(s.calls) == 2
    s.request("DELETE", BATCH + "/" + split["id"])
    assert s.data("GET", suggestion) == {"text": None}
    with Session(s.env["engine"]) as db:
        result = db.scalar(select(ImageArtworkCommand.result).where(ImageArtworkCommand.batch_id == split["id"]))
        assert result and "suggestions" not in result
    for item in split["images"]:
        s.image(item["id"])
    s.request("DELETE", work, 409, headers={"If-Match": '"artwork-5"', "Idempotency-Key": key()})
    s.data("PATCH", work, json={"request_id": key(), "primary_version_id": None}, headers={"If-Match": '"artwork-5"'})
    original = FileService.remove_runtime_uploads

    def broken(owner_id: str, files: list[str]) -> None:
        raise RuntimeError("transport unavailable")

    monkeypatch.setattr(FileService, "remove_runtime_uploads", broken)
    delete_id = key()
    deleted = s.data("DELETE", work, headers={"If-Match": '"artwork-6"', "Idempotency-Key": delete_id})
    assert deleted["removed"]
    s.request("GET", work, 404)
    s.request("GET", target, 404)
    s.request("GET", suggestion, 404)
    s.request("GET", job_url, 404)
    s.image(thumb, 404)
    # Failed object deletion must not keep retired renders readable or usable.
    s.image(done["file_id"], 404)
    s.image(frame_id, 404)
    s.request("POST", BATCH, 422, json=s.payload(inputs=[{"file_id": done["file_id"], "role": "base", "version_id": None}], operation="edit"))
    with Session(s.env["engine"]) as db:
        cmd = db.scalar(select(ImageArtworkCommand).where(ImageArtworkCommand.request_id == delete_id))
        assert cmd and cmd.state == "cleanup"
        assert not db.scalar(select(func.count()).select_from(ImageVersionRef).where(ImageVersionRef.owner_id == s.owner))
        assert all(not version.output for version in db.scalars(select(ImageVersion).where(ImageVersion.artwork_id == artwork)))
    monkeypatch.setattr(FileService, "remove_runtime_uploads", original)
    from api.db.services.artwork_deletion import cleanup
    from api.db.services.artwork_store import Owner

    asyncio.run(cleanup(Owner(s.owner, s.owner), cmd.id))
    with Session(s.env["engine"]) as db:
        assert db.scalar(select(ImageArtworkCommand.state).where(ImageArtworkCommand.id == cmd.id)) == "ready"
    s.image(done["file_id"], 404)
    s.image(frame_id, 404)
    s.image(row["images"][0]["id"])
    assert len(s.calls) == 2


def test_repair_no_recharge_import_cursor_and_flags(image_http_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    s = Studio(image_http_api, monkeypatch)
    original = artwork_links._associate

    async def fail(*args: Any, **kwargs: Any) -> None:
        await original(*args, **kwargs)
        raise RuntimeError("temporary storage failure")

    monkeypatch.setattr(artwork_links, "_associate", fail)
    body = s.payload()
    batch = s.generate(body)
    assert batch["artwork"]["link_state"] == "pending"
    s.request("DELETE", BATCH + "/" + batch["id"], 409)
    assert s.data("POST", BATCH, 202, json=body) == batch
    monkeypatch.setattr(artwork_links, "_associate", original)
    for _ in range(2):
        asyncio.run(artwork_links.repair_link(s.owner, s.owner, batch["id"]))
    after = s.data("GET", BATCH + "/" + batch["id"])
    assert len(s.calls) == 1 and after["artwork"]["link_state"] == "ready" and len(after["artwork"]["version_ids"]) == 1
    legacy = s.payload(n=2)
    del legacy["artwork_context"]
    old = s.generate(legacy)
    assert "artwork" not in old
    imp = {"request_id": key(), "batch_id": old["id"], "output_index": 0}
    with Session(s.env["engine"]) as db:
        stored = db.get(ImageBatch, old["id"])
        assert stored
        stored.saved = False
        db.commit()
        s.request("POST", ROOT + "/import", 409, json=imp)
    s.request("POST", BATCH + "/" + old["id"] + "/save")
    a = s.data("POST", ROOT + "/import", json=imp)
    assert s.data("GET", BATCH + "/" + old["id"])["artwork"]["version_ids"] == [a["version_id"], None]
    assert a == s.data("POST", ROOT + "/import", json=imp) == s.data("POST", ROOT + "/import", json={**imp, "request_id": key()})
    b = s.data("POST", ROOT + "/import", json={**imp, "request_id": key(), "output_index": 1})
    assert a["artwork_id"] == b["artwork_id"] and a["version_id"] != b["version_id"]
    assert s.data("GET", BATCH + "/" + old["id"])["artwork"]["version_ids"] == [a["version_id"], b["version_id"]]
    wrong = s.payload(work=a["artwork_id"], inputs=[_input(after)], operation="edit")
    s.request("POST", BATCH, 404, json=wrong)
    first = s.data("POST", ROOT + "/search", json={"limit": 1})
    more = {"limit": 1, "cursor": first["next_cursor"]}
    assert s.data("POST", ROOT + "/search", json=more)["items"][0]["id"] != first["items"][0]["id"]
    s.request("POST", ROOT + "/search", 422, json={**more, "text": "changed"})
    s.request("POST", ROOT + "/search", 422, actor="other", json=more)
    lost = {**s.payload(), "prompt": "timeout"}
    unknown = s.wait(BATCH + "/" + s.data("POST", BATCH, 202, json=lost)["id"])
    assert unknown["state"] == "unknown" and s.data("POST", BATCH, 202, json=lost)["state"] == "unknown"
    monkeypatch.setattr(get_app_config().image_artwork, "write", frozenset())
    assert not s.data("GET", ROOT + "/capabilities")["compose"]
    s.request("POST", BATCH, 403, json=s.payload())
    assert s.data("GET", ROOT + "/" + a["artwork_id"])["version_count"] == 2
    monkeypatch.setattr(get_app_config().image_artwork, "read", frozenset())
    s.request("POST", ROOT + "/search", 404, json={})
    assert "artwork" not in s.data("GET", BATCH + "/" + after["id"])
    assert len(s.calls) == 3


def test_additive_revision_empty_and_busy(bootstrapped_engine: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    import sqlalchemy as sa
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from alembic.script import ScriptDirectory

    from tests.support.database import _alembic_config

    rev = ScriptDirectory.from_config(_alembic_config()).get_revision("da679b141f03")
    assert rev and rev.down_revision == "fa7298cbe416"
    schema = "studio_" + key()
    migration = rev.module
    with bootstrapped_engine.begin() as db:
        db.execute(sa.schema.CreateSchema(schema))
        monkeypatch.setattr(migration, "_SCHEMA", schema)
        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(db)))
        migration.upgrade()
        migration.upgrade()
        tables = sa.inspect(db).get_table_names(schema=schema)
        assert len(tables) == 6
        for name in tables:
            model = db_models.Base.metadata.tables["usr_ai." + name]
            assert {index.name for index in model.indexes} == {index["name"] for index in sa.inspect(db).get_indexes(name, schema=schema) if "duplicates_constraint" not in index}
            assert {column.name for column in model.columns} == {column["name"] for column in sa.inspect(db).get_columns(name, schema=schema)}
        work = sa.Table("t_ai_image_artwork", sa.MetaData(schema=schema), autoload_with=db)
        db.execute(work.insert().values(id=key(), tenant_id=key(), owner_id=key(), title=" ", state="pending", revision=1, updated_at=sa.func.now()))
        with pytest.raises(RuntimeError, match="retention"):
            migration.downgrade()
        assert db.scalar(sa.select(sa.func.count()).select_from(work)) == 1
        db.execute(work.delete())
        migration.downgrade()
        assert not sa.inspect(db).get_table_names(schema=schema)
        db.execute(sa.schema.DropSchema(schema))
