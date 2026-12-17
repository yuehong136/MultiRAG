"""Real login, provider resolution, SQL, runtime blobs, job dispatch and chat lifetime. Only the vendor is replaced."""

import threading
import time
from io import BytesIO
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
    first = submit(body)
    try:
        assert first["state"] == "queued" and started.wait(10)
        assert submit(body)["id"] == first["id"]
        assert http("POST", prefix, json={**body, "prompt": "changed"}).status_code == 409
        assert http("DELETE", prefix + "/" + first["id"]).status_code == 409
        assert http("GET", prefix + "/" + first["id"], "other").status_code == 404
        assert http("DELETE", prefix + "/" + first["id"], "other").status_code == 404
        assert http("GET", prefix, "other").json()["data"]["items"] == []
    finally:
        release.set()
    first = completed(first["id"])
    assert first["state"] == "succeeded" and calls == ["kite"]
    assert [item["mime_type"] for item in first["images"]] == ["image/png", "image/jpeg"]
    base, unused = first["images"]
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
        uses = db.scalars(select(PlatformImageUsage).where(PlatformImageUsage.tenant_id == owner)).all()
        assert {(use.source, use.operation) for use in uses} == {("chat", "mask"), ("studio", "generate")}

    page = http("GET", prefix, params={"limit": 1}).json()["data"]
    assert page["items"][0]["id"] == page["next_cursor"] == changed["id"]
    assert http("GET", prefix, params={"cursor": page["next_cursor"]}).json()["data"]["items"] == [first]
    assert http("DELETE", prefix + "/" + first["id"]).status_code == 200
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
    assert calls == ["kite", "change", "keep", "preserve", "lost"]
