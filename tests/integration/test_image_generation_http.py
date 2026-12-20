"""Real login, provider resolution, SQL, runtime blobs, job dispatch and chat lifetime. Only the vendor is replaced."""

import json
import threading
import time
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
import requests
from PIL import Image
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.orm import Session

from api.db import db_models
from api.db.db_models import Conversation, Dialog, ImageBatch, PlatformImageUsage, TenantModel, TenantModelInstance, TenantModelProvider
from api.db.model_contract import MODEL_TYPE_BITS
from core.llm.image_generation import GeneratedImage, ImageResult, InputImage, OpenAIImage
from tests.support.document_image_http import bootstrapped_engine as bootstrapped_engine
from tests.support.document_image_http import image_http_api as image_http_api
from tests.support.document_image_http import image_http_database as image_http_database
from tests.support.document_image_read_service import _image
from tests.support.document_image_read_service import image_resources as image_resources

pytestmark = pytest.mark.integration


def test_generation_and_masked_chat_with_shared_references(image_http_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    env = image_http_api
    monkeypatch.setattr(db_models, "async_session_factory", async_sessionmaker(env["async_engine"], expire_on_commit=False))
    owner = env["ids"]["owner"]
    provider, instance, model, chat, session = (uuid4().hex for _ in range(5))
    with Session(env["engine"]) as db:
        db.add(TenantModelProvider(id=provider, tenant_id=owner, provider_name="OpenAI"))
        db.flush()
        db.add(TenantModelInstance(id=instance, provider_id=provider, instance_name="test", api_key="test-only-secret", base_url="https://example.invalid/v1"))
        db.flush()
        db.add(TenantModel(id=model, provider_id=provider, instance_id=instance, model_name="gpt-image-2.6-sunburst", model_type=MODEL_TYPE_BITS["image_generation"]))
        db.add(Dialog(id=chat, tenant_id=owner, llm_id="", name="private"))
        db.add(Conversation(id=session, dialog_id=chat, user_id=owner, message=[{"role": "assistant", "content": "hi"}], reference=[]))
        db.commit()

    calls: list[str] = []
    started = threading.Event()
    release = threading.Event()

    async def vendor(self: OpenAIImage, prompt: str, images: list[InputImage] | None = None, **params: Any) -> ImageResult:
        import asyncio

        calls.append(prompt)
        assert self.async_client.max_retries == 0
        if prompt == "kite":
            started.set()
            assert await asyncio.to_thread(release.wait, 20)
            assert not images and params == {"n": 2}
            return ImageResult([GeneratedImage(_image("PNG"), "image/png"), GeneratedImage(_image("JPEG"), "image/jpeg")])
        if prompt == "lost":
            raise TimeoutError("test-only-secret")
        assert images and len(images) == 1 and images[0].data == _image("PNG")
        if prompt == "change":
            assert params["mask"][0] == "mask.png" and params["mask"][2] == "image/png"
            with Image.open(BytesIO(params["mask"][1])) as mask:
                assert mask.size == (3, 3) and mask.getpixel((0, 0))[3] == 0
        return ImageResult([GeneratedImage(_image("PNG"), "image/png")])

    monkeypatch.setattr(OpenAIImage, "async_generate", vendor)
    prefix = "/api/v1/image-generations"

    def http(method: str, url: str, actor: str = "owner", **kwargs: Any) -> requests.Response:
        headers = {"Authorization": "Bearer " + env["tokens"][actor]} if actor else {}
        response = requests.request(method, env["base"] + url, headers=headers, timeout=30, **kwargs)
        assert b"test-only-secret" not in response.content
        return response

    def submit(body: dict[str, Any]) -> dict[str, Any]:
        response = http("POST", prefix, json=body)
        assert response.status_code == 202, response.text
        return response.json()["data"]

    def completed(batch_id: str) -> dict[str, Any]:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            response = http("GET", f"{prefix}/{batch_id}")
            assert response.status_code == 200, response.text
            row = response.json()["data"]
            if row["state"] not in ("queued", "running"):
                return row
            time.sleep(0.1)
        raise AssertionError("Job did not finish")

    assert http("GET", prefix, "").status_code == 401
    assert http("GET", prefix, "api").status_code == 403
    body = {"model_id": model, "request_id": uuid4().hex, "prompt": "kite", "params": {"n": 2}}
    assert http("POST", prefix, "other", json=body).status_code == 404
    assert http("POST", prefix, json={**body, "params": {"extra_headers": {"Authorization": "x"}}}).status_code == 422
    assert http("POST", prefix, json={**body, "params": {"size": "1010x1024"}}).status_code == 422
    with Session(env["engine"]) as db:
        assert db.scalar(select(ImageBatch).where(ImageBatch.request_id == body["request_id"])) is None
    first = submit(body)
    try:
        assert first["state"] == "queued" and started.wait(10)
        assert submit(body)["id"] == first["id"]
        assert http("POST", prefix, json={**body, "prompt": "changed"}).status_code == 409
        assert http("DELETE", prefix + "/" + first["id"]).status_code == 409
        assert http("GET", prefix + "/" + first["id"], "other").status_code == 404
        assert http("DELETE", prefix + "/" + first["id"], "other").status_code == 404
        assert http("GET", prefix, "other").json()["data"]["items"] == []
        usage_url = f"{prefix}/{first['id']}/usage"
        assert http("GET", usage_url, "").status_code == 401
        assert http("GET", usage_url, "api").status_code == 403
        assert http("GET", usage_url, "other").status_code == 404
        pending = http("GET", usage_url)
        assert pending.headers["Cache-Control"] == "private, no-store"
        assert pending.json()["data"] == {"batch_id": first["id"], "requests": 0, "successful": 0, "generated_images": 0, "unknown_costs": 0, "cost_usd": None}
    finally:
        release.set()
    first = completed(first["id"])
    assert first["state"] == "succeeded" and calls == ["kite"]
    assert [item["mime_type"] for item in first["images"]] == ["image/png", "image/jpeg"]
    base, unused = first["images"]
    assert (base["width"], base["height"]) == (3, 3)
    assert (unused["width"], unused["height"]) == (3, 3)
    assert http("GET", base["url"]).content == _image("PNG")
    assert http("GET", base["url"], "other").status_code == 404

    buf = BytesIO()
    mask = Image.new("RGBA", (3, 3), "white")
    mask.putpixel((0, 0), (0, 0, 0, 0))
    mask.save(buf, "PNG")
    uploaded = http("POST", "/api/v1/documents/upload", files={"file": ("mask.png", buf.getvalue(), "image/png")}).json()["data"]
    edit = {"request_id": uuid4().hex, "model_id": model, "prompt": "change", "source": "chat", "chat_id": chat, "session_id": session, "image_ids": [base["id"]], "mask_file_id": uploaded["id"]}
    assert http("POST", prefix, json={**edit, "session_id": uuid4().hex}).status_code == 404
    changed = completed(submit(edit)["id"])
    assert changed["state"] == "succeeded", changed
    edited = changed["images"][0]
    with Session(env["engine"]) as db:
        conversation = db.get(Conversation, session)
        assert conversation and conversation.message and len(conversation.message) == 3
        assert conversation.message[1]["id"] == conversation.message[2]["id"] == edit["request_id"]
        assert edited["url"] in conversation.message[2]["content"]
        assert conversation.message[2]["generated_files"][0]["created_by"] == owner
        assert "width" not in conversation.message[2]["generated_files"][0]
        uses = db.scalars(select(PlatformImageUsage).where(PlatformImageUsage.tenant_id == owner)).all()
        assert {(use.source, use.operation) for use in uses} == {("chat", "mask"), ("studio", "generate")}
        assert all(use.id != use.run_id for use in uses)
    assert http("GET", usage_url).json()["data"] == {"batch_id": first["id"], "requests": 1, "successful": 1, "generated_images": 2, "unknown_costs": 1, "cost_usd": None}
    assert http("GET", f"{prefix}/{changed['id']}/usage").json()["data"]["generated_images"] == 1

    page = http("GET", prefix, params={"limit": 1}).json()["data"]
    assert page["items"][0]["id"] == page["next_cursor"] == changed["id"]
    assert http("GET", prefix, params={"cursor": page["next_cursor"]}).json()["data"]["items"] == [first]
    assert http("DELETE", prefix + "/" + first["id"]).status_code == 200
    assert http("GET", usage_url).status_code == 404
    assert http("POST", prefix, json=body).status_code == 409
    assert http("GET", base["url"]).status_code == 200
    assert http("GET", unused["url"]).status_code == 404
    reused = completed(submit({"request_id": uuid4().hex, "model_id": model, "prompt": "keep", "image_ids": [edited["id"]]})["id"])
    assert reused["state"] == "succeeded"
    saved = completed(submit({**edit, "prompt": "preserve", "request_id": uuid4().hex, "image_ids": [edited["id"]], "mask_file_id": None})["id"])
    assert saved["state"] == "succeeded" and not saved["saved"]
    save_url = prefix + "/" + saved["id"] + "/save"
    assert http("POST", save_url, "other").status_code == 404
    assert http("POST", save_url).json()["data"]["saved"] is True
    assert http("POST", save_url).json()["data"]["id"] == saved["id"]
    deleted = http("DELETE", f"/api/v1/chats/{chat}/sessions", json={"ids": [session]})
    assert deleted.status_code == 200 and deleted.json()["code"] == 0, deleted.text
    assert http("GET", prefix + "/" + changed["id"]).status_code == 404
    assert http("GET", base["url"]).status_code == 404
    assert http("GET", edited["url"]).status_code == 200
    assert http("DELETE", prefix + "/" + reused["id"]).status_code == 200
    detached = http("GET", prefix + "/" + saved["id"]).json()["data"]
    assert detached["session_id"] is detached["chat_id"] is None and detached["saved"]
    assert http("GET", detached["images"][0]["url"]).content == _image("PNG")
    assert http("GET", edited["url"]).status_code == 200
    assert http("DELETE", prefix + "/" + saved["id"]).status_code == 200
    assert http("GET", edited["url"]).status_code == 404
    with Session(env["engine"]) as db:
        erased = db.get(ImageBatch, changed["id"])
        assert erased and erased.state == "removed" and erased.prompt == "" and erased.images == erased.input_ids == [] and erased.mask_file_id is None
    lost = {"request_id": uuid4().hex, "model_id": model, "prompt": "lost"}
    unknown = completed(submit(lost)["id"])
    assert unknown["state"] == "unknown" and submit(lost)["id"] == unknown["id"]
    lost_report = http("GET", f"{prefix}/{unknown['id']}/usage").json()["data"]
    assert lost_report["requests"] == lost_report["unknown_costs"] == 1 and lost_report["successful"] == 0 and lost_report["cost_usd"] is None
    assert calls == ["kite", "change", "keep", "preserve", "lost"]


def test_split_capabilities_dispatch_and_private_layer_readback(image_http_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """One charged split is one gallery entry, even when service responses are not in layer order."""
    from api.db.services import image_usage_service
    from api.model_gateway import price_refresh, pricing
    from common.app_config import ModelGatewayConfig
    from core.llm.image_generation import VolcEngineImage

    # Exercise a real cold refresh through the Web process, without a gateway request or outside network.
    monkeypatch.setattr(pricing, "_installed", pricing.PriceTable({}))
    mirror = tmp_path / "prices.json"
    rates = {"litellm_provider": "volcengine", "input_cost_per_image": 0.007142857, "output_cost_per_image": 0.032857143, "output_cost_per_image_1K": 0.018571429}
    mirror.write_text(json.dumps({**{f"fixture/{i}": {} for i in range(50)}, "volcengine/doubao-seedream-5-5-261028": rates}))
    settings = SimpleNamespace(model_gateway=ModelGatewayConfig(price_map_url=str(mirror), price_map_refresh_hours=1.0))
    monkeypatch.setattr(image_usage_service, "get_app_config", lambda: settings)
    monkeypatch.setattr(price_refresh, "_shared", None)

    env = image_http_api
    monkeypatch.setattr(db_models, "async_session_factory", async_sessionmaker(env["async_engine"], expire_on_commit=False))
    owner = env["ids"]["owner"]
    provider, instance, old, standard, latest = (uuid4().hex for _ in range(5))
    with Session(env["engine"]) as db:
        db.add(TenantModelProvider(id=provider, tenant_id=owner, provider_name="VolcEngine"))
        db.flush()
        db.add(TenantModelInstance(id=instance, provider_id=provider, instance_name="test", api_key="test-only-secret", base_url="https://example.invalid/v1"))
        db.flush()
        for mid, name in [(old, "doubao-seedream-4-0-20260415"), (standard, "doubao-seedream-5-0-pro-260628"), (latest, "doubao-seedream-5-5-261028")]:
            db.add(TenantModel(id=mid, provider_id=provider, instance_id=instance, model_name=name, model_type=MODEL_TYPE_BITS["image_generation"]))
        db.commit()

    def http(method: str, url: str, actor: str = "owner", **kwargs: Any) -> requests.Response:
        response = requests.request(method, env["base"] + url, headers={"Authorization": "Bearer " + env["tokens"][actor]}, timeout=30, **kwargs)
        assert b"test-only-secret" not in response.content and b"private-upstream-field" not in response.content
        return response

    def png(width: int, height: int) -> bytes:
        out = BytesIO()
        Image.new("RGB", (width, height), "green").save(out, format="PNG")
        return out.getvalue()

    def upload(data: bytes) -> str:
        return str(http("POST", "/api/v1/documents/upload", files={"file": ("base.png", data, "image/png")}).json()["data"]["id"])

    prefix = "/api/v1/image-generations"

    def run(body: dict[str, Any]) -> dict[str, Any]:
        response = http("POST", prefix, json=body)
        assert response.status_code == 202
        target = response.json()["data"]["id"]
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            row: dict[str, Any] = http("GET", f"{prefix}/{target}").json()["data"]
            if row["state"] not in ("queued", "running"):
                return row
            time.sleep(0.1)
        raise AssertionError("Job did not finish")

    source = png(768, 512)
    arg = {"layer_decomposition": True, "size": "1K", "layer_decomposition_options": {"max_images": 2, "text_recognition": True}}
    calls = []

    async def vendor(self: VolcEngineImage, prompt: str, images: list[InputImage] | None = None, **params: Any) -> ImageResult:
        calls.append(self.model_name)
        assert not prompt and images and images[0].data == source and params == arg
        return ImageResult(
            [
                GeneratedImage(png(512, 360), "image/png", {"size": "512x360", "z_index": 1, "bounding_box": {"absolute": [36, 80, 292, 260]}, "text_recognition": {"text": "private-upstream-field"}}),
                GeneratedImage(png(1536, 1024), "image/png", {"size": "1536x1024", "z_index": 0}),
            ]
        )

    monkeypatch.setattr(VolcEngineImage, "async_generate", vendor)
    body = {"request_id": uuid4().hex, "model_id": latest, "params": arg, "image_ids": [upload(source)]}
    for model in (old, standard):
        assert http("POST", prefix, json={**body, "model_id": model}).status_code == 422
    assert not http("GET", prefix).json()["data"]["items"]
    small = run({**body, "request_id": uuid4().hex, "image_ids": [upload(png(240, 320))]})
    assert small["state"] == "failed" and small["error_code"] == "invalid_reference"
    opaque = run({**body, "request_id": uuid4().hex, "model_id": standard, "prompt": "alpha", "params": {"background": "transparent", "output_format": "png"}})
    assert opaque["state"] == "failed" and opaque["error_code"] == "invalid_reference" and not calls
    row = run(body)
    assert row["state"] == "succeeded" and run(body) == row
    assert calls == ["doubao-seedream-5-5-261028"]
    part, base = row["images"]
    assert (part["width"], part["height"]) == (512, 360)
    assert part["layer"] == {"z_index": 1, "bounds": [36, 80, 292, 260]}
    assert base["layer"] == {"z_index": 0, "bounds": [0, 0, 1536, 1024]}
    assert http("GET", prefix).json()["data"]["items"][0] == row
    assert http("GET", part["url"], "other").status_code == 404
    assert http("GET", part["url"]).content == png(512, 360)
    report = http("GET", f"{prefix}/{row['id']}/usage").json()["data"]
    assert report["requests"] == 1 and report["generated_images"] == 2
    assert report["cost_usd"] == 0.044285715 and report["unknown_costs"] == 0 and "estimate" not in report
    with Session(env["engine"]) as db:
        saved = db.get(ImageBatch, row["id"])
        assert saved and saved.images == row["images"]
        usage = db.scalars(select(PlatformImageUsage).where(PlatformImageUsage.tenant_id == owner)).all()
        assert [(item.operation, item.input_images, item.generated_images) for item in usage] == [("layers", 1, 2)]
        assert usage[0].price_source == "litellm"


def test_kling_gallery_delivery_and_quota_rejection(image_http_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    import httpx

    from common.image_providers import transport
    from tests.support.registered_model import register_model

    env = image_http_api
    monkeypatch.setattr(db_models, "async_session_factory", async_sessionmaker(env["async_engine"], expire_on_commit=False))
    with Session(env["engine"]) as db:
        model = register_model(db, tenant_id=env["ids"]["owner"], provider_name="Kling", model_name="kling-image-4.0", model_types=("image_generation",), api_key="synthetic").id
        db.commit()
    url = env["base"] + "/api/v1/image-generations"
    headers = {"Authorization": "Bearer " + env["tokens"]["owner"]}
    delivery = "https://p1-kling.klingai.com/image.png?signature=private"
    requests_sent = []

    async def read(_client: httpx.AsyncClient, request: httpx.Request, _limit: int) -> tuple[int, bytes]:
        requests_sent.append(request.method)
        if str(request.url) == delivery:
            assert "authorization" not in request.headers
            return 200, _image("PNG")
        assert request.url.host == "api-beijing.klingai.com" and request.headers["authorization"] == "Bearer synthetic"
        if request.method == "POST":
            payload = json.loads(request.content)
            assert payload["settings"] == {"n": 1, "resolution": "2k", "result_type": "single"}
            if payload["contents"][0]["text"] == "quota":
                return 429, b'{"code":1102,"message":"private"}'
            return 200, b'{"code":0,"data":{"id":"art","status":"submitted"}}'
        assert request.url.params["task_ids"] == "art"
        return 200, json.dumps({"code": 0, "data": [{"id": "art", "status": "succeeded", "outputs": [{"type": "image", "url": delivery}]}]}).encode()

    monkeypatch.setattr(transport, "_read", read)
    for prompt in ("lake", "quota"):
        body = {"model_id": model, "request_id": uuid4().hex, "prompt": prompt, "params": {"resolution": "2k"}}
        response = requests.post(url, headers=headers, json=body, timeout=10)
        assert response.status_code == 202, response.text
        target = url + "/" + response.json()["data"]["id"]
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            response = requests.get(target, headers=headers, timeout=10)
            assert response.status_code == 200 and "private" not in response.text and "synthetic" not in response.text
            row = response.json()["data"]
            if row["state"] not in ("queued", "running"):
                break
            time.sleep(0.1)
        else:
            pytest.fail("Kling batch did not finish")
        if prompt == "quota":
            assert row["state"] == "failed" and row["error_code"] == "provider_quota" and row["images"] == []
        else:
            assert row["state"] == "succeeded" and len(row["images"]) == 1
            assert requests.get(env["base"] + row["images"][0]["url"], headers=headers, timeout=10).content == _image("PNG")
        assert requests.post(url, headers=headers, json=body, timeout=10).json()["data"]["id"] == row["id"]
    assert requests_sent == ["POST", "GET", "GET", "POST"]
    with Session(env["engine"]) as db:
        attempts = db.scalars(select(PlatformImageUsage).where(PlatformImageUsage.model_id == model)).all()
        assert sorted((item.outcome, item.generated_images, item.cost_usd) for item in attempts) == [("failed", 0, None), ("success", 1, None)]
