"""Exercise Vertex URL, auth, body and response handling below the real GenAI SDK."""

import base64
import json
import logging
from typing import Any

import httpx
import pytest
from google.genai import _api_client
from google.oauth2 import service_account
from google.oauth2.credentials import Credentials

from api.db.services.llm_service import LLMBundle
from api.db.services.tenant_llm_service import PreparedTenantLLM
from core.llm.chat import GoogleChat
from core.llm.cv import GoogleCV
from core.utils.base64_image import test_image as IMAGE


def envelope(region: str, account: str) -> str:
    return json.dumps({"google_project_id": "vertex-project", "google_region": region, "google_service_account_key": account})


@pytest.fixture
def wire(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    requests: list[dict[str, Any]] = []

    def account(info: dict[str, Any], *, scopes: list[str]) -> Credentials:
        assert scopes == ["https://www.googleapis.com/auth/cloud-platform"]
        if info.get("type") != "service_account":
            raise ValueError("private-diagnostic")
        return Credentials("controlled-account")

    def send(_self: Any, request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert "private-diagnostic" not in request.content.decode()
        auth = request.headers.get("authorization")
        assert auth in {"Bearer controlled-account", "Bearer controlled-default"}
        body = json.loads(request.content)
        requests.append({"path": request.url.path, "host": request.url.host, "body": body, "default": auth == "Bearer controlled-default"})
        if "deny" in request.url.path:
            return httpx.Response(403, json={"error": {"code": 403, "message": "private-diagnostic"}})

        if "gemini-usage" in request.url.path:
            usage = {"promptTokenCount": 10, "toolUsePromptTokenCount": 5, "candidatesTokenCount": 4, "thoughtsTokenCount": 1}
            answer = {"candidates": [{"content": {"role": "model", "parts": [{"text": "answer"}]}}]}
            if request.url.path.endswith(":streamGenerateContent"):
                events = [{**answer, "usageMetadata": {"totalTokenCount": 3}}, {"usageMetadata": usage}, {"usageMetadata": {}}]
                data = "".join("data: " + json.dumps(event) + "\n\n" for event in events)
                return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, stream=httpx.ByteStream(data.encode()))
            return httpx.Response(200, json={**answer, "usageMetadata": {**usage, "totalTokenCount": 20}})

        def response(text: str) -> dict[str, Any]:
            return {"candidates": [{"content": {"role": "model", "parts": [{"text": text}]}}], "usageMetadata": {"totalTokenCount": 12}}

        if request.url.path.endswith(":streamGenerateContent"):
            data = "".join("data: " + json.dumps(response(text)) + "\n\n" for text in ("one", "two"))
            return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, stream=httpx.ByteStream(data.encode()))
        return httpx.Response(200, json=response("ok"))

    async def async_send(transport: Any, request: httpx.Request) -> httpx.Response:
        return send(transport, request)

    monkeypatch.setattr(service_account.Credentials, "from_service_account_info", account)
    monkeypatch.setattr(_api_client, "load_auth", lambda project: (Credentials("controlled-default"), project))
    monkeypatch.setattr(_api_client, "has_aiohttp", False)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", send)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", async_send)
    monkeypatch.setattr(LLMBundle, "_record_usage", lambda self, count: True)

    async def record(_bundle: LLMBundle, count: int) -> bool:
        return count > 0

    monkeypatch.setattr(LLMBundle, "_record_usage_async", record)
    return requests


def bundle_for(capability: str, region: str, encoding: str, model: str = "gemini-2.5-flash") -> LLMBundle:
    raw = json.dumps({"type": "service_account", "private_key": "private-diagnostic"})
    if encoding == "base64":
        raw = base64.b64encode(raw.encode()).decode()
    elif encoding == "default":
        raw = base64.b64encode(b"{}").decode()
    config = {"mdl_type": capability, "llm_factory": "Google Cloud", "llm_name": model, "api_key": envelope(region, raw), "api_base": ""}
    return LLMBundle.from_prepared(PreparedTenantLLM("owner", config, None), max_retries=0)


