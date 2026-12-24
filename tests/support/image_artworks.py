"""Image artwork owners over real HTTP, scratch PostgreSQL and storage; only the paid transport is substituted."""

import time
from typing import Any
from uuid import uuid4

import pytest
import requests
from PIL import Image
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.orm import Session

from api.db import db_models
from api.db.db_models import TenantModel, TenantModelInstance, TenantModelProvider
from api.db.model_contract import MODEL_TYPE_BITS
from api.media.artwork_pixels import png
from api.media.layout_protocol import SIZES
from common.app_config import ImageArtworkConfig, get_app_config
from core.llm.image_generation import GeneratedImage, ImageResult, InputImage, OpenAIImage, VolcEngineImage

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


def image_input(row: dict[str, Any], index: int = 0, role: str = "base") -> dict[str, Any]:
    return {"version_id": row["artwork"]["version_ids"][index], "file_id": row["images"][index]["id"], "role": role}


def setup(env: dict[str, Any], patch: pytest.MonkeyPatch, *, flat: bool = False) -> tuple[Studio, str, str, dict[str, Any]]:
    studio = Studio(env, patch)
    access = get_app_config().image_artwork
    initial = studio.generate(studio.payload())
    artwork = initial["artwork"]["id"]
    work = ROOT + "/" + artwork
    source = initial if flat else studio.generate(studio.payload(work=artwork, inputs=[image_input(initial)], operation="split"))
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


def start_template(env: dict[str, Any], patch: pytest.MonkeyPatch, *, flat: bool = False) -> tuple[Studio, str, str, dict[str, Any], dict[str, Any]]:
    s, w, base, new = setup(env, patch, flat=flat)
    assert not s.data("GET", ROOT + "/capabilities")["templates"]
    s.request("GET", w + "/templates", 403)
    access = get_app_config().image_artwork
    patch.setattr(access, "templates", access.read)
    caps = s.data("GET", ROOT + "/capabilities")
    assert caps["templates"]
    path, row, etag = draft(s, w, new)
    caption = {"value": "07.21", "size_px": 44, "line_height_px": 66, "align": "center", "color": "#222222", "font_key": caps["fonts"][0]["key"]}
    args = {
        "draft_id": row["id"],
        "revision": 1,
        "request_id": key(),
        "name": "Deck",
        "protected_ids": [] if flat else [row["state"]["output"]["layers"][1]["layer_id"]],
        "fields": [{"role": "headline", "caption": {**caption, "value": "Title"}}, {"role": "date", "caption": caption}],
    }
    return s, w, base, args, etag


def create_series(env: dict[str, Any], patch: pytest.MonkeyPatch, *, flat: bool = False) -> tuple[Studio, str, str, dict[str, Any]]:
    s, w, _, args, _ = start_template(env, patch, flat=flat)
    saved = s.data("POST", w + "/templates", 201, json=args)
    s.request("GET", w + "/series", 403)
    cfg = get_app_config().image_artwork
    patch.setattr(cfg, "series", cfg.read)
    s.request("GET", w + "/project-assets", 403)
    patch.setattr(cfg, "project_assets", cfg.read)
    cmd = {"template_id": saved["id"], "request_id": key()}
    first = s.request("POST", w + "/series", 201, json=cmd)
    assert first.headers["etag"] == '"series-1"'
    sheet = first.json()["data"]
    assert s.data("POST", w + "/series", 201, json=cmd) == sheet
    assert len(s.data("GET", w + "/series")["items"]) == 1
    assert len(sheet["sheet"]["rows"]) == 2 and sheet["revision"] == 1
    return s, w, w + "/series/" + sheet["id"], sheet


def match(revision: int) -> dict[str, str]:
    return {"If-Match": f'"series-{revision}"'}
