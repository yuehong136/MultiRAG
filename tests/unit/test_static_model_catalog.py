"""The read-only catalog lists provider presets; it is not a configured tenant model or a credential."""

import base64
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.db_models import get_async_db
from api.db.provider_catalog import catalog_regions, public_factories
from api.db.services import model_provider_service, static_model_catalog
from api.utils.api_utils import async_current_user
from common import settings

CATALOG = "/api/v1/all-models"


def detail(name: str) -> str:
    return CATALOG + "/" + quote(base64.b64encode(name.encode()).decode(), safe="+")


def factory(name: str, rank: int, *models: tuple[str, str, int, bool]) -> dict[str, Any]:
    llm = [{"llm_name": model, "mdl_type": kind, "max_tokens": limit, "is_tools": tools, "api_key": "never-publish"} for model, kind, limit, tools in models]
    return {"name": name, "rank": rank, "llm": llm}


@pytest.fixture
def fixture_catalog(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[Path]:
    path = tmp_path / "all_models.json"
    path.write_text("[]")
    monkeypatch.setattr(static_model_catalog, "get_project_base_directory", lambda *_: path)
    static_model_catalog._load_specs.cache_clear()
    try:
        yield path
    finally:
        static_model_catalog._load_specs.cache_clear()


def test_full_catalog_lists_every_public_preset(client: TestClient) -> None:
    payload = client.get(CATALOG).json()
    rows = payload["data"]
    assert payload["code"] == 0 and payload["total"] == len(rows) > 100
    assert all("id" not in row and "api_key" not in row for row in rows)
    offered = {(offer["provider_name"], offer["region"], offer["model_name"]) for row in rows for offer in row["providers"]}
    for provider in public_factories():
        for region in catalog_regions(provider["name"]):
            for model in model_provider_service.catalog(provider["name"], region):
                assert (provider["name"], region, model.model_name) in offered
    kling = {row["name"]: row["model_types"] for row in rows if any(offer["provider_name"] == "Kling" for offer in row["providers"])}
    assert kling == {
        "kling-4.5-preview": ["video_generation"],
        "kling-4.0": ["video_generation"],
        "kling-4.0-flash": ["video_generation"],
        "kling-image-4.0": ["image_generation"],
    }
    # A model a provider lists is found without choosing that provider first.
    row = client.get(detail("GPT-6.2-SOL")).json()["data"]
    assert row["name"] == "gpt-6.2-sol" and ("OpenAI", "") in {(offer["provider_name"], offer["region"]) for offer in row["providers"]}
    # Entries only the shared specification file names are not listed.
    assert client.get(detail("zzkj-think")).status_code == 404
    assert client.get(detail("unknown/model@tenant")).status_code == 404
    assert client.get(detail("a" * 32)).status_code == 404


def test_rows_join_provider_spellings_and_take_shared_specs(client: TestClient, fixture_catalog: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    spec = {
        "name": "org/GLM-9",
        "alias": ["glm-9"],
        "model_types": ["tts"],
        "max_tokens": 1,
        "max_completion_tokens": 64,
        "thinking": {"default_value": True, "clear_thinking": False, "token": "never-publish"},
    }
    fixture_catalog.write_text(json.dumps([spec, {"name": "spec-only", "model_types": ["chat"]}]))
    presets = [
        factory("Low", 1, ("glm-9", "chat", 100, False)),
        factory("SILICONFLOW", 900, ("zai-org/GLM-9", "image2text", 200, True), ("zeta", "chat", 5, False), ("alpha", "embedding", 6, False)),
        factory("siliconflow_intl", 0, ("zai-org/glm-9", "chat", 300, False)),
        factory("FastEmbed", 999, ("hidden", "embedding", 1, False)),
    ]
    monkeypatch.setattr(settings, "FACTORY_LLM_INFOS", presets)
    response = client.get(CATALOG)
    assert response.status_code == 200 and "never-publish" not in response.text
    rows = response.json()["data"]
    # Providers by rank, then each provider's presets in declared order.
    assert [row["name"] for row in rows] == ["glm-9", "zeta", "alpha"] and response.json()["total"] == 3
    assert rows[0] == {
        "name": "glm-9",
        "alias": ["zai-org/GLM-9"],
        "model_types": ["image2text", "chat"],
        "context_length": 300,
        "max_output": 64,
        "thinking": {"default_value": True, "clear_thinking": False},
        "is_tools": True,
        "providers": [
            {"provider_name": "SILICONFLOW", "region": "cn", "model_name": "zai-org/GLM-9", "model_types": ["image2text"], "context_length": 200, "is_tools": True},
            {"provider_name": "SILICONFLOW", "region": "intl", "model_name": "zai-org/glm-9", "model_types": ["chat"], "context_length": 300, "is_tools": False},
            {"provider_name": "Low", "region": "", "model_name": "glm-9", "model_types": ["chat"], "context_length": 100, "is_tools": False},
        ],
    }
    for name in ("ZAI-ORG/glm-9", "glm-9"):
        assert client.get(detail(name)).json()["data"] == rows[0]
    for missing in ("org/GLM-9", "spec-only", "hidden"):
        assert client.get(detail(missing)).status_code == 404


def test_paging_and_escaped_spellings(client: TestClient, fixture_catalog: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    spelling = "aa?aa>中文/模型a"
    monkeypatch.setattr(
        settings, "FACTORY_LLM_INFOS", [factory("A", 2, (spelling, "chat", 0, False), ("B", "rerank", 1, False)), factory("B", 1, ("模型A", "chat", 0, False), ("另一个/模型", "embedding", 2, False))]
    )
    response = client.get(CATALOG + "?page_size=2")
    rows = response.json()["data"]
    assert response.json()["total"] == 3 and [row["name"] for row in rows] == ["模型A", "B"]
    assert "%2F" in detail(spelling) and "+" in detail(spelling)
    row = client.get(detail(spelling)).json()["data"]
    assert row["alias"] == [spelling] and row["context_length"] == 0 and row == rows[0]
    changed = static_model_catalog.get_model_by_name_or_alias("模型A")
    assert changed is not None
    changed["alias"].clear()
    assert client.get(detail(spelling)).json()["data"] == row
    assert client.get(CATALOG + "?page=1&page_size=2").json()["data"] == [client.get(detail("另一个/模型")).json()["data"]]
    assert client.get(CATALOG + "?page=2&page_size=2").json()["data"] == []
    assert len(client.get(CATALOG + "?page=0&page_size=0").json()["data"]) == 3


@pytest.mark.parametrize("conflict", ["ALPHA", "bETA", " ", " trailing"])
def test_bad_spec_file_fails_atomically_and_retries(client: TestClient, fixture_catalog: Path, monkeypatch: pytest.MonkeyPatch, conflict: str) -> None:
    monkeypatch.setattr(settings, "FACTORY_LLM_INFOS", [factory("A", 1, ("beta", "chat", 8, False))])
    first = {"name": "Alpha", "alias": ["Beta"], "model_types": ["chat"], "max_chars": 9}
    fixture_catalog.write_text(json.dumps([first, {"name": "second", "alias": [conflict], "model_types": ["chat"]}]))
    for url in [CATALOG, detail("beta")]:
        response = client.get(url)
        assert response.status_code == 503 and response.json()["code"] == 503
        assert "beta" not in response.text.lower()
    fixture_catalog.write_text(json.dumps([first]))
    assert client.get(detail("BETA")).json()["data"]["max_chars"] == 9


@pytest.mark.parametrize(
    "suffix", ["?page=-1", "?page=1", "?page_size=", "?page=0&page=1", "?page=2&page_size=9223372036854775807", "?model_name=A", "/!!", "/", "/IA==", "/%2Fw==", "/QR==", "/QQ==?region=cn"]
)
def test_invalid_selector_and_pagination_fail(client: TestClient, suffix: str) -> None:
    response = client.get(CATALOG + suffix)
    assert response.status_code == 400 and response.json()["code"] == 400


def test_get_bodies_cannot_select_a_model(client: TestClient, async_db: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(async_db, "scalar", AsyncMock(return_value=None))
    client.app.dependency_overrides[get_async_db] = lambda: async_db
    for url in (CATALOG, detail("A"), "/api/v1/providers/OpenAI/models/A"):
        assert client.request("GET", url, json={"model_name": "zzkj-think"}).status_code == 400


def test_public_provider_route_never_falls_back_across_scopes(client: TestClient, monkeypatch: pytest.MonkeyPatch, async_db: AsyncSession) -> None:
    monkeypatch.setattr(async_db, "scalar", AsyncMock(return_value=None))
    client.app.dependency_overrides[get_async_db] = lambda: async_db

    def factory(name: str, limit: int) -> dict[str, object]:
        return {"name": name, "llm": [{"llm_name": "org/model", "mdl_type": "chat", "max_tokens": limit, "api_key": "not-public"}]}

    monkeypatch.setattr(settings, "FACTORY_LLM_INFOS", [factory("A", 1), factory("SILICONFLOW", 2), factory("siliconflow_intl", 3), factory("FastEmbed", 4)])
    for provider, query, limit in [("A", "", 1), ("SILICONFLOW", "?region=cn", 2), ("SILICONFLOW", "?region=intl", 3)]:
        path = f"/api/v1/providers/{provider}/models"
        response = client.get(path + "/org%2Fmodel" + query)
        assert response.status_code == 200 and "not-public" not in response.text
        row = response.json()["data"]
        assert row["name"] == "org/model" and row["provider_name"] == provider
        assert row["context_length"] == limit == client.get(path + query).json()["data"]["items"][0]["context_length"]
    for hidden in ("FastEmbed", "siliconflow_intl", "missing"):
        assert client.get(f"/api/v1/providers/{hidden}/models/org/model").status_code == 404
    assert client.get("/api/v1/providers/A/models/zzkj-think").status_code == 404
    assert client.get("/api/v1/providers/SILICONFLOW/models/org/model?region=us").status_code == 422
    assert client.get("/api/v1/providers/SILICONFLOW/models/org/model?region=cn&region=intl").status_code == 400


def test_catalog_requires_authentication(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delitem(client.app.dependency_overrides, async_current_user)
    for url in (CATALOG, detail("bge-m3"), "/api/v1/providers/OpenRouter/models/google/gemma-4-31b-it"):
        assert client.get(url).status_code == 401


def test_explicit_qwen_specs_and_zhipu_tool_presets(client: TestClient) -> None:
    rows = client.get(CATALOG).json()["data"]
    public_specs = [entry for entry in json.loads(Path("configs/all_models.json").read_text()) if entry.get("public_spec")]
    assert len(public_specs) == 22
    published = {row["name"]: row for row in rows}
    for spec in public_specs:
        row = published[spec["name"]]
        assert row["providers"] == [] and row["alias"] == spec["alias"] and row["model_types"] == spec["model_types"]
        assert row.get("context_length") == spec.get("max_tokens")
        assert "public_spec" not in row and "api_key" not in row
    for alias in ("qwen3.5-ocr", "qwen-turbo-0919", "qwen-1.8b-chat", "qwen3.5-plus-2026-04-20"):
        assert alias in client.get(detail(alias.upper())).json()["data"]["alias"]
    presets = {model.model_name: model for model in model_provider_service.public_catalog("ZHIPU-AI")}
    tools = [entry for entry in json.loads(Path("configs/models/zhipu-ai.json").read_text())["models"] if entry.get("tools", {}).get("support")]
    assert len(tools) == 24
    assert {"glm-5.1", "glm-5.2"} <= {entry["name"] for entry in tools}
    for spec in tools:
        assert presets[spec["name"]].is_tools is True
    assert not presets["embedding-3"].is_tools and "qwen3.5-ocr" not in presets


def test_ocr_specs_keep_registered_names_without_aliasing_different_versions() -> None:
    specs = static_model_catalog._load_specs()
    assert "paddleocr-vl-1.5" not in specs
    assert specs["paddleocr/paddleocr-vl-0.9b"].model_types == ["ocr"]
    assert specs["pp-ocrv5"].name == "paddleocr/pp-ocrv5"
    assert specs["pp-structurev3"].name == "paddleocr/pp-structurev3"
    assert specs["paddleocr-vl"].name == "paddlepaddle/paddleocr-vl"


def test_internal_aliases_without_capabilities_do_not_create_public_models(client: TestClient, fixture_catalog: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "FACTORY_LLM_INFOS", [factory("A", 1, ("callable", "chat", 8, False))])
    spec = {"name": "reserved", "alias": ["callable"], "max_chars": 42, "model_types": []}
    fixture_catalog.write_text(json.dumps([spec, {"name": "hidden", "model_types": []}]))
    row = client.get(detail("callable")).json()["data"]
    assert row["max_chars"] == 42 and row["model_types"] == ["chat"]
    assert client.get(detail("hidden")).status_code == 404
    static_model_catalog._load_specs.cache_clear()
    fixture_catalog.write_text(json.dumps([{**spec, "public_spec": True}]))
    assert client.get(CATALOG).status_code == 503


@pytest.mark.parametrize(
    ("provider", "name", "window", "output"),
    [
        ("Anthropic", "claude-sonnet-4-5-20250929", 200000, 64000),
        ("GiteeAI", "qwen3-8b", 131072, 32768),
        ("DeepSeek", "deepseek-v4-flash", 1048576, 393216),
        ("DeepSeek", "deepseek-v4-pro", 1048576, 393216),
        ("DeepSeek", "deepseek-v4-flash-vision-exp", 1048576, 393216),
        ("Moonshot", "kimi-k3", 1000000, 131072),
        ("ZHIPU-AI", "glm-5.2", 1000000, 128000),
        ("PPIO", "deepseek/deepseek-v4-pro", 1048576, 393216),
    ],
)
def test_static_limits_are_provider_specific(client: TestClient, provider: str, name: str, window: int, output: int) -> None:
    row = client.get(detail(name)).json()["data"]
    (offer,) = (item for item in row["providers"] if item["provider_name"] == provider and item["model_name"] == name)
    assert (offer["context_length"], offer["max_output"]) == (window, output)
    assert not {"content_length", "max_tokens", "max_completion_tokens"}.intersection(row)
    assert not {"content_length", "max_tokens", "max_completion_tokens"}.intersection(offer)