@pytest.mark.parametrize("capability", ["chat", "image2text"])
@pytest.mark.parametrize(
    ("region", "encoding", "host", "version"),
    [
        (" Eu ", "json", "aiplatform.eu.rep.googleapis.com", "v1"),
        ("\tUS\n", "base64", "aiplatform.us.rep.googleapis.com", "v1"),
        ("eu", "default", "aiplatform.eu.rep.googleapis.com", "v1"),
        ("us", "json", "aiplatform.us.rep.googleapis.com", "v1"),
        ("us-central1", "base64", "us-central1-aiplatform.googleapis.com", "v1beta1"),
        ("global", "json", "aiplatform.googleapis.com", "v1beta1"),
    ],
)
async def test_vertex_bundle_transport(wire: list[dict[str, Any]], capability: str, region: str, encoding: str, host: str, version: str) -> None:
    bundle = bundle_for(capability, region, encoding)
    history = [{"role": "user", "content": "ask"}, {"role": "assistant", "content": "reply"}]
    options = {"max_tokens": 42, "temperature": 0.5, "top_p": 0.7, "thinking_budget": 128}
    media = {"images": [IMAGE]} if capability == "image2text" else {}
    try:
        assert await bundle.async_chat("rules", history.copy(), options, **media) == "ok"
        assert [text async for text in bundle.async_chat_streamly("rules", history.copy(), options, **media)] == ["one", "onetwo"]
        assert bundle.chat("rules", history.copy(), options, **media) == "ok"
        assert list(bundle.chat_streamly("rules", history.copy(), options, **media)) == ["one", "onetwo"]
        if capability == "image2text":
            assert bundle.describe(IMAGE) == "ok"
            assert bundle.describe_with_prompt(IMAGE, "rules") == "ok"
        else:
            assert bundle.mdl._chat([{"role": "system", "content": "rules"}, *history], options) == ("ok", 12)
            assert list(bundle.mdl.chat_streamly("rules", history, options)) == ["one", "two", 12]
    finally:
        await bundle.aclose()
    assert len(wire) == 6
    for index, request in enumerate(wire):
        assert request["host"] == host
        assert request["default"] == (encoding == "default")
        action = "streamGenerateContent" if index in (1, 3) or (index == 5 and capability == "chat") else "generateContent"
        assert request["path"] == f"/{version}/projects/vertex-project/locations/{region.strip().lower()}/publishers/google/models/gemini-2.5-flash:{action}"
        body = request["body"]
        if capability == "image2text":
            if index < 4:
                assert body["systemInstruction"]["parts"] == [{"text": "rules"}]
                assert body["generationConfig"]["maxOutputTokens"] == 42
                assert [m["role"] for m in body["contents"]] == ["user", "model"]
                assert [part["text"] for part in body["contents"][0]["parts"] if "text" in part] == ["ask"]
            parts = body["contents"][0]["parts"]
            assert any("text" in part for part in parts)
            images = [part["inline_data"] for part in parts if "inline_data" in part]
            assert len(images) == 1 and base64.urlsafe_b64decode(images[0]["data"]) == IMAGE
        else:
            assert body["systemInstruction"]["parts"][0]["text"] == "rules"
            assert [item["role"] for item in body["contents"]] == ["user", "model"]
            config = body["generationConfig"]
            assert (config["maxOutputTokens"], config["temperature"], config["topP"], config["thinkingConfig"]["thinking_budget"]) == (42, 0.5, 0.7, 128)


@pytest.mark.parametrize("adapter", [GoogleChat, GoogleCV])
@pytest.mark.parametrize("bad", ["", "private-diagnostic", "{bad", "{}", "[]", '{"private_key":"private-diagnostic"}'])
def test_vertex_rejects_malformed_credentials(wire: list[dict[str, Any]], adapter: type[Any], bad: str) -> None:
    with pytest.raises(ValueError, match=r"^Invalid Google Cloud project, region or service account credentials$"):
        adapter(envelope("eu", bad), "gemini-2.5-flash")
    assert not wire


@pytest.mark.parametrize("capability", ["chat", "image2text"])
async def test_vertex_denied_does_not_echo(wire: list[dict[str, Any]], capability: str, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING)
    bundle = bundle_for(capability, "us", "json", "gemini-deny")
    try:
        answer = await bundle.async_chat("", [{"role": "user", "content": "test"}])
        stream = [part async for part in bundle.async_chat_streamly("", [{"role": "user", "content": "test"}])]
        for result in (answer, *stream):
            assert "**ERROR**" in result and "403" in result and "private-diagnostic" not in result
        assert "private-diagnostic" not in caplog.text
        assert len(wire) == 2
    finally:
        await bundle.aclose()


