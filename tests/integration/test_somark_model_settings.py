"""Instance credentials stay private while each OCR model keeps its own parser options."""

import json
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy.orm import Session

from api.db.db_models import TenantModel, TenantModelInstance
from api.db.services.provider_model_resolution import model_config, model_for_id
from common import settings
from tests.support.provider_instances import create, tenant
from tests.support.provider_instances import http as http
from tests.support.provider_instances import owned_engine as owned_engine
from tests.support.registered_model import register_model

pytestmark = pytest.mark.integration
INSTANCES = "/api/v1/providers/SoMark/instances"
OPTIONS = {
    "somark_enable_table_image": False,
    "somark_enable_image_understanding": False,
    "somark_enable_text_cross_page": True,
    "somark_image_format": "base64",
    "somark_formula_format": "ascii",
    "somark_table_format": "markdown",
    "somark_cs_format": "image",
}


def test_parser_options_are_scoped_to_the_verified_model(http: tuple[Any, ...], monkeypatch: pytest.MonkeyPatch) -> None:
    client, owner, engine, _ = http
    monkeypatch.setattr(settings, "FACTORY_LLM_INFOS", [{"name": "SoMark", "llm": []}])
    first = {"model_name": "reports", "model_types": ["ocr"], "max_tokens": 0, "extra": OPTIONS}
    second = {**first, "model_name": "figures", "extra": {"somark_enable_table_image": True, "somark_image_format": "url"}}
    response = client.post(INSTANCES, json={"instance_name": "office", "api_key": "private-token", "base_url": "https://parser.invalid/v1", "model_ids": [], "custom_models": [first, second]})
    assert response.status_code == 200, response.text
    endpoint = f"{INSTANCES}/office/models"

    def inventory() -> dict[str, Any]:
        result = client.get(endpoint)
        assert result.status_code == 200 and "private-token" not in result.text
        return {item["name"]: item for item in result.json()["data"]["items"]}

    models = inventory()
    assert models["reports"]["extra"] == {**OPTIONS, "is_tools": False, "verify": "success"}
    assert models["figures"]["extra"] == {**second["extra"], "is_tools": False, "verify": "success"}
    identifier = models["reports"]["id"]
    with Session(engine) as reader:
        model, instance, provider = model_for_id(reader, identifier, owner)
        assert instance.api_key == "private-token"
        assert model.extra["somark_enable_table_image"] is False
        private = json.loads(model_config(model, instance, provider, capability="ocr")["api_key"])
        assert private["somark_image_format"] == "base64" and private["somark_api_key"] == "private-token"
        assert private["somark_enable_image_understanding"] is False
    edit = {"model_id": identifier, "extra": {"somark_image_format": "none", "somark_enable_text_cross_page": False}}
    result = client.patch(endpoint + "/reports", json=edit)
    assert result.status_code == 200, result.text
    assert result.json()["data"]["extra"] == {**OPTIONS, **edit["extra"], "is_tools": False, "verify": "unknown"}
    assert inventory()["figures"] == models["figures"]
    payload = {"model_name": "tables", "model_type": ["ocr"], "max_tokens": 0, "extra": OPTIONS}
    added = client.post(endpoint, json=payload)
    assert added.status_code == 200 and added.json()["data"]["extra"]["somark_table_format"] == "markdown"
    assert client.post(endpoint, json=payload).status_code == 409
    updated = client.put(f"{INSTANCES}/office", json={"model_info": [payload, {**payload, "model_name": "reports", "extra": {"somark_formula_format": "mathml"}}], "verify": False})
    assert updated.status_code == 200, updated.text
    assert set(inventory()) == {"tables", "reports"}
    with Session(engine) as reader:
        restored = reader.get(TenantModel, identifier)
        assert restored and restored.extra["somark_formula_format"] == "mathml" and restored.extra["somark_image_format"] == "none"
        assert restored.extra["somark_enable_text_cross_page"] is False
        assert reader.get(TenantModel, models["figures"]["id"]) is None


