"""Owner-visible connection options are distinct from the provider credential."""

import json
from typing import Any
from urllib.parse import quote
from uuid import uuid4

import pytest
from sqlalchemy.orm import Session

from api.db.db_models import TenantModelInstance
from tests.support.provider_instances import http as http
from tests.support.provider_instances import owned_engine as owned_engine
from tests.support.provider_instances import tenant
from tests.support.registered_model import register_model

pytestmark = pytest.mark.integration


def test_connection_settings_are_allowlisted_per_provider_and_owner(http: tuple[Any, ...]) -> None:
    client, owner, engine, _module = http
    cases: list[tuple[str, dict[str, Any], dict[str, Any]]] = [
        ("Google Cloud", {"google_project_id": "private-project", "google_service_account_key": "private-identity", "google_region": "us"}, {"has_project": True}),
        ("Tencent Cloud", {"TencentCloud_sid": "private-id", "TencentCloud_sk": "private-secret"}, {"has_secret_id": True}),
        ("BaiduYiyan", {"yiyan_ak": "private-id", "yiyan_sk": "private-secret"}, {"has_access_id": True}),
        (
            "XunFei Spark",
            {"spark_app_id": "app", "spark_api_key": "private-key", "spark_api_secret": "private-secret", "spark_api_password": "private-password"},
            {"spark_app_id": "app", "has_speech_credentials": True},
        ),
        ("Fish Audio", {"fish_audio_refid": "voice", "fish_audio_ak": "private-ak"}, {"fish_audio_refid": "voice"}),
        (
            "MinerU",
            {
                "api_key": {
                    "mineru_backend": "pipeline",
                    "mineru_apiserver": "https://example.invalid",
                    "mineru_output_dir": "output",
                    "mineru_delete_output": "0",
                    "mineru_server_url": "https://private-secret@example.invalid",
                }
            },
            {"mineru_backend": "pipeline", "mineru_apiserver": "https://example.invalid", "mineru_output_dir": "output", "mineru_delete_output": False},
        ),
        (
            "PaddleOCR",
            {"paddleocr_algorithm": "PP-OCRv6", "paddleocr_base_url": "https://example.invalid", "paddleocr_api_url": "https://example.invalid/ocr", "paddleocr_access_token": "private-token"},
            {"paddleocr_algorithm": "PP-OCRv6", "paddleocr_base_url": "https://example.invalid", "paddleocr_api_url": "https://example.invalid/ocr", "has_token": True},
        ),
        (
            "OpenDataLoader",
            {"OPENDATALOADER_APISERVER": "https://example.invalid", "OPENDATALOADER_API_KEY": "private-token", "OPENDATALOADER_TIMEOUT": 80},
            {"opendataloader_apiserver": "https://example.invalid", "opendataloader_timeout": "80", "has_token": True},
        ),
        ("Azure-OpenAI", {"api_key": "private-key", "api_version": "2025-01-01"}, {"api_version": "2025-01-01"}),
        ("MiniMax", {"api_key": "private-key", "group_id": "team"}, {"group_id": "team"}),
        ("OpenRouter", {"api_key": "private-key", "provider_order": ["A", "B"]}, {"provider_order": "A,B"}),
        ("OpenAI", {"api_key": "private-key", "group_id": "private-group", "fish_audio_refid": "private-other"}, {}),
    ]
    other = uuid4().hex
    pairs = []
    with Session(engine) as db:
        db.add(tenant(other))
        db.flush()
        for provider, envelope, fields in cases:
            encoded = json.dumps(envelope if provider == "OpenRouter" else {**envelope, "unexpected_field": "private-ignored"})
            own = register_model(db, tenant_id=owner, provider_name=provider, model_name="one", api_key=encoded)
            hidden = register_model(db, tenant_id=other, provider_name=provider, model_name="other", api_key=encoded)
            pairs.append((provider, own.instance_id, hidden.instance_id, encoded, fields))
        db.commit()

    for provider, identifier, foreign, stored, expected in pairs:
        path = f"/api/v1/providers/{quote(provider)}/instances"
        assert client.get(f"{path}/{foreign}").status_code == 404
        listing = client.get(path)
        assert listing.status_code == 200 and listing.json()["data"]["total"] == 1
        detail = client.get(f"{path}/{identifier}")
        assert detail.status_code == 200
        for item in (listing.json()["data"]["items"][0], detail.json()["data"]):
            assert item["id"] == identifier and item["has_api_key"]
            assert item.get("provider_settings", {}) == expected
            assert "api_key" not in item and "private-" not in json.dumps(item)
            if provider == "Google Cloud":
                assert item["region"] == "us"
        renamed = client.put(f"{path}/{identifier}", json={"instance_name": "renamed"})
        assert renamed.status_code == 200 and "private-" not in renamed.text
        with Session(engine) as fresh:
            record = fresh.get(TenantModelInstance, identifier)
            assert record is not None and record.api_key == stored and record.instance_name == "renamed"


def test_malformed_settings_do_not_echo_and_replacing_a_credential_round_trips(http: tuple[Any, ...]) -> None:
    client, owner, engine, _module = http
    invalid = [
        "",
        "private-key",
        "{",
        "[]",
        "null",
        '{"api_key":"private-token"}',
        '{"paddleocr_api_url":"https://example.invalid?q=private-secret"}',
        '{"paddleocr_api_url":"https://example.invalid#private-secret"}',
        '{"paddleocr_algorithm":{"secret":"private-value"}}',
    ]
    path = "/api/v1/providers/PaddleOCR/instances"
    with Session(engine) as db:
        for index, key in enumerate(invalid):
            register_model(db, tenant_id=owner, provider_name="PaddleOCR", instance_name=f"test-{index}", model_name="ocr", model_types=("ocr",), api_key=key)
        db.commit()
    listing = client.get(path)
    assert listing.status_code == 200 and "private-" not in listing.text
    items = listing.json()["data"]["items"]
    assert len(items) == len(invalid) and all("provider_settings" not in row for row in items)
    identifier = items[0]["id"]
    endpoint = f"{path}/{identifier}"
    public = {"paddleocr_api_url": "https://example.invalid/ocr", "paddleocr_algorithm": "PP-OCRv6"}
    envelope = {**public, "paddleocr_access_token": "private-replacement"}
    response = client.put(endpoint, json={"api_key": json.dumps(envelope)})
    assert response.status_code == 200 and "private-" not in response.text
    assert client.get(endpoint).json()["data"]["provider_settings"] == {**public, "has_token": True}
    assert client.put(endpoint, json={"api_key": "private-invalid", "clear_api_key": True}).status_code == 422
    with Session(engine) as fresh:
        saved = fresh.get(TenantModelInstance, identifier)
        assert saved is not None and json.loads(saved.api_key) == envelope
