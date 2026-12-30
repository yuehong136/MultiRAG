"""Exercise all Zhipu registrations with the same v4 transport used in production."""

from typing import Any

import pytest


async def test_zhipu_factories_use_registered_drivers(monkeypatch: pytest.MonkeyPatch) -> None:
    from core.llm import ChatModel, CvModel, EmbeddingModel, SupportedLiteLLMProvider
    from core.llm.chat_model.chat_factory import ChatFactory
    from core.llm.cv_model.cv_factory import CVModelFactory

    provider = SupportedLiteLLMProvider.ZHIPU_AI
    chat = ChatFactory("fixture", "glm-4-airx").get_chat_instance()
    assert type(chat) is ChatModel[provider]
    assert chat.base_url == "https://open.bigmodel.cn/api/paas/v4"
    assert chat.model_name == "openai/glm-4-airx"
    monkeypatch.setattr("core.llm.cv.OpenAI", lambda **kwargs: kwargs)
    monkeypatch.setattr("core.llm.cv.AsyncOpenAI", lambda **kwargs: kwargs)
    vision = CVModelFactory.get_model_instance("fixture", "glm-4v")
    assert type(vision) is CvModel[provider]
    assert vision.client["base_url"].rstrip("/") == chat.base_url
    sync = vision.client.pop("http_client")
    asynchronous = vision.async_client.pop("http_client")
    try:
        assert not sync.follow_redirects and not asynchronous.follow_redirects
        assert vision.async_client == vision.client
    finally:
        sync.close()
        await asynchronous.aclose()
    embedding = EmbeddingModel[provider]("fixture", "embedding-3")
    assert embedding.base_url == f"{chat.base_url}/embeddings"
    assert embedding.headers["authorization"] == "Bearer fixture"


def test_zhipu_embedding_registry_request_and_readback(monkeypatch: pytest.MonkeyPatch) -> None:
    from core.llm import EmbeddingModel

    observed: list[dict[str, Any]] = []

    class Response:
        closed = False

        def json(self) -> dict[str, Any]:
            return {"data": [{"index": 0, "embedding": [1.0, 0.5]}], "usage": {"total_tokens": 3}}

        def close(self) -> None:
            self.closed = True

    response = Response()

    def post(url: str, **kwargs: Any) -> Response:
        assert url == "https://models.example.test/api/paas/v4/embeddings"
        observed.append(kwargs["json"])
        return response

    monkeypatch.setattr("core.llm.embedding._post_embedding", post)
    model = EmbeddingModel["ZHIPU-AI"]("fixture", "embedding-3", "https://models.example.test/api")
    vectors, tokens = model.encode(["sample"])
    assert observed == [{"model": "embedding-3", "input": ["sample"]}]
    assert vectors.tolist() == [[1.0, 0.5]] and tokens == 3 and response.closed
