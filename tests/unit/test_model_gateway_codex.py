"""The model catalog Codex asks its provider for at startup."""

import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from api.model_gateway import codex
from api.model_gateway.codex import CodexReleases, Release
from api.model_gateway.store import PublicModel
from tests.support.model_gateway_clients import CALLER_KEY, CODEX_RELEASE_HOST, STAND_IN_INSTRUCTIONS, Recorder, ScriptedUpstream, gateway_app

AUTH = {"authorization": f"Bearer {CALLER_KEY}"}
MODELS = (
    PublicModel("qwen-plus", 1700000000, vision=True, provider="Tongyi-Qianwen", context_window=131072, reasoning=True, upstream_name="qwen-plus"),
    PublicModel("qwen-long", 1700000000, provider="Tongyi-Qianwen", description="Long documents,\n  cheap.", upstream_name="qwen-long"),
    # A model the release knows, called by another name here, and a model of another provider that only shares its name.
    PublicModel("fast", 1700000000, provider="OpenAI", upstream_name="gpt-stock"),
    PublicModel("gpt-stock", 1700000000, provider="Tongyi-Qianwen", upstream_name="gpt-stock"),
    PublicModel("text-embedding-v4", 1700000000, endpoints=("embedding",), provider="Tongyi-Qianwen"),
)
# What Codex 0.172.0 refuses an entry without (``ModelInfo`` fields with no default), besides the instructions.
_REQUIRED = {"slug", "display_name", "supported_reasoning_levels", "shell_type", "visibility", "supported_in_api", "priority", "support_verbosity", "truncation_policy", "experimental_supported_tools"}


class Source:
    """The scripted upstream, counting how often the release files are read."""

    def __init__(self, recorder: Recorder) -> None:
        self._upstream = ScriptedUpstream(recorder, Path("."))
        self.read: list[str] = []

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == CODEX_RELEASE_HOST:
            self.read.append(request.url.path)
            # Nothing of the caller goes to the source.
            assert "authorization" not in request.headers and "x-request-id" not in request.headers
        return await self._upstream(request)


def _gateway(**settings: str) -> tuple[TestClient, Source]:
    recorder = Recorder()
    source = Source(recorder)
    return TestClient(gateway_app(recorder, httpx.MockTransport(source), listed=MODELS, **settings)), source


def test_codex_is_served_a_catalog_built_from_its_own_release() -> None:
    client, source = _gateway()

    with client:
        first = client.get("/codex/v1/models?client_version=0.172.0", headers=AUTH)
        again = client.get("/codex/v1/models?client_version=0.172.0", headers=AUTH)

    assert first.status_code == 200 and again.json() == first.json()
    # Read once per release, from that release's tag.
    assert sorted(source.read) == ["/openai/codex/rust-v0.172.0/codex-rs/models-manager/models.json", "/openai/codex/rust-v0.172.0/codex-rs/models-manager/prompt.md"]
    plus, long, own, namesake = first.json()["models"]
    assert [entry["slug"] for entry in (plus, long, own, namesake)] == ["qwen-plus", "qwen-long", "fast", "gpt-stock"] and [entry["priority"] for entry in (plus, long, own, namesake)] == [0, 1, 2, 3]
    for entry in (plus, long, own, namesake):
        assert _REQUIRED <= set(entry) and entry["base_instructions"] and (entry["visibility"], entry["supported_in_api"], entry["upgrade"]) == ("list", True, None)

    # A model Codex does not know: the release's default instructions around what the gateway knows of it.
    assert plus["base_instructions"] == STAND_IN_INSTRUCTIONS and plus["description"] == "Tongyi-Qianwen, 131K context"
    assert [level["effort"] for level in plus["supported_reasoning_levels"]] == ["low", "medium", "high"] and plus["default_reasoning_level"] == "medium"
    assert (plus["context_window"], plus["input_modalities"], plus["shell_type"], plus["apply_patch_tool_type"]) == (131072, ["text", "image"], "unified_exec", None)
    # Nothing is claimed that is not known, and what Codex does by default (asking for reasoning summaries) is left to it.
    assert long["supported_reasoning_levels"] == [] and "default_reasoning_level" not in long and "context_window" not in long
    assert "supports_reasoning_summary_parameter" not in long and "supports_reasoning_summary_parameter" not in plus
    assert long["description"] == "Long documents, cheap." and long["input_modalities"] == ["text"]

    # A model Codex knows keeps what the release says of it, under the name it is called by here.
    assert (own["display_name"], own["base_instructions"], own["apply_patch_tool_type"], own["context_window"]) == ("fast", "Instructions the release wrote for gpt-stock.", "freeform", 272000)
    assert [level["effort"] for level in own["supported_reasoning_levels"]] == ["medium", "high"] and own["default_verbosity"] == "low"
    # The same name from another provider is another model.
    assert namesake["base_instructions"] == STAND_IN_INSTRUCTIONS and namesake["apply_patch_tool_type"] is None


