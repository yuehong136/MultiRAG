"""The base URLs Claude Code and Codex are pointed at, and the model list each reads there."""

from pathlib import Path

import httpx
from fastapi.testclient import TestClient

from api.model_gateway import clients
from api.model_gateway.pricing import PriceTable
from api.model_gateway.store import PublicModel
from tests.support.model_gateway_clients import CALLER_KEY, Recorder, ScriptedUpstream, gateway_app

AUTH = {"authorization": f"Bearer {CALLER_KEY}"}
MODELS = (
    PublicModel("qwen-plus", 1700000000, vision=True, provider="Tongyi-Qianwen", context_window=131072, max_output_tokens=16384, reasoning=True),
    PublicModel("qwen-long", 1700000000, provider="Tongyi-Qianwen", context_window=1000000, description="Long documents,\n  cheap."),
    PublicModel("gpt-next", 1700000000, provider="OpenAI"),
    PublicModel("text-embedding-v4", 1700000000, endpoints=("embedding",), provider="Tongyi-Qianwen"),
)


def _gateway() -> tuple[TestClient, Recorder]:
    recorder = Recorder()
    return TestClient(gateway_app(recorder, httpx.MockTransport(ScriptedUpstream(recorder, Path("."))), listed=MODELS)), recorder


def test_claude_code_is_listed_chat_models_under_ids_its_picker_keeps() -> None:
    """Claude Code drops a discovered id that contains neither "claude" nor "anthropic"."""
    client, _recorder = _gateway()

    with client:
        page = client.get("/claude-code/v1/models?limit=1000", headers=AUTH)

    assert page.status_code == 200 and page.headers["request-id"] == page.headers["x-request-id"]
    assert [(model["id"], model["display_name"], model["description"]) for model in page.json()["data"]] == [
        ("claude-code/qwen-plus", "qwen-plus", "Tongyi-Qianwen, 131K context, reads images"),
        # A million tokens of input is what Claude Code's own "[1m]" mark means.
        ("claude-code/qwen-long[1m]", "qwen-long", "Long documents, cheap."),
        ("claude-code/gpt-next", "gpt-next", "OpenAI"),
    ]
    assert page.json()["has_more"] is False and {model["type"] for model in page.json()["data"]} == {"model"}


def test_a_model_named_as_the_picker_listed_it_is_called_by_its_own_name() -> None:
    client, recorder = _gateway()
    request = {"model": "claude-code/qwen-long[1m]", "max_tokens": 64, "messages": [{"role": "user", "content": "hello"}]}

    with client:
        answer = client.post("/claude-code/v1/messages?beta=true", headers=AUTH, json=request)
        counted = client.post("/claude-code/v1/messages/count_tokens", headers=AUTH, json=request)
        plain = client.post("/claude-code/v1/messages", headers=AUTH, json=request | {"model": "qwen-plus"})

    assert answer.status_code == 200 and answer.json()["type"] == "message" and answer.headers["request-id"]
    assert counted.status_code == 200 and counted.json()["input_tokens"] > 0
    assert plain.status_code == 200
    assert [name for _kind, name in recorder.names] == ["qwen-long", "qwen-long", "qwen-plus"]
    assert [entry.model for entry in recorder.records] == ["qwen-long", "qwen-plus"]


def test_claude_codes_base_url_answers_errors_in_anthropics_envelope() -> None:
    client, _recorder = _gateway()

    with client:
        refused = client.get("/claude-code/v1/models")
        missing = client.post("/claude-code/v1/messages", headers=AUTH, json={"messages": []})

    assert (refused.status_code, refused.json()["type"], refused.json()["error"]["type"]) == (401, "error", "authentication_error")
    assert (missing.status_code, missing.json()["error"]["type"]) == (400, "invalid_request_error")


def test_names_outside_the_pickers_spelling_are_left_alone() -> None:
    assert clients.call_name("claude-code/qwen-plus") == "qwen-plus"
    assert clients.call_name("claude-code/qwen-long[1m]") == "qwen-long"
    assert clients.call_name("qwen-plus") == "qwen-plus"
    assert clients.call_name("claude-opus-5-5") == "claude-opus-5-5"


def test_codex_is_served_the_responses_api_on_its_own_base_url_and_no_catalog() -> None:
    """A catalog entry Codex accepts has to carry the model's whole base instructions; none is served until that is decided."""
    client, recorder = _gateway()

    with client:
        catalog = client.get("/codex/v1/models?client_version=0.172.0", headers=AUTH)
        answer = client.post("/codex/v1/responses", headers=AUTH, json={"model": "qwen-plus", "input": "hello"})

    assert (catalog.status_code, catalog.json()["error"]["code"]) == (404, "not_found")
    assert answer.status_code == 200 and answer.json()["object"] == "response"
    assert [(entry.endpoint, entry.model) for entry in recorder.records] == [("responses", "qwen-plus")]


def test_the_price_table_says_what_a_listed_model_takes() -> None:
    table = PriceTable(
        {
            "dashscope/qwen-plus": {"litellm_provider": "dashscope", "max_input_tokens": 129024, "max_output_tokens": 16384, "supports_reasoning": True},
            "dashscope/qwen-old": {"litellm_provider": "dashscope", "max_tokens": 8000},
        }
    )

    assert table.limits("Tongyi-Qianwen", "qwen-plus") == (129024, 16384) and table.supports_reasoning("Tongyi-Qianwen", "qwen-plus")
    assert table.limits("Tongyi-Qianwen", "qwen-old") == (8000, None) and not table.supports_reasoning("Tongyi-Qianwen", "qwen-old")
    assert table.limits("Tongyi-Qianwen", "qwen-unlisted") == (None, None) and not table.supports_reasoning("Tongyi-Qianwen", "qwen-unlisted")
