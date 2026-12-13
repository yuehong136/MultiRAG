"""A public model declaration is not a configured tenant model or a credential."""

import base64
import json
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import AsyncMock
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.db_models import get_async_db
from api.db.services import static_model_catalog
from api.utils.api_utils import async_current_user
from common import settings

CATALOG = "/api/v1/all-models"


def detail(name: str) -> str:
    return CATALOG + "/" + quote(base64.b64encode(name.encode()).decode(), safe="+")


@pytest.fixture
def fixture_catalog(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[Path]:
    path = tmp_path / "all_models.json"
    monkeypatch.setattr(static_model_catalog, "get_project_base_directory", lambda *_: path)
    static_model_catalog._load_catalog.cache_clear()
    try:
        yield path
    finally:
        static_model_catalog._load_catalog.cache_clear()


def test_full_catalog_and_alias_are_distinct_from_installed_models(client: TestClient) -> None:
    expected = json.loads((Path(__file__).resolve().parents[2] / "configs/all_models.json").read_bytes())
    response = client.get(CATALOG)
    assert response.status_code == 200
    payload = response.json()
    assert payload["code"] == 0 and payload["total"] == len(expected) > 100
    assert [row["name"] for row in payload["data"]] == [row["name"] for row in expected]
    assert all("id" not in row and "api_key" not in row for row in payload["data"])
    model = client.get(detail("wISEDIAG-Z1 Think")).json()["data"]
    assert model["name"] == "zzkj-think" and model["max_tokens"] == 32000 and model["thinking"]["default_value"]
    assert client.get(detail("zzkj-think")).json()["data"] == model
    assert client.get(detail("bge-m3")).json()["data"]["max_dimension"] == 1024
    assert client.get(detail("unknown/model@tenant")).status_code == 404
    assert client.get(detail("a" * 32)).status_code == 404


def test_paging_escaped_aliases_and_safe_projection(client: TestClient, fixture_catalog: Path) -> None:
    alias = "aa?aa>中文/模型a"
    rows = [
        {"name": "A", "model_types": ["chat"], "alias": [alias], "max_tokens": 0, "api_key": "never-publish", "thinking": {"default_value": False, "clear_thinking": True, "token": "never-publish"}},
        {"name": "B", "model_types": ["other"]},
        {"name": "另一个/模型", "model_types": ["embedding"]},
    ]
    fixture_catalog.write_text(json.dumps(rows))
    response = client.get(CATALOG + "?page_size=2")
    assert response.json()["total"] == 3 and "never-publish" not in response.text
    assert "%2F" in detail(alias) and "+" in detail(alias)
    row = client.get(detail(alias)).json()["data"]
    assert row["name"] == "A" and row["max_tokens"] == 0 and row == response.json()["data"][0]
    changed = static_model_catalog.get_model_by_name_or_alias("A")
    assert changed is not None
    changed["alias"].clear()
    assert client.get(detail(alias)).json()["data"] == row
    assert client.get(CATALOG + "?page=1&page_size=2").json()["data"] == [client.get(detail("另一个/模型")).json()["data"]]
    assert client.get(CATALOG + "?page=2&page_size=2").json()["data"] == []
    assert len(client.get(CATALOG + "?page=0&page_size=0").json()["data"]) == 3


@pytest.mark.parametrize("conflict", ["ALPHA", "bETA", " ", " trailing"])
def test_bad_catalog_fails_atomically_and_retries(client: TestClient, fixture_catalog: Path, conflict: str) -> None:
    first = {"name": "Alpha", "alias": ["Beta"], "model_types": ["chat"]}
    fixture_catalog.write_text(json.dumps([first, {"name": "second", "alias": [conflict], "model_types": ["chat"]}]))
    for url in [CATALOG, detail("Alpha")]:
        response = client.get(url)
        assert response.status_code == 503 and response.json()["code"] == 503
        assert "Alpha" not in response.text
    fixture_catalog.write_text(json.dumps([first]))
    assert client.get(detail("beta")).json()["data"] == first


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
        assert row["max_tokens"] == limit == client.get(path + query).json()["data"]["items"][0]["max_tokens"]
    for hidden in ("FastEmbed", "siliconflow_intl", "missing"):
        assert client.get(f"/api/v1/providers/{hidden}/models/org/model").status_code == 404
    assert client.get("/api/v1/providers/A/models/zzkj-think").status_code == 404
    assert client.get("/api/v1/providers/SILICONFLOW/models/org/model?region=us").status_code == 422
    assert client.get("/api/v1/providers/SILICONFLOW/models/org/model?region=cn&region=intl").status_code == 400


def test_catalog_requires_authentication(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delitem(client.app.dependency_overrides, async_current_user)
    for url in (CATALOG, detail("bge-m3"), "/api/v1/providers/OpenRouter/models/google/gemma-4-31b-it"):
        assert client.get(url).status_code == 401