@pytest.mark.parametrize("adapter", [GoogleChat, GoogleCV])
async def test_vertex_claude_stays_on_anthropic(wire: list[dict[str, Any]], adapter: type[Any]) -> None:
    from anthropic import AnthropicVertex, AsyncAnthropicVertex

    assert adapter._vertex_http_options("") is None
    model = adapter(envelope("eu", "e30="), "claude-model")
    try:
        assert isinstance(model.client, AnthropicVertex)
        assert isinstance(model.async_client, AsyncAnthropicVertex)
        assert model.client.base_url.host == model.async_client.base_url.host == "eu-aiplatform.googleapis.com"
        assert not wire
    finally:
        model.client.close()
        await model.async_client.close()


@pytest.mark.parametrize("adapter", [GoogleChat, GoogleCV])
async def test_vertex_claude_sends_anthropic_messages(wire: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch, adapter: type[Any]) -> None:
    paths: list[str] = []

    async def send(_transport: Any, request: httpx.Request) -> httpx.Response:
        assert request.url.host == "us-aiplatform.googleapis.com"
        assert request.headers.get("authorization") == "Bearer controlled-account"
        body = json.loads(request.content)
        assert "contents" not in body and body["messages"][0]["role"] == "user" and body["system"] == "rules"
        if adapter is GoogleCV:
            assert body["messages"][0]["content"][1]["type"] == "image"
        paths.append(request.url.path)
        return httpx.Response(200, json={"content": [{"type": "text", "text": "ok"}], "usage": {"input_tokens": 2, "output_tokens": 1}, "stop_reason": "end_turn"})

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    monkeypatch.setattr(Credentials, "refresh", lambda self, request: None)
    model = adapter(envelope("us", '{"type":"service_account"}'), "claude-model", max_retries=0)
    try:
        media = {"images": [IMAGE]} if adapter is GoogleCV else {}
        assert await model.async_chat("rules", [{"role": "user", "content": "ask"}], {"max_tokens": 16}, **media) == ("ok", 3)
        assert paths == ["/v1/projects/vertex-project/locations/us/publishers/anthropic/models/claude-model:rawPredict"]
    finally:
        model.client.close()
        await model.async_client.close()


def test_google_patch_retains_private_fields(wire: list[dict[str, Any]]) -> None:
    from api.db.provider_catalog import google_instance_patch, provider_transport

    old = {**json.loads(envelope(" EU ", "e30=")), "extra": {"private": 1}, "is_tools": True}
    original = json.dumps(old)
    assert provider_transport("Google Cloud", original, "", "us", stored=True) == (original, "", "eu")
    assert provider_transport("Google Cloud", "broken", "", "us", stored=True)[2] == ""
    assert provider_transport("Gemini", original, "", "us", stored=True) == (original, "", "us")
    edited, region = google_instance_patch(original, region=" US ")
    assert region == "us"
    assert json.loads(edited) == {**old, "google_region": "us"}
    replacement = json.dumps({"type": "service_account"})
    rotated, region = google_instance_patch(original, api_key=replacement)
    assert region == "eu"
    assert json.loads(rotated) == {**old, "google_service_account_key": replacement}
    assert not wire


@pytest.mark.parametrize(("region", "account"), [("a/b", None), (" ", None), ("eu", "private-diagnostic"), ("eu", "{}"), ("eu", "e30=")])
def test_google_patch_invalid(region: str, account: str | None) -> None:
    from api.db.provider_catalog import google_instance_patch

    with pytest.raises(ValueError, match=r"^Invalid Google Cloud connection settings$"):
        google_instance_patch(envelope("eu", "e30="), region=region, api_key=account)