def test_secret_rotation_preserves_legacy_model_defaults_without_echoing_keys(http: tuple[Any, ...]) -> None:
    client, owner, engine, _ = http
    other = uuid4().hex
    with Session(engine) as db:
        db.add(tenant(other))
        db.flush()
        payload = json.dumps({"api_key": {"somark_api_key": "private-token", "SOMARK_ENABLE_TABLE_IMAGE": "0", "somark_image_format": "base64", "ignored": "private-value"}})
        record = register_model(db, tenant_id=owner, provider_name="SoMark", model_name="legacy", model_types=("ocr",), api_key=payload, base_url="https://parser.invalid")
        foreign = register_model(db, tenant_id=other, provider_name="SoMark", model_name="foreign", model_types=("ocr",), api_key="private-foreign")
        record.extra = {
            **record.extra,
            "verify": "private-unknown",
            "somark_keep_header_footer": True,
            "somark_formula_format": "private-invalid",
            "somark_base_url": "private-address",
            "somark_api_key": "private-default",
        }
        model_id, instance_id, hidden = record.id, record.instance_id, foreign.instance_id
        db.commit()
    assert client.get(f"{INSTANCES}/{hidden}/models").status_code == 404
    path = f"{INSTANCES}/{instance_id}"
    for replacement in (False, True):
        if replacement:
            assert client.put(path, json={"api_key": "private-rotated"}).status_code == 200
        result = client.get(path + "/models")
        assert result.status_code == 200 and "private-" not in result.text
        extra = result.json()["data"]["items"][0]["extra"]
        assert extra["somark_enable_table_image"] is False and extra["somark_image_format"] == "base64" and extra["somark_keep_header_footer"]
        assert extra["verify"] == "unknown"
    with Session(engine) as reader:
        restored = model_config(*model_for_id(reader, model_id, owner), capability="ocr")
        credential = json.loads(restored["api_key"])
        assert credential["somark_api_key"] == "private-rotated"
        assert credential["somark_enable_table_image"] is False
        assert reader.get(TenantModelInstance, instance_id).api_key == "private-rotated"


def test_model_extra_rejects_unknown_values_and_other_providers(http: tuple[Any, ...]) -> None:
    client, owner, engine, _ = http
    create(client)
    path = "/api/v1/providers/OpenAI/instances/first/models"
    listed = client.get(path).json()["data"]["items"][0]
    endpoint = path + "/" + listed["name"]
    row = client.patch(endpoint, json={"extra": {"is_tools": False, "thinking": False}})
    assert row.status_code == 200 and row.json()["data"]["extra"]["thinking"] is False
    with Session(engine) as reader:
        before = dict(reader.get(TenantModel, listed["id"]).extra)
    for extra in [
        OPTIONS,
        {"somark_api_key": "hidden"},
        {"somark_enable_inline_image": "false"},
        {"somark_formula_format": "bad"},
        {"somark_image_format": {"url": True}},
        {"verify": "success"},
        {"thinking": "false"},
    ]:
        assert client.patch(endpoint, json={"extra": extra}).status_code in {400, 422}
    with Session(engine) as reader:
        assert reader.get(TenantModel, listed["id"]).extra == before


def test_somark_probe_rechecks_settings_and_never_reuses_a_rotated_token(http: tuple[Any, ...], monkeypatch: pytest.MonkeyPatch) -> None:
    from api.db.model_contract import ModelRegistration
    from api.db.services import provider_verification

    client, owner, engine, _ = http
    monkeypatch.setattr(settings, "FACTORY_LLM_INFOS", [{"name": "SoMark", "llm": []}])
    with Session(engine) as db:
        current = register_model(db, tenant_id=owner, provider_name="SoMark", model_name="reports", model_types=("ocr",), api_key="private-token", base_url="https://parser.invalid")
        current.extra = {**current.extra, **OPTIONS}
        identifier = current.id
        db.commit()
    path = f"{INSTANCES}/fixture"
    patch = {"model_info": [{"model_name": "reports", "model_type": ["ocr"], "max_tokens": 0, "extra": {"somark_formula_format": "latex"}}]}
    assert client.put(path, json={"base_url": "https://another.invalid"}).status_code == 400
    assert client.put(path, json={"base_url": "https://somark.ai/api/v1", "clear_api_key": True}).status_code == 400
    assert client.put(path, json={"api_key": '{"somark_api_key":"invalid"}'}).status_code == 400
    for endpoint in ("", "https://somark.ai/api/v1", "https://api.somark.cn", "https://parser.invalid?secret=invalid"):
        response = client.post(INSTANCES, json={"instance_name": "bad", "base_url": endpoint, "custom_model": {"model_name": "probe", "model_types": ["ocr"], "max_tokens": 0}})
        assert response.status_code == 400
    probes = []

    async def probe(provider: str, key: str, base_url: str, declaration: ModelRegistration) -> dict[str, Any]:
        assert provider == "SoMark" and base_url == "https://parser.invalid" and key == "private-token"
        probes.append(declaration.extra)
        if len(probes) == 2:
            with Session(engine) as writer:
                model = writer.get_one(TenantModel, identifier)
                model.extra = {**model.extra, "somark_image_format": "url", "verify": "unknown"}
                writer.commit()
        return {"verified": True, "model_name": "reports", "model_type": "ocr"}

    monkeypatch.setattr(provider_verification, "verify_model", probe)
    result = client.put(path, json=patch)
    assert result.status_code == 200, result.text
    assert probes == [{**OPTIONS, "somark_formula_format": "latex"}]
    assert client.put(path, json=patch).status_code == 409
    with Session(engine) as reader:
        stored = reader.get_one(TenantModel, identifier)
        assert stored.extra["somark_image_format"] == "url" and stored.extra["verify"] == "unknown"
        assert reader.get_one(TenantModelInstance, stored.instance_id).api_key == "private-token"
    assert client.put(path, json={"clear_api_key": True, "base_url": "https://another.invalid"}).status_code == 200
    with Session(engine) as reader:
        active = reader.get_one(TenantModelInstance, reader.get_one(TenantModel, identifier).instance_id)
        assert active.api_key == "" and active.base_url == "https://another.invalid"


