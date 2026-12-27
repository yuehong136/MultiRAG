"""Discovery credentials remain usable by the active OpenRouter adapters."""

import json
from typing import Any

import httpx2
import pytest
from sqlalchemy.orm import Session

from api.db.provider_catalog import normalize_model_transport, provider_transport
from api.db.services.provider_verification import _close
from api.db.services.tenant_llm_service import TenantLLMService


@pytest.mark.parametrize(
    ("credential", "expected_order"),
    [
        ("controlled-key", ""),
        (json.dumps({"api_key": "controlled-key"}), ""),
        (json.dumps({"api_key": "controlled-key", "provider_order": "first,second"}), "first,second"),
        (json.dumps({"api_key": "controlled-key", "provider_order": ["first", "second"], "is_tools": False}), ["first", "second"]),
    ],
)
@pytest.mark.parametrize("capability", ["chat", "image2text", "embedding"])
async def test_raw_and_known_credentials_construct_actual_runtime_adapters(credential: str, expected_order: str | list[str], capability: str) -> None:
    config: dict[str, Any] = {"llm_factory": "OpenRouter", "llm_name": "controlled-model", "mdl_type": capability, "api_key": credential, "api_base": "http://127.0.0.1:1/v1"}
    before = dict(config)
    key, base, region = provider_transport("OpenRouter", credential, config["api_base"], "")
    assert json.loads(key)["api_key"] == "controlled-key"
    assert json.loads(key)["provider_order"] == expected_order
    assert base == config["api_base"] and region == ""
    assert normalize_model_transport(config)["api_key"] == key and config == before
    with Session() as db:
        model = TenantLLMService.model_instance(db, "controlled-owner", config)
    try:
        assert (model.api_key if capability == "chat" else model.client.api_key) == "controlled-key"
        if capability == "chat":
            assert model.provider_order == expected_order
    finally:
        await _close(model)


@pytest.mark.parametrize(
    "credential",
    [
        "",
        " key",
        "key\n",
        "{}",
        "null",
        "true",
        "42",
        "NaN",
        "[]",
        '"key"',
        '{"api_key":',
        '{"api_key": ""}',
        '{"api_key": 1}',
        '{"api_key": "key", "unknown": "value"}',
        '{"api_key": "key", "provider_order": null}',
        '{"api_key": "key", "provider_order": [1]}',
        '{"api_key": "key", "is_tools": "false"}',
    ],
)
def test_invalid_credentials_are_rejected_without_echo(credential: str) -> None:
    with pytest.raises(ValueError, match=r"^Invalid OpenRouter credential$"):
        provider_transport("OpenRouter", credential, "", "")


@pytest.mark.parametrize("capability", ["chat", "image2text", "embedding"])
@pytest.mark.parametrize("key", ["controlled-key", '{"api_key":"controlled-key","provider_order":["first"],"is_tools":false}'])
async def test_direct_registry_raw_and_envelope(key: str, capability: str) -> None:
    from core.llm import ChatModel, CvModel, EmbeddingModel

    registry = {"chat": ChatModel, "image2text": CvModel, "embedding": EmbeddingModel}[capability]
    model = registry["OpenRouter"](key, "fixture", provider="OpenRouter")
    try:
        assert (model.api_key if capability == "chat" else model.client.api_key) == "controlled-key"
    finally:
        await _close(model)


@pytest.mark.parametrize("key", ['{"api_key":"one","api_key":"two"}', '{"api_key":"one","provider_order":false}'])
async def test_duplicate_and_invalid_fields_fail_in_every_boundary(key: str) -> None:
    from core.llm import ChatModel, CvModel, EmbeddingModel
    from core.llm.model_meta import access_token

    for construct in [
        lambda: provider_transport("OpenRouter", key, "", ""),
        lambda: ChatModel["OpenRouter"](key, "fixture", provider="OpenRouter"),
        lambda: CvModel["OpenRouter"](key, "fixture"),
        lambda: EmbeddingModel["OpenRouter"](key, "fixture"),
        lambda: access_token(key, openrouter=True),
    ]:
        with pytest.raises(ValueError, match=r"^Invalid OpenRouter credential$"):
            construct()


@pytest.mark.parametrize(
    ("credential", "expected_order"),
    [
        ("controlled-key", []),
        ('{"api_key":"controlled-key","provider_order":" , "}', []),
        ('{"api_key":"controlled-key","provider_order":"first, , second"}', ["first", "second"]),
        ('{"api_key":"controlled-key","provider_order":["first ", " ", "second"]}', ["first", "second"]),
    ],
)
async def test_router_sdk_sends_order_and_truncates_documents_and_query(monkeypatch: pytest.MonkeyPatch, credential: str, expected_order: list[str]) -> None:
    from common.token_utils import num_tokens_from_string
    from core.llm import EmbeddingModel

    batches: list[int] = []

    def send(client: httpx2.Client, request: httpx2.Request, **kwargs: Any) -> httpx2.Response:
        assert str(request.url) == "https://fixture.invalid/proxy/v1/embeddings"
        assert request.headers["Authorization"] == "Bearer controlled-key"
        body = json.loads(request.content)
        assert body["encoding_format"] == "float" and body["drop_params"] is True and body["model"] == "vendor/text"
        if expected_order:
            assert body["provider"] == {"order": expected_order, "allow_fallbacks": False}
        else:
            assert "provider" not in body
        inputs = body["input"]
        batches.append(len(inputs))
        if len(batches) in {1, 4}:
            assert num_tokens_from_string(inputs[0]) == 8191
        data = [{"index": i, "embedding": [float(len(text)), 1.0]} for i, text in reversed(list(enumerate(inputs)))]
        return httpx2.Response(200, request=request, json={"data": data, "model": "vendor/text", "object": "list", "usage": {"total_tokens": len(data), "prompt_tokens": len(data)}})

    monkeypatch.setattr(httpx2.Client, "send", send)
    model = EmbeddingModel["OpenRouter"](credential, "vendor/text", "https://fixture.invalid/proxy")
    try:
        assert model.encode([])[0].size == 0 and not batches
        long = " hello" * 8200
        texts = [long, *["x" * n for n in range(1, 33)]]
        vectors, tokens = model.encode(texts)
        assert vectors.shape == (33, 2) and tokens == 33
        assert vectors[1:, 0].tolist() == list(range(1, 33)) and texts[0] == long
        query, used = model.encode_queries(long)
        assert query.shape == (2,) and query.tolist() == vectors[0].tolist() and used == 1
        assert batches == [16, 16, 1, 1]
    finally:
        await _close(model)