async def test_gemini_orders_instructions_across_turns(wire: list[dict[str, Any]]) -> None:
    bundle = bundle_for("chat", "eu", "json")
    history = [
        {"role": "system", "content": "first"},
        {"role": "user", "content": "ask"},
        {"role": "system", "content": [{"type": "text", "text": "second"}, {"type": "text", "text": "third"}]},
        {"role": "assistant", "content": "reply"},
    ]
    before = json.dumps(history)
    try:
        for limit in (0, 42, 2**31 - 1):
            options = {"max_tokens": limit}
            assert await bundle.async_chat("base", history, options) == "ok"
            assert [text async for text in bundle.async_chat_streamly("base", history, options)] == ["one", "onetwo"]
            assert bundle.mdl._chat([{"role": "system", "content": "base"}, *history], options) == ("ok", 12)
            assert list(bundle.mdl.chat_streamly("base", history, options)) == ["one", "two", 12]
            assert options == {"max_tokens": limit} and json.dumps(history) == before
            for request in wire[-4:]:
                body = request["body"]
                assert [item["role"] for item in body["contents"]] == ["user", "model"]
                assert [part["text"] for part in body["systemInstruction"]["parts"]] == ["base", "first", "second", "third"]
                assert body["generationConfig"]["maxOutputTokens"] == limit
        assert await bundle.async_chat("first", history) == "ok"
        assert [part["text"] for part in wire[-1]["body"]["systemInstruction"]["parts"]] == ["first", "second", "third"]
        assert await bundle.async_chat("", history[1:2]) == "ok"
        assert "systemInstruction" not in wire[-1]["body"]
    finally:
        await bundle.aclose()


async def test_gemini_rejects_invalid_input_before_transport(wire: list[dict[str, Any]]) -> None:
    bundle = bundle_for("chat", "eu", "json")
    model = bundle.mdl
    question = {"role": "user", "content": "ask"}
    try:
        for limit in (-1, 2**31, True, 2.5):
            with pytest.raises(ValueError, match="int32"):
                await model.async_chat("", [question], {"max_tokens": limit})
            with pytest.raises(ValueError, match="int32"):
                _ = [text async for text in model.async_chat_streamly("", [question], {"max_output_tokens": limit})]
        for history in (
            [{"role": "system", "content": "only"}],
            [{"role": "system", "content": [{"type": "image_url", "image_url": {"url": "unused"}}]}, question],
        ):
            with pytest.raises(ValueError, match="Gemini"):
                model._chat(history)
            with pytest.raises(ValueError, match="Gemini"):
                list(model.chat_streamly("", history))
    finally:
        await bundle.aclose()
    assert not wire


async def test_vertex_image_chat_separates_system_and_user_media(wire: list[dict[str, Any]]) -> None:
    bundle = bundle_for("image2text", "eu", "json")
    history = [
        {"role": "system", "content": "base"},
        {"role": "user", "content": "ask"},
        {"role": "system", "content": [{"type": "text", "text": "second"}, {"type": "text", "text": "third"}]},
        {"role": "assistant", "content": "reply"},
    ]
    before = json.dumps(history)
    try:
        for limit in (0, 42, 2**31 - 1):
            options = {"max_output_tokens": limit}
            assert await bundle.async_chat("base", history, options, images=[IMAGE]) == "ok"
            assert [text async for text in bundle.async_chat_streamly("base", history, options, images=[IMAGE])] == ["one", "onetwo"]
            assert json.dumps(history) == before and options == {"max_output_tokens": limit}
            for request in wire[-2:]:
                body = request["body"]
                assert [part["text"] for part in body["systemInstruction"]["parts"]] == ["base", "second", "third"]
                assert body["generationConfig"]["maxOutputTokens"] == limit
                user, reply = body["contents"]
                assert user["role"] == "user" and reply == {"role": "model", "parts": [{"text": "reply"}]}
                question, photo = user["parts"]
                assert question == {"text": "ask"} and base64.urlsafe_b64decode(photo["inline_data"]["data"]) == IMAGE
        assert await bundle.async_chat("new", history[1:2], {}, images=[IMAGE]) == "ok"
        assert wire[-1]["body"]["systemInstruction"]["parts"] == [{"text": "new"}]
        assert "maxOutputTokens" not in wire[-1]["body"]["generationConfig"]
        assert len(wire) == 7
    finally:
        await bundle.aclose()


