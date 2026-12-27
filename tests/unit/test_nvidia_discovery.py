"""NVIDIA hosted availability and instance IDs are independent of local presets."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from api.db.model_contract import DiscoveryInput
from api.db.services.model_provider_service import discover_models, static_discoveries
from common import settings
from common.app_config import get_factory_llm_infos
from core.llm import ModelMeta
from core.llm.model_meta import NVIDIA, DiscoveryError
from tests.unit.test_model_discovery import transport


def test_nvidia_registered_presets_match_both_catalogs(monkeypatch: pytest.MonkeyPatch) -> None:
    factories = get_factory_llm_infos()
    monkeypatch.setattr(settings, "FACTORY_LLM_INFOS", factories)
    factory = next(item for item in factories if item["name"] == "NVIDIA")
    native = json.loads((Path(__file__).resolve().parents[2] / "configs/models/nvidia.json").read_text())
    assert factory["url"] == native["url"]["default"] == "https://integrate.api.nvidia.com/v1"
    catalog = static_discoveries("NVIDIA", "")
    assert len(catalog) == len(factory["llm"]) == len(native["models"]) == 51
    assert len({item["name"] for item in native["models"]}) == 51
    for row in native["models"]:
        model = catalog[row["name"]]
        assert model.model_types == ["image2text" if value == "vision" else value for value in row["model_types"]]
        assert model.is_tools is row.get("tools", {}).get("support", False)
        assert model.max_tokens == row["max_tokens"]
        assert ("thinking" in model.features) == bool(row.get("thinking"))
    assert catalog["meta/llama-3.2-11b-vision-instruct"].model_types == ["chat", "image2text"]
    assert catalog["nvidia/nv-embed-v1"].max_tokens == 32768
    assert catalog["nvidia/embed-qa-4"].model_types == ["embedding"]
    assert catalog["nvidia/llama-3.2-nemoretriever-500m-rerank-v2"].model_types == ["rerank"]
    assert "abacusai/dracarys-llama-3.1-70b-instruct" not in catalog


def resource(name: str, cutoff: str = "", *, paid: bool = False) -> dict[str, Any]:
    return {
        "labels": [{"key": "nimType", "values": ["Paid" if paid else "Free Endpoint"]}, {"key": "publisher", "unresolvedValues": [" Demo_AI "]}],
        "displayName": name,
        "attributes": [{"key": "DEPRECATION", "value": cutoff}] if cutoff else [],
    }


def page(rows: list[Any], total: Any) -> dict[str, Any]:
    return {"results": [{"groupValue": "OTHER"}, {"groupValue": "ENDPOINT", "resources": rows, "totalCount": total}]}


@pytest.mark.parametrize("count", [500, 501])
async def test_nvidia_hosted_catalog_does_not_forward_keys_or_cookies(monkeypatch: pytest.MonkeyPatch, count: int) -> None:
    now = datetime.now(UTC).date()
    records = [resource("current"), resource("due", now.strftime("%m/%d/%Y")), resource("old", "01/01/2001"), resource("bad", "tomorrow"), resource("paid", paid=True)]
    records.extend([{}] * (count - len(records) - 1))
    records.append(resource("future", (now + timedelta(days=1)).strftime("%m/%d/%Y")))
    pages = []

    def handler(req: httpx.Request) -> httpx.Response:
        assert req.method == "GET"
        if req.url.host == "integrate.api.nvidia.com":
            assert req.url.path == "/v1/models" and req.headers["Authorization"] == "Bearer fixture"
            names = [" demo-ai/future ", "demo-ai/future", "demo-ai/current", "demo-ai/due", "demo-ai/old", "demo-ai/bad", "demo-ai/paid", "other/current", ""]
            return httpx.Response(200, json={"data": [{"id": k} for k in names]}, headers={"Set-Cookie": "a=b; Domain=.nvidia.com; Path=/"})
        assert req.url.host == "api.ngc.nvidia.com" and req.url.path == "/v2/search/catalog/resources/ENDPOINT"
        assert "Authorization" not in req.headers and "Cookie" not in req.headers
        query = json.loads(req.url.params["q"])
        assert query == {"page": len(pages), "pageSize": 500} and req.url.params["group-labels-by-labelset"] == "true"
        start = len(pages) * 500
        pages.append(query["page"])
        return httpx.Response(200, json=page(records[start : start + 500], count))

    clients = transport(monkeypatch, handler)
    result = await ModelMeta["NVIDIA"]("fixture").get_model_list()
    assert [item.name for item in result] == ["demo-ai/current", "demo-ai/future"]
    assert pages == ([0] if count == 500 else [0, 1])
    assert len(clients) == 2 and all(client.is_closed for client in clients)


@pytest.mark.parametrize("mode", ["no-credentials", "error", "empty", "missing", "short", "changed", "repeated", "expired", "cancel"])
async def test_nvidia_partial_catalog_rejected(monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        assert mode != "no-credentials"
        if req.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "demo-ai/current"}]})
        if mode == "cancel":
            raise asyncio.CancelledError
        if mode == "error":
            return httpx.Response(502, text="secret answer private")
        index = json.loads(req.url.params["q"])["page"]
        assert index <= 1
        records = [resource("current")] + [{}] * 499
        pages = {
            "empty": page([], 0),
            "missing": {"results": []},
            "short": page(records[:1], 2),
            "changed": page(records, 1000 - index),
            "repeated": page(records, 1000),
            "expired": page([resource("current", "01/02/2020")], 1),
        }
        return httpx.Response(200, json=pages[mode])

    clients = transport(monkeypatch, handler)
    with pytest.raises(asyncio.CancelledError if mode == "cancel" else DiscoveryError) as exc:
        await NVIDIA("" if mode == "no-credentials" else "secret").get_model_list()
    assert "secret" not in str(exc.value) and "private" not in str(exc.value)
    assert all(client.is_closed for client in clients)


@pytest.mark.parametrize("saved", [True, False])
async def test_nvidia_self_hosted_uses_only_remote_ids(monkeypatch: pytest.MonkeyPatch, saved: bool) -> None:
    monkeypatch.setattr(settings, "FACTORY_LLM_INFOS", get_factory_llm_infos())

    def handler(req: httpx.Request) -> httpx.Response:
        assert str(req.url) == "https://nim.test/base/v1/models" and "Authorization" not in req.headers
        return httpx.Response(200, json={"data": [{"id": "private/embed"}, {"id": " meta/llama-3.1-8b-instruct "}, {"id": "private/embed"}]})

    clients = transport(monkeypatch, handler)
    items = await discover_models("NVIDIA", DiscoveryInput(base_url="https://nim.test/base/v1/"), preserve_presets=saved)
    assert [(item.model_name, item.model_types, item.max_tokens, item.source) for item in items] == [
        ("meta/llama-3.1-8b-instruct", ["chat"], 131072, "remote"),
        ("private/embed", ["embedding"], 8192, "remote"),
    ]
    assert len(clients) == 1 and clients[0].is_closed