def test_each_selected_parser_sends_its_own_settings_to_the_private_service(http: tuple[Any, ...], monkeypatch: pytest.MonkeyPatch) -> None:
    import re
    from http.server import BaseHTTPRequestHandler
    from urllib.parse import parse_qs

    from api.db.services import provider_verification
    from tests.support.provider_instances import REAL_VERIFY_MODEL, registered_provider

    requests: list[dict[str, Any]] = []

    class Parser(BaseHTTPRequestHandler):
        def log_message(self, *_args: Any) -> None:
            return

        def do_HEAD(self) -> None:
            assert self.path == "/somark"
            self.send_response(200)
            self.end_headers()

        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers["Content-Length"]))
            assert not self.headers.get("Authorization")
            if self.path == "/somark/parse/async":
                assert b"%PDF" in body
                assert b'name="api_key"\r\n\r\nprivate-parser-key\r\n' in body
                fields = {}
                for key in ("element_formats", "feature_config"):
                    match = re.search(rb'name="' + key.encode() + rb'"\r\n\r\n([^\r\n]+)', body)
                    assert match
                    fields[key] = json.loads(match[1])
                requests.append(fields)
                reply = {"code": 0, "data": {"task_id": "selected"}}
            else:
                assert self.path == "/somark/parse/async_check"
                assert parse_qs(body.decode()) == {"api_key": ["private-parser-key"], "task_id": ["selected"]}
                page = {"page_num": 0, "page_size": {"w": 240, "h": 80}, "blocks": [{"type": "text", "content": "Controlled OCR result", "bbox": [10, 10, 100, 40]}]}
                reply = {"code": 0, "data": {"status": "SUCCESS", "result": {"outputs": {"json": {"pages": [page]}}}}}
            data = json.dumps(reply).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    client, owner, engine, _ = http
    monkeypatch.setattr(provider_verification, "verify_model", REAL_VERIFY_MODEL)
    with registered_provider(Parser, "scoped-somark-wire") as base:
        endpoint = base + "/somark"
        monkeypatch.setenv("SOMARK_BASE_URL", endpoint)
        with Session(engine) as db:
            ids = []
            for name, image, enabled in [("reports", "base64", False), ("figures", "none", True)]:
                model = register_model(db, tenant_id=owner, provider_name="SoMark", model_name=name, model_types=("ocr",), api_key="private-parser-key", base_url=endpoint)
                model.extra = {**model.extra, **OPTIONS, "somark_image_format": image, "somark_enable_table_image": enabled}
                ids.append(model.id)
            db.commit()
        for index, identifier in enumerate(ids):
            reply = client.get(f"{INSTANCES}/fixture/connection", params={"model_id": identifier})
            assert reply.status_code == 200 and "private-parser-key" not in reply.text, reply.text
            assert reply.json()["data"]["verified"]
            assert len(requests) == index + 1
            with Session(engine) as reader:
                assert reader.get_one(TenantModel, identifier).extra["verify"] == "success"
                if index == 0:
                    assert "verify" not in reader.get_one(TenantModel, ids[1]).extra
        assert [r["element_formats"]["image"] for r in requests] == ["base64", "none"]
        assert [r["feature_config"]["enable_table_image"] for r in requests] == [False, True]
        with Session(engine) as db:
            db.get_one(TenantModel, ids[0]).status = "inactive"
            db.commit()
        rejected = client.get(f"{INSTANCES}/fixture/connection", params={"model_id": ids[0]})
        assert rejected.status_code in {400, 404} and len(requests) == 2
