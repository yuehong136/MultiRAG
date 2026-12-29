"""Use the real Ollama SDK against a controlled native HTTP transport."""

import json
from typing import Any

import httpx
import pytest
from ollama import Client

from api.db.model_contract import ModelRegistration
from api.db.services.provider_verification import verify_model
from core.llm import EmbeddingModel, embedding


@pytest.mark.parametrize(("prefix", "key"), [("", ""), ("/proxy/ollama", "fixture"), ("/proxy", "x")])
async def test_native_embedding_and_probe_share_the_unversioned_mount(monkeypatch: pytest.MonkeyPatch, prefix: str, key: str) -> None:
    clients: list[Client] = []
    calls: list[list[str]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.url.path == prefix + "/api/embed"
        assert request.method == "POST"
        assert request.headers.get("authorization") == ("Bearer fixture" if key == "fixture" else None)
        data = json.loads(request.content)
        assert data["model"] == "embedding-model"
        calls.append(data["input"])
        return httpx.Response(200, json={"embeddings": [[1.0, 0.5] for _ in data["input"]], "prompt_eval_count": 3})

    def sdk(**kwargs: Any) -> Client:
        assert kwargs["follow_redirects"] is False and kwargs["trust_env"] is False
        assert kwargs.pop("transport").allow_private
        client = Client(**kwargs, transport=httpx.MockTransport(respond))
        clients.append(client)
        return client

    monkeypatch.delenv("OLLAMA_API_KEY", raising=False)
    monkeypatch.setattr(embedding, "Client", sdk)
    base = "http://localhost:11434" + prefix + "///"
    declaration = ModelRegistration(model_name="embedding-model", model_types=["embedding"], max_tokens=0)
    assert (await verify_model("Ollama", key, base, declaration))["verified"]
    assert clients[0]._client.is_closed
    driver = EmbeddingModel["Ollama"](key, "embedding-model", base_url=base)
    try:
        assert driver.base_url == base.rstrip("/")
        vectors, used = driver.encode(["first", "second"])
        assert used == 3 and vectors.tolist() == [[1, 0.5], [1, 0.5]]
        vector, used = driver.encode_queries("query")
        assert vector.tolist() == [1, 0.5] and used == 3
    finally:
        driver.close()
    assert clients[1]._client.is_closed
    assert calls == [["Connection test"], ["first", "second"], ["query"]]