async def test_vertex_image_chat_rejects_invalid_system_and_limits_before_transport(wire: list[dict[str, Any]]) -> None:
    bundle = bundle_for("image2text", "eu", "json")
    question = {"role": "user", "content": "ask"}
    try:
        for messages, options in [
            ([{"role": "system", "content": [{"type": "image_url", "image_url": {"url": "unused"}}]}, question], {}),
            ([question], {"max_tokens": 2**31}),
            ([question], {"max_output_tokens": -1}),
            ([question], {"max_tokens": False}),
        ]:
            result, count = await bundle.mdl.async_chat("", messages, options, images=[IMAGE])
            assert "**ERROR**" in result and count == 0
            chunks = [chunk async for chunk in bundle.mdl.async_chat_streamly("", messages, options, images=[IMAGE])]
            assert "**ERROR**" in chunks[0] and chunks[-1] == 0
    finally:
        await bundle.aclose()
    assert not wire


@pytest.mark.parametrize("capability", ["chat", "image2text"])
async def test_vertex_metadata_usage_on_native_chat_and_final_stream_frame(wire: list[dict[str, Any]], capability: str) -> None:
    bundle = bundle_for(capability, "eu", "json", "gemini-usage")
    media = {"images": [IMAGE]} if capability == "image2text" else {}
    history = [{"role": "user", "content": "ask"}]
    try:
        answer, count = await bundle.mdl.async_chat("rules", history, {}, **media)
        assert answer == "answer"
        assert (count, count.prompt, count.completion, count.calls) == (20, 15, 5, 1)
        parts = [chunk async for chunk in bundle.mdl.async_chat_streamly("rules", history, {}, **media)]
        assert parts[:-1] == ["answer"]
        total = parts[-1]
        assert (total, total.prompt, total.completion, total.calls) == (20, 15, 5, 1)
        if capability == "chat":
            assert list(bundle.mdl.chat_streamly("rules", history, {})) == ["answer", 20]
        assert all("gemini-usage" in request["path"] for request in wire)
    finally:
        await bundle.aclose()


@pytest.mark.parametrize(("base", "version"), [("https://one.invalid/proxy", "v1beta"), ("https://two.invalid/gateway/v1/", "v1")])
async def test_registered_gemini_drivers_bind_instance_and_callable_id(monkeypatch: pytest.MonkeyPatch, base: str, version: str) -> None:
    from core.llm import ChatModel, EmbeddingModel
    from core.llm.cv import GeminiCV
    from tests.support.openai_http import intercept_chat

    operations: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.host == httpx.URL(base).host
        assert request.headers["x-goog-api-key"] == "controlled-token" and "controlled-token" not in str(request.url)
        path = base.rstrip("/").removesuffix("/v1").split(".invalid", 1)[1]
        prefix = f"{path}/{version}/models/"
        assert request.url.path.startswith(prefix)
        op = request.url.path.removeprefix(prefix)
        operations.append(op)
        if op == "embed-b:batchEmbedContents":
            return httpx.Response(200, json={"embeddings": [{"values": [1.0, 2.0]}]})
        assert op == "gemini-2.5-flash:generateContent"
        return httpx.Response(
            200,
            json={
                "candidates": [{"content": {"role": "model", "parts": [{"text": "answer"}]}, "finishReason": "STOP"}],
                "usageMetadata": {"promptTokenCount": 7, "candidatesTokenCount": 3, "totalTokenCount": 10},
            },
        )

    intercept_chat(monkeypatch, respond)
    chat = ChatModel["Gemini"]("controlled-token", "gemini-2.5-flash", base, provider="Gemini", max_retries=0)
    vision = GeminiCV("controlled-token", "gemini-2.5-flash", base_url=base)
    embedding = EmbeddingModel["Gemini"]("controlled-token", "embed-b", base_url=base)
    history = [{"role": "user", "content": "hello"}]
    try:
        assert await chat.async_chat("", history, {}) == ("answer", 10)
        assert await vision.async_chat("", history, {}, images=[IMAGE]) == ("answer", 10)
        vector, total = embedding.encode_queries("hello")
        assert vector.tolist() == [1.0, 2.0] and total > 0
        assert operations == ["gemini-2.5-flash:generateContent", "gemini-2.5-flash:generateContent", "embed-b:batchEmbedContents"]
    finally:
        for model in (vision, embedding):
            model.client.close()
            await model.client.aio.aclose()