def test_the_catalog_lists_only_models_that_answer_the_responses_api() -> None:
    """Codex speaks Responses: every OpenAI-protocol chat model answers it, a model on the Anthropic protocol does not."""
    models = [
        PublicModel("deepseek-chat", 1700000000, provider="DeepSeek"),
        PublicModel("claude-native", 1700000000, provider="Anthropic"),
        PublicModel("qwen-max", 1700000000, provider="Tongyi-Qianwen"),
    ]

    listed = codex.catalog(models, Release("Instructions.\n", {}))["models"]

    assert [(entry["slug"], entry["priority"]) for entry in listed] == [("deepseek-chat", 0), ("qwen-max", 1)]


@pytest.mark.parametrize("query", ["?client_version=0.0.1", "?client_version=latest", "?client_version=../../etc", ""])
def test_there_is_no_catalog_when_the_release_cannot_be_read(query: str) -> None:
    """Codex then goes on with the defaults it has for a model it does not know."""
    client, source = _gateway()

    with client:
        answers = [client.get(f"/codex/v1/models{query}", headers=AUTH) for _ in range(2)]
        unauthenticated = client.get(f"/codex/v1/models{query}")

    assert [(answer.status_code, answer.json()["error"]["code"]) for answer in answers] == [(404, "not_found")] * 2
    assert unauthenticated.status_code == 401
    # A release that could not be read is not asked for again at once, and a name that is no release is never asked for.
    assert len(source.read) == (2 if query == "?client_version=0.0.1" else 0)


def test_an_empty_source_turns_the_catalog_off() -> None:
    client, source = _gateway(codex_release_files_url="")

    with client:
        answer = client.get("/codex/v1/models?client_version=0.172.0", headers=AUTH)

    assert answer.status_code == 404 and source.read == []


async def test_release_files_can_come_from_a_directory_the_operator_filled(tmp_path: Path) -> None:
    folder = tmp_path / "0.172.0"
    folder.mkdir()
    (folder / "prompt.md").write_text("Local instructions.\n", encoding="utf-8")
    (folder / "models.json").write_text(json.dumps({"models": [{"slug": "gpt-local"}]}), encoding="utf-8")

    async with httpx.AsyncClient() as client:
        releases = CodexReleases(client, str(tmp_path / "{version}" / "{file}"))
        found, missing = await releases.release("0.172.0"), await releases.release("0.171.0")

    assert found == Release("Local instructions.\n", {"gpt-local": {"slug": "gpt-local"}}) and missing is None


async def test_invented_releases_do_not_make_the_gateway_ask_the_source_without_end() -> None:
    asked: list[str] = []

    def source(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.path)
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(source)) as client:
        releases = CodexReleases(client, "https://files.test/{version}/{file}")
        found = [await releases.release(f"9.9.{patch}") for patch in range(20)]

    assert found == [None] * 20
    # Two files for each of the releases started within the minute's allowance.
    assert len(asked) == 12


def test_a_catalog_stays_within_the_size_older_releases_accept() -> None:
    release = Release("x" * 21000, {})
    models = [PublicModel(f"model-{number}", 1700000000, provider="Tongyi-Qianwen") for number in range(100)]

    body = json.dumps(codex.catalog(models, release)).encode()

    assert len(body) <= 1_000_000 and 40 < len(json.loads(body)["models"]) < 100
    assert codex.catalog([], release) == {"models": []}
