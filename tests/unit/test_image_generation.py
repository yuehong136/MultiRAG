"""Image generation inside the platform: the driver, the Agent tool, images from MCP tools, the connection check."""

import base64
import json
from datetime import UTC, datetime
from io import BytesIO
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx2
import pytest
from fastapi.testclient import TestClient
from openai import APIStatusError, AsyncOpenAI, BadRequestError
from PIL import Image

import agent.tools.image_generation as tool_module
import api.db.services.llm_service as llm_service
import core.llm.image_generation as driver_module
from agent.canvas import Canvas
from agent.component.agent_with_tools import Agent
from agent.tools.base import LLMToolPluginCallSession
from agent.tools.image_generation import ImageGeneration, ImageGenerationParam, runtime_image_url, runtime_images_context
from api.db.db_models import TenantModel, TenantModelInstance, TenantModelProvider
from api.db.model_contract import MODEL_TYPE_BITS, ModelRegistration
from api.db.services import document_image_service, model_provider_service
from api.db.services.file_service import RuntimeAttachmentError
from api.db.services.provider_verification import verify_model
from api.db.services.tenant_llm_service import PreparedTenantLLM
from api.identity.principal import AuthenticatedActor, AuthenticationContext, AuthenticationSource, IdentityAssurance, Principal, TenantMembershipEvidence, build_principal_from_authenticated_actor
from common import resources, settings
from common.app_config import get_factory_llm_infos
from common.mcp_tool_call_conn import MCPToolCallSession
from core.llm import ImageGenerationModel
from core.llm.image_generation import GeneratedImage, ImageRefusedError, ImageRequestError, ImageResult, InputImage, OpenAIImage, VolcEngineImage, image_mime_type
from mcp.types import CallToolResult, ImageContent, TextContent

PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 32
JPEG = b"\xff\xd8\xff\xe0" + b"\0" * 32
WEBP = b"RIFF\x24\x00\x00\x00WEBP" + b"\0" * 32
OWNER = "a" * 32
FIRST, SECOND = "1" * 32, "2" * 32
USAGE = {"input_tokens": 15, "output_tokens": 824, "total_tokens": 839, "input_tokens_details": {"text_tokens": 15, "image_tokens": 0}}


def _principal(owner: str) -> Principal:
    return build_principal_from_authenticated_actor(
        actor=AuthenticatedActor(platform_user_id=owner),
        membership=TenantMembershipEvidence(platform_user_id=owner, tenant_id=owner),
        authentication=AuthenticationContext(source=AuthenticationSource.WEB_SESSION, assurance=IdentityAssurance.AUTHENTICATED, validated_at=datetime.now(UTC)),
    )


def _driver(monkeypatch: pytest.MonkeyPatch, handler: Any) -> OpenAIImage:
    """The real driver and SDK over a transport that answers in place of OpenAI."""

    def client(**options: Any) -> AsyncOpenAI:
        return AsyncOpenAI(**options, http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler)))

    monkeypatch.setattr(driver_module, "AsyncOpenAI", client)
    return OpenAIImage("synthetic-key", "gpt-image-2", "https://api.openai.test/v1")


def _answer(*images: bytes, usage: dict[str, Any] | None = USAGE) -> httpx2.Response:
    body: dict[str, Any] = {"created": 1, "data": [{"b64_json": base64.b64encode(image).decode()} for image in images]}
    if usage is not None:
        body["usage"] = usage
    return httpx2.Response(200, json=body)


def test_the_image_format_is_told_from_the_bytes() -> None:
    assert [image_mime_type(data) for data in (PNG, JPEG, WEBP, b"GIF89a", b"")] == ["image/png", "image/jpeg", "image/webp", None, None]


def test_openai_is_the_registered_image_generation_driver() -> None:
    assert ImageGenerationModel["OpenAI"] is OpenAIImage


def test_the_openai_driver_says_which_parameters_its_models_take() -> None:
    declared = OpenAIImage.PARAMETERS

    assert list(declared) == ["size", "quality", "background", "output_format", "output_compression", "moderation", "n"]
    assert all(schema["type"] in {"string", "integer"} and schema["description"] for schema in declared.values())
    # Sizes and qualities grow with the models: the usual values are suggestions, not the only ones.
    assert "enum" not in declared["size"] and "1024x1024" in declared["size"]["examples"]
    assert "enum" not in declared["quality"] and {"low", "max"} <= set(declared["quality"]["examples"])
    assert declared["background"]["enum"] == ["auto", "transparent", "opaque"]
    assert declared["output_format"]["enum"] == ["png", "jpeg", "webp"]
    assert (declared["output_compression"]["minimum"], declared["output_compression"]["maximum"]) == (0, 100)
    assert OpenAIImage.PER_REQUEST == ("size", "quality", "background")
    assert OpenAIImage.PROBE_PARAMS.keys() <= declared.keys()


async def test_a_prompt_alone_is_a_generation_with_the_providers_own_parameters(monkeypatch: pytest.MonkeyPatch) -> None:
    requests: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return _answer(PNG, JPEG)

    result = await _driver(monkeypatch, handler).async_generate("a red kite", size="1536x1024", quality="low", n=2)

    assert requests[0].url == "https://api.openai.test/v1/images/generations"
    assert requests[0].headers["authorization"] == "Bearer synthetic-key"
    assert json.loads(requests[0].content) == {"model": "gpt-image-2", "prompt": "a red kite", "size": "1536x1024", "quality": "low", "n": 2}
    assert result.images == [GeneratedImage(PNG, "image/png"), GeneratedImage(JPEG, "image/jpeg")]
    assert result.usage == USAGE
    assert result.total_tokens == 839


async def test_given_images_make_the_same_call_an_edit(monkeypatch: pytest.MonkeyPatch) -> None:
    requests: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return _answer(WEBP, usage=None)

    result = await _driver(monkeypatch, handler).async_generate("make it night", [InputImage(PNG, "image/png", "photo.png"), InputImage(JPEG, "image/jpeg", "logo.jpg")], quality="low")

    request = requests[0]
    assert request.url == "https://api.openai.test/v1/images/edits"
    assert request.headers["content-type"].startswith("multipart/form-data")
    body = request.content
    assert b'filename="photo.png"' in body and b'filename="logo.jpg"' in body
    assert PNG in body and JPEG in body
    assert b"make it night" in body and b"gpt-image-2" in body
    assert result.images == [GeneratedImage(WEBP, "image/webp")]
    assert result.usage == {}
    assert result.total_tokens == 0


async def test_every_declared_parameter_may_be_set_whether_the_call_generates_or_edits(monkeypatch: pytest.MonkeyPatch) -> None:
    requests: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return _answer(PNG)

    # What a builder may fix on the tool: one value for each parameter the driver declares.
    chosen = {"size": "1024x1024", "quality": "high", "background": "opaque", "output_format": "jpeg", "output_compression": 80, "moderation": "low", "n": 2}
    assert chosen.keys() == OpenAIImage.PARAMETERS.keys()
    driver = _driver(monkeypatch, handler)

    await driver.async_generate("a red kite", **chosen)
    await driver.async_generate("make it night", [InputImage(PNG, "image/png", "photo.png")], **chosen)

    generation, edit = requests
    assert generation.url == "https://api.openai.test/v1/images/generations"
    assert json.loads(generation.content) == {"model": "gpt-image-2", "prompt": "a red kite", **chosen}
    # The SDK's ``images.edit`` takes no moderation level: the edit is made with every other setting.
    assert edit.url == "https://api.openai.test/v1/images/edits"
    sent = {name for name in OpenAIImage.PARAMETERS if f'name="{name}"'.encode() in edit.content}
    assert sent == OpenAIImage.PARAMETERS.keys() - OpenAIImage.GENERATION_ONLY == chosen.keys() - {"moderation"}


@pytest.mark.parametrize(
    "answer", [httpx2.Response(200, json={"created": 1, "data": []}), httpx2.Response(200, json={"created": 1, "data": [{"b64_json": base64.b64encode(b"not an image").decode()}]})]
)
async def test_an_answer_without_an_image_is_a_failure(monkeypatch: pytest.MonkeyPatch, answer: httpx2.Response) -> None:
    with pytest.raises(ValueError, match="without an image"):
        await _driver(monkeypatch, lambda _request: answer).async_generate("a red kite")


# What OpenAI answered a refused request with on 2026-12-15, less the request ID.
REFUSAL = {
    "error": {
        "message": "Your request was rejected by the safety system. safety_violations=[sexual].",
        "type": "image_generation_user_error",
        "param": None,
        "code": "moderation_blocked",
        "moderation_details": {"moderation_stage": "output", "categories": ["sexual"]},
    }
}


async def test_a_request_the_safety_system_refuses_is_told_apart_from_other_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ImageRefusedError, match="rejected by the safety system") as refused:
        await _driver(monkeypatch, lambda _request: httpx2.Response(400, json=REFUSAL)).async_generate("a red kite")
    assert refused.value.stage == "output"

    other = {"error": {"message": "Invalid size", "type": "invalid_request_error", "param": "size", "code": "invalid_value"}}
    with pytest.raises(BadRequestError, match="Invalid size"):
        await _driver(monkeypatch, lambda _request: httpx2.Response(400, json=other)).async_generate("a red kite", size="1x1")


class _Bundle:
    def __init__(self, result: ImageResult | Exception) -> None:
        self.result = result
        self.calls: list[tuple[str, list[InputImage], dict[str, Any]]] = []
        self.closed = 0

    async def async_generate_image(self, prompt: str, images: list[InputImage] | None = None, *, usage_context: Any, **params: Any) -> ImageResult:
        self.usage_context = usage_context
        self.calls.append((prompt, list(images or []), params))
        if isinstance(self.result, Exception):
            raise self.result
        return self.result

    async def aclose(self) -> None:
        self.closed += 1


class _Files:
    """The owner's runtime files, standing in for object storage."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, existing: dict[str, tuple[str, str, bytes]] | None = None) -> None:
        self.files = dict(existing or {})
        self.stored: list[tuple[str, str, bytes, str]] = []
        self.origins: list[dict[str, Any] | None] = []
        service = tool_module.FileService
        monkeypatch.setattr(service, "store_runtime_file", self.store)
        monkeypatch.setattr(service, "resolve_runtime_uploads", self.resolve)
        monkeypatch.setattr(service, "get_blob", lambda owner_id, file_id: self.files[file_id][2] if owner_id == OWNER else None)

    def store(self, owner_id: str, filename: str, blob: bytes, mime_type: str, origin: dict[str, Any] | None = None) -> dict[str, Any]:
        file_id = f"{len(self.stored) + 1:x}" * 32
        self.stored.append((owner_id, filename, blob, mime_type))
        self.origins.append(origin)
        self.files[file_id] = (filename, mime_type, blob)
        return {"id": file_id, "name": filename, "mime_type": mime_type, "size": len(blob)}

    async def resolve(self, owner_id: str, file_ids: list[str]) -> list[dict[str, Any]]:
        if owner_id != OWNER or any(file_id not in self.files for file_id in file_ids):
            raise RuntimeAttachmentError("Attachment is missing or unavailable to this user.")
        return [{"id": file_id, "name": self.files[file_id][0], "mime_type": self.files[file_id][1]} for file_id in dict.fromkeys(file_ids)]


class _RunCanvas(SimpleNamespace):
    """What a tool that makes files uses of its Canvas: whose they are, which run made them, and the run's own note of them."""

    _id = "agent"
    artifact_session_id: str | None = "session"
    _run_context: Any = None
    task_id = "run"
    get_run_context = Canvas.get_run_context
    keep_run_file = Canvas.keep_run_file
    run_file_origin = Canvas.run_file_origin


# A run made with the owner's credential alone, as a share link's are.
MADE_IN = {"agent_id": "agent", "session_id": "session", "has_principal": False}


def _tool(monkeypatch: pytest.MonkeyPatch, bundle: _Bundle, params: dict[str, Any] | None = None, file_refs: list[Any] | None = None) -> ImageGeneration:
    tool = object.__new__(ImageGeneration)
    tool._id = "image"
    tool._param = ImageGenerationParam()
    tool._param.llm_id = "model-id"
    tool._param.params = params or {}
    tool._canvas = _RunCanvas(artifact_owner_id=OWNER, run_files=[], globals={"sys.file_refs": file_refs or []}, is_canceled=lambda: False, get_tenant_id=lambda: "tenant")
    monkeypatch.setattr(tool, "_load_model", lambda: bundle)
    monkeypatch.setattr(tool, "_resolve_image_model", lambda: ("OpenAI", "gpt-image-2.6-sunburst"))
    return tool


def test_the_tool_asks_the_model_for_a_prompt_and_optional_file_ids() -> None:
    function = ImageGenerationParam().get_meta()["function"]

    assert function["name"] == "image_generation"
    assert function["parameters"]["required"] == ["prompt"]
    assert set(function["parameters"]["properties"]) == {"prompt", "image_ids"}
    # An array schema needs its item type to be accepted by OpenAI and Gemini.
    assert function["parameters"]["properties"]["image_ids"]["items"] == {"type": "string"}


def test_the_model_may_decide_the_per_request_parameters_the_tool_leaves_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    tool = _tool(monkeypatch, _Bundle(ImageResult([])), {"quality": "low", "size": ""})

    parameters = tool.get_meta()["function"]["parameters"]

    assert set(parameters["properties"]) == {"prompt", "image_ids", "size", "background", "mask_file_id"}
    assert parameters["required"] == ["prompt"]
    assert parameters["properties"]["background"] == {"type": "string", "description": OpenAIImage.PARAMETERS["background"]["description"], "enum": ["auto", "transparent", "opaque"]}
    # Only what every tool schema may carry goes to the model: the usual sizes are in the description.
    assert set(parameters["properties"]["size"]) == {"type", "description"} and "1536x1024" in parameters["properties"]["size"]["description"]


async def test_what_the_model_chose_is_sent_and_what_the_tool_sets_is_not_overridden(monkeypatch: pytest.MonkeyPatch) -> None:
    _Files(monkeypatch)
    bundle = _Bundle(ImageResult([GeneratedImage(PNG, "image/png")]))
    tool = _tool(monkeypatch, bundle, {"quality": "low", "n": 2})

    await tool.invoke_async(prompt="a poster", size="1536x1024", quality="max", background="", output_format="jpeg")

    # quality is the builder's, an empty background is left to the image model, output_format is not per-request.
    assert bundle.calls == [("a poster", [], {"size": "1536x1024", "quality": "low", "n": 2})]
    assert bundle.usage_context.actor_id is None and bundle.usage_context.run_id == "run"
    assert tool.error() is None


@pytest.mark.parametrize("provider", [LookupError("Model reference is unavailable"), ValueError("Model Name is required"), "Anthropic"])
def test_without_a_model_with_a_driver_the_tool_offers_nothing_to_decide(monkeypatch: pytest.MonkeyPatch, provider: Exception | str) -> None:
    tool = _tool(monkeypatch, _Bundle(ImageResult([])))

    def resolve() -> tuple[str, str]:
        if isinstance(provider, Exception):
            raise provider
        return provider, "painter"

    monkeypatch.setattr(tool, "_resolve_image_model", resolve)

    assert set(tool.get_meta()["function"]["parameters"]["properties"]) == {"prompt", "image_ids"}


def test_a_listed_image_generation_model_says_which_parameters_its_driver_takes(monkeypatch: pytest.MonkeyPatch, client: TestClient) -> None:
    def row(index: int, name: str, capability: str, provider: str) -> tuple[TenantModel, TenantModelInstance, TenantModelProvider]:
        return (
            TenantModel(id=f"{index:032x}", model_name=name, model_type=MODEL_TYPE_BITS[capability], status="active", extra={}),
            TenantModelInstance(id="b" * 32, instance_name="first", api_key="fixture", status="active"),
            TenantModelProvider(id="c" * 32, provider_name=provider, status="active"),
        )

    rows = [
        row(1, "gpt-image-2.6-sunburst", "image_generation", "OpenAI"),
        row(2, "gpt-6-luna", "chat", "OpenAI"),
        row(3, "painter", "image_generation", "Anthropic"),
        row(4, "doubao-seedream-5-5-261028", "image_generation", "VolcEngine"),
        row(5, "doubao-seedream-4-0-20260415", "image_generation", "VolcEngine"),
        row(6, "doubao-seedream-5-0-pro-260628", "image_generation", "VolcEngine"),
        row(7, "doubao-seedream-5-0-flash-260915", "image_generation", "VolcEngine"),
        row(8, "ep-alias", "image_generation", "VolcEngine"),
    ]
    repair = AsyncMock(return_value=False)
    monkeypatch.setattr(model_provider_service, "repair_missing_model_types", repair)
    monkeypatch.setattr(model_provider_service, "models_for_owner", AsyncMock(return_value=rows))
    monkeypatch.setattr(model_provider_service, "inventory_owner_name", AsyncMock(return_value="fixture"))

    response = client.get("/api/v1/models")
    repair.assert_awaited_once()
    assert repair.await_args.args[1] == "user-unit" and repair.await_args.kwargs == {"instance_id": None}

    assert response.status_code == 200, response.text
    items = {item["name"]: item for item in response.json()["data"]["items"]}
    assert items["gpt-image-2.6-sunburst"]["image_generation"] == {
        "layout_background": True,
        "edit_modes": ["whole", "markup", "mask"],
        "parameters": OpenAIImage.PARAMETERS,
        "per_request": ["size", "quality", "background"],
        "per_request_unless": [],
        "mask_encoding": "alpha",
        "max_references": 16,
        "size_limits": {"presets": ["auto"], "min_pixels": 655360, "max_pixels": 8294400, "max_ratio": 3, "step": 16, "max_edge": 3840},
    }
    assert "image_generation" not in items["gpt-6-luna"]
    # A provider no driver serves yet still lists its model, with nothing to set.
    assert items["painter"]["image_generation"] == {"parameters": {}, "per_request": [], "per_request_unless": [], "max_references": 0}
    # Seedream's switch to another kind of call is listed, for a form to say what then stays the builder's.
    references = {"mime_types": ["image/png", "image/jpeg", "image/webp"], "max_bytes": 30 * 1024 * 1024, "min_pixels": 196, "min_edge": 15, "max_pixels": 36_000_000, "max_ratio": 16}
    assert items["doubao-seedream-5-5-261028"]["image_generation"] == {
        "layout_background": True,
        "edit_modes": ["whole"],
        "reference_limits": references,
        "parameters": VolcEngineImage.PARAMETERS,
        "per_request": ["size", "background"],
        "per_request_unless": ["layer_decomposition"],
        "max_references": 10,
        "size_limits": {"presets": ["1K", "1.5K", "2K"], "min_pixels": 921600, "max_pixels": 8294400, "max_ratio": 16, "step": 1, "max_edge": None},
        "layer_limits": {
            "sizes": ["1K", "1.5K", "2K", "auto"],
            "max_outputs": 100,
            "default_max_outputs": 30,
            "reference": {**references, "mime_types": ["image/png", "image/jpeg"], "min_pixels": 262144},
        },
    }
    legacy = items["doubao-seedream-4-0-20260415"]["image_generation"]
    assert legacy["max_references"] == 14 and legacy["per_request"] == ["size"] and not legacy["per_request_unless"]
    assert not (legacy["parameters"].keys() & {"layer_decomposition", "layer_decomposition_options", "background", "output_format"})
    for name in ("doubao-seedream-5-0-flash-260915", "doubao-seedream-5-0-pro-260628"):
        spec = items[name]["image_generation"]
        assert spec["layer_limits"]["max_outputs"] == 17 and "layer_decomposition" in spec["parameters"]
        assert "layer_decomposition_options" not in spec["parameters"] and spec["transparent_requires_reference"]
        assert spec["size_limits"]["max_pixels"] == 4624220
    assert "layer_decomposition" not in items["ep-alias"]["image_generation"]["parameters"]
    assert all("layout_background" not in items[name]["image_generation"] for name in ("ep-alias", "doubao-seedream-4-0-20260415", "doubao-seedream-5-0-pro-260628"))


async def test_a_generated_image_becomes_a_file_of_the_user_and_the_model_gets_only_its_id(monkeypatch: pytest.MonkeyPatch) -> None:
    files = _Files(monkeypatch)
    bundle = _Bundle(ImageResult([GeneratedImage(PNG, "image/png")], USAGE))
    tool = _tool(monkeypatch, bundle, {"size": "1024x1024", "quality": "low", "background": "", "moderation": None})

    answer = await tool.invoke_async(prompt="a red kite")

    assert bundle.calls == [("a red kite", [], {"size": "1024x1024", "quality": "low"})]
    assert bundle.closed == 1
    assert files.stored == [(OWNER, "image-1.png", PNG, "image/png")]
    # Written with the file: what a viewer of this shared run is later let read it by.
    assert files.origins == [MADE_IN]
    assert tool.output("_ARTIFACTS") == [{"id": FIRST, "name": "image-1.png", "url": runtime_image_url(FIRST), "mime_type": "image/png", "size": len(PNG)}]
    # The run notes whose file it made, for the session that will show it and one day remove it.
    assert tool._canvas.run_files == [{"id": FIRST, "name": "image-1.png", "mime_type": "image/png", "size": len(PNG), "created_by": OWNER}]
    assert runtime_image_url(FIRST) == f"/api/v1/documents/runtime/{FIRST}/image"
    assert FIRST in answer and "generated" in answer
    assert base64.b64encode(PNG).decode() not in answer
    assert tool.error() is None


def _events_of(tool: ImageGeneration) -> tuple[LLMToolPluginCallSession, list[tuple[str, dict[str, Any]]]]:
    events: list[tuple[str, dict[str, Any]]] = []
    session = LLMToolPluginCallSession({"image_generation_0": tool}, lambda *args, **kwargs: None, emit=lambda event, data: events.append((event, data)), component_id="Agent:one")  # type: ignore[arg-type]
    return session, events


@pytest.mark.parametrize(
    ("fixed", "arguments", "expected"),
    [
        ({}, {"prompt": "a kite"}, {"type": "image", "count": 1}),
        ({}, {"prompt": "a kite", "size": "1536x1024"}, {"type": "image", "count": 1, "size": "1536x1024"}),
        ({"n": 2, "size": "1024x1024"}, {"prompt": "a kite", "size": "1536x1024"}, {"type": "image", "count": 2, "size": "1024x1024"}),
        ({"n": "many"}, {"prompt": "a kite", "size": "auto"}, {"type": "image", "count": 1}),
    ],
)
def test_a_call_says_how_many_images_of_which_size_it_is_about_to_make(monkeypatch: pytest.MonkeyPatch, fixed: dict[str, Any], arguments: dict[str, Any], expected: dict[str, Any]) -> None:
    tool = _tool(monkeypatch, _Bundle(ImageResult([GeneratedImage(PNG, "image/png")], USAGE)), fixed)

    assert tool.expected_output(**arguments) == expected


async def test_the_images_leave_with_the_result_of_the_call_that_made_them(monkeypatch: pytest.MonkeyPatch) -> None:
    _Files(monkeypatch)
    tool = _tool(monkeypatch, _Bundle(ImageResult([GeneratedImage(PNG, "image/png"), GeneratedImage(JPEG, "image/jpeg")], USAGE)), {"n": 2})
    session, events = _events_of(tool)

    await session.tool_call_async("image_generation_0", {"prompt": "a red kite", "size": "1536x1024"})
    await session.tool_call_async("image_generation_0", {"prompt": "a green kite"})

    (_, first_call), (_, first), (_, second_call), (_, second) = events
    assert first_call["tool_type"] == "ImageGeneration" and first_call["expected_output"] == {"type": "image", "count": 2, "size": "1536x1024"}
    assert first["status"] == "completed" and [file["name"] for file in first["files"]] == ["image-1.png", "image-2.jpg"]
    assert first["files"][0] == {"id": FIRST, "name": "image-1.png", "url": runtime_image_url(FIRST), "mime_type": "image/png", "size": len(PNG)}
    # Each result carries the images of its own call; the tool's output keeps every image of the run.
    assert second["call_id"] == second_call["call_id"] != first["call_id"]
    assert [file["name"] for file in second["files"]] == ["image-3.png", "image-4.jpg"]
    assert len(tool.output("_ARTIFACTS")) == 4


async def test_a_refused_request_is_a_failed_call_the_model_is_told_not_to_repeat(monkeypatch: pytest.MonkeyPatch) -> None:
    files = _Files(monkeypatch)
    bundle = _Bundle(ImageRefusedError("Your request was rejected by the safety system.", "output"))
    tool = _tool(monkeypatch, bundle)
    session, events = _events_of(tool)

    answer = await session.tool_call_async("image_generation_0", {"prompt": "something the provider refuses"})

    assert "Do not call this tool again" in answer and "refused" in answer
    # The provider's wording is for the builder's trace, not for the model to argue with.
    assert "safety system refused" in answer and "rejected by the safety system" not in answer
    ended = events[-1][1]
    assert (ended["status"], ended["error_code"], ended["error"]) == ("failed", "moderation_blocked", "Your request was rejected by the safety system.")
    assert "files" not in ended and files.stored == [] and not tool.output("_ARTIFACTS")
    assert bundle.closed == 1


@pytest.mark.parametrize("fixed", [{"extra_headers": {"Authorization": "untrusted"}}, {"usage_context": "chat"}, {"mask": "url"}, {"n": 99}])
async def test_tool_parameters_cannot_override_transport_attribution_or_file_selection(monkeypatch: pytest.MonkeyPatch, fixed: dict[str, Any]) -> None:
    bundle = _Bundle(ImageResult([]))
    tool = _tool(monkeypatch, bundle, fixed)
    assert "Invalid image generation parameters" in await tool.invoke_async(prompt="a kite")
    assert bundle.calls == []


async def test_file_ids_turn_the_call_into_an_edit_of_those_images(monkeypatch: pytest.MonkeyPatch) -> None:
    files = _Files(monkeypatch, {"c" * 32: ("photo.jpg", "image/jpeg", JPEG)})
    bundle = _Bundle(ImageResult([GeneratedImage(WEBP, "image/webp")]))
    tool = _tool(monkeypatch, bundle)

    answer = await tool.invoke_async(prompt="make it night", image_ids=["c" * 32])

    assert bundle.calls == [("make it night", [InputImage(JPEG, "image/jpeg", "photo.jpg")], {})]
    assert files.stored == [(OWNER, "image-1.webp", WEBP, "image/webp")]
    assert "edited" in answer


async def test_every_image_of_a_run_is_shown_and_an_earlier_one_can_be_edited_by_its_id(monkeypatch: pytest.MonkeyPatch) -> None:
    _Files(monkeypatch)
    bundle = _Bundle(ImageResult([GeneratedImage(PNG, "image/png")]))
    tool = _tool(monkeypatch, bundle)

    await tool.invoke_async(prompt="a red kite")
    await tool.invoke_async(prompt="add a tail", image_ids=[FIRST])

    assert bundle.calls[1] == ("add a tail", [InputImage(PNG, "image/png", "image-1.png")], {})
    assert [artifact["id"] for artifact in tool.output("_ARTIFACTS")] == [FIRST, SECOND]
    assert [artifact["name"] for artifact in tool.output("_ARTIFACTS")] == ["image-1.png", "image-2.png"]


@pytest.mark.parametrize(
    ("image_ids", "message"),
    [
        (["../etc/passwd"], "32 lowercase hexadecimal"),
        (["f" * 32], "does not exist or does not belong"),
        (["d" * 32], "not a PNG, JPEG or WebP image"),
    ],
)
async def test_an_unusable_file_id_is_told_to_the_model_and_nothing_is_generated(monkeypatch: pytest.MonkeyPatch, image_ids: list[str], message: str) -> None:
    files = _Files(monkeypatch, {"d" * 32: ("notes.txt", "text/plain", b"plain text")})
    bundle = _Bundle(ImageResult([GeneratedImage(PNG, "image/png")]))
    tool = _tool(monkeypatch, bundle)

    answer = await tool.invoke_async(prompt="make it night", image_ids=image_ids)

    assert message in answer
    assert bundle.calls == [] and files.stored == []
    assert not tool.output("_ARTIFACTS")


async def test_the_model_is_told_the_file_ids_of_the_images_attached_to_the_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    _Files(monkeypatch, {"c" * 32: ("photo.jpg", "image/jpeg", JPEG), "d" * 32: ("notes.txt", "text/plain", b"plain text")})
    tool = _tool(monkeypatch, _Bundle(ImageResult([])), file_refs=[{"id": "c" * 32}, {"id": "d" * 32}, {"id": "not-an-id"}, "junk"])

    assert await tool.tool_context() == f"Images attached to the user's latest message, by file ID:\n- {'c' * 32} (photo.jpg)"
    assert await runtime_images_context(OWNER, []) == ""
    assert await runtime_images_context(OWNER, [{"id": "d" * 32}]) == ""
    assert await runtime_images_context(OWNER, [{"id": "e" * 32}]) == ""


async def test_the_agent_adds_tool_context_to_its_prompt_and_shows_images_from_mcp_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    files = _Files(monkeypatch)

    class _WithContext:
        async def tool_context(self) -> str:
            return "Images attached: one"

    agent = object.__new__(Agent)
    agent._canvas = _RunCanvas(artifact_owner_id=OWNER, run_files=[])
    agent.tools = {"image": _WithContext(), "plain": object()}

    assert await agent._with_tool_context("You are helpful.") == "You are helpful.\n\nImages attached: one"
    assert agent._keep_mcp_image(PNG, "image/png") == FIRST
    # The declared type is not trusted: a file that is no image is not kept.
    assert agent._keep_mcp_image(b"<svg/>", "image/png") is None
    assert files.stored == [(OWNER, "mcp-image-1.png", PNG, "image/png")] and files.origins == [MADE_IN]
    assert agent._canvas.run_files == [{"id": FIRST, "name": "mcp-image-1.png", "mime_type": "image/png", "size": len(PNG), "created_by": OWNER}]
    assert agent._collect_tool_artifact_markdown() == f"![mcp-image-1.png]({runtime_image_url(FIRST)})"

    agent._param = SimpleNamespace(outputs={}, inputs={}, debug_inputs={})
    agent.reset()
    assert agent._collect_tool_artifact_markdown() == ""


def _mcp_session(monkeypatch: pytest.MonkeyPatch, result: CallToolResult) -> MCPToolCallSession:
    session = object.__new__(MCPToolCallSession)
    session._credential_provider = None
    session._interaction_handler = None
    session._legacy_interaction_tools = frozenset()
    session._tool_output_schemas = {}
    session._recent_logs = []
    session._last_tool_call_meta = None
    session.image_sink = None

    async def call_server(*_args: object, **_kwargs: object) -> CallToolResult:
        return result

    monkeypatch.setattr(session, "_call_mcp_server", call_server)
    return session


async def test_an_image_from_an_mcp_tool_is_handed_over_and_the_model_reads_its_reference(monkeypatch: pytest.MonkeyPatch) -> None:
    image = ImageContent(type="image", data=base64.b64encode(PNG).decode(), mimeType="image/png")
    session = _mcp_session(monkeypatch, CallToolResult(content=[TextContent(type="text", text="chart ready"), image], isError=False))
    kept: list[tuple[bytes, str]] = []

    assert await session._call_mcp_tool("chart", {}) == "chart ready\n[Image: image/png]"

    session.image_sink = lambda data, mime_type: kept.append((data, mime_type)) or FIRST
    text = await session._call_mcp_tool("chart", {})

    assert kept == [(PNG, "image/png")]
    assert text == f"chart ready\n[Image: image/png, shown to the user, file ID {FIRST}]"
    assert base64.b64encode(PNG).decode() not in text

    session.image_sink = lambda _data, _mime_type: None
    assert await session._call_mcp_tool("chart", {}) == "chart ready\n[Image: image/png]"


async def test_an_image_beside_structured_content_is_kept_and_a_broken_one_is_not(monkeypatch: pytest.MonkeyPatch) -> None:
    good = ImageContent(type="image", data=base64.b64encode(JPEG).decode(), mimeType="image/jpeg")
    broken = ImageContent(type="image", data="not base64!", mimeType="image/png")
    session = _mcp_session(monkeypatch, CallToolResult(content=[good, broken], structuredContent={"rows": 2}, isError=False))
    kept: list[bytes] = []
    session.image_sink = lambda data, _mime_type: kept.append(data) or SECOND

    text = await session._call_mcp_tool("chart", {})

    assert kept == [JPEG]
    assert json.loads(text.split("\n[Image", maxsplit=1)[0]) == {"rows": 2}
    assert text.endswith(f"[Image: image/jpeg, shown to the user, file ID {SECOND}]\n[Image: image/png]")


async def test_the_connection_check_is_one_cheap_real_image(monkeypatch: pytest.MonkeyPatch) -> None:
    requests: list[dict[str, Any]] = []
    outcome: dict[str, httpx2.Response] = {"answer": _answer(PNG)}

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(json.loads(request.content))
        return outcome["answer"]

    _driver(monkeypatch, handler)
    declaration = ModelRegistration(model_name="gpt-image-2", model_types=["image_generation"], max_tokens=32000)

    assert await verify_model("OpenAI", "synthetic-key", "https://api.openai.test/v1", declaration) == {"verified": True, "model_name": "gpt-image-2", "model_type": "image_generation"}
    assert requests == [{"model": "gpt-image-2", "prompt": "A plain blue square", "size": "1024x1024", "quality": "low"}]

    outcome["answer"] = httpx2.Response(401, json={"error": {"message": "Incorrect API key provided: synthetic-key", "type": "invalid_request_error"}})
    with pytest.raises(ValueError) as failure:
        await verify_model("OpenAI", "synthetic-key", "https://api.openai.test/v1", declaration)
    assert "synthetic-key" not in str(failure.value)

    with pytest.raises(ValueError):
        await verify_model("SILICONFLOW", "synthetic-key", "https://api.siliconflow.test/v1", declaration)


class _Storage:
    """Object storage in memory, with the calls the runtime file store makes."""

    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], bytes] = {}

    def put(self, bucket: str, key: str, blob: bytes) -> bool:
        self.objects[(bucket, key)] = blob
        return True

    def get(self, bucket: str, key: str) -> bytes | None:
        return self.objects.get((bucket, key))

    get_bytes = get

    def obj_exist(self, bucket: str, key: str) -> bool:
        return (bucket, key) in self.objects

    def rm(self, bucket: str, key: str) -> bool:
        return self.objects.pop((bucket, key), None) is not None


async def test_an_image_the_tool_kept_is_read_back_by_its_owner_and_by_nobody_else(monkeypatch: pytest.MonkeyPatch) -> None:
    storage = _Storage()
    monkeypatch.setitem(resources._state, "storage", storage)
    stream = BytesIO()
    Image.new("RGB", (4, 4), "red").save(stream, format="PNG")
    picture = stream.getvalue()
    bundle = _Bundle(ImageResult([GeneratedImage(picture, "image/png")]))
    tool = _tool(monkeypatch, bundle)

    await tool.invoke_async(prompt="a red square")
    file_id = tool.output("_ARTIFACTS")[0]["id"]

    # The same service the image link is served by.
    shown = await document_image_service.read_runtime_image(_principal(OWNER), file_id)
    assert shown.data == picture and shown.media_type == "image/png"
    with pytest.raises(document_image_service.ImageUnavailable):
        await document_image_service.read_runtime_image(_principal("b" * 32), file_id)

    await tool.invoke_async(prompt="make it blue", image_ids=[file_id])
    assert bundle.calls[1][1] == [InputImage(picture, "image/png", "image-1.png")]


async def test_the_model_bundle_records_the_tokens_the_provider_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(llm_service, "record_image_usage", AsyncMock())
    _driver(monkeypatch, lambda _request: _answer(PNG))
    recorded: list[tuple[str, int]] = []

    async def increase(model_id: str, used_tokens: int) -> bool:
        recorded.append((model_id, used_tokens))
        return True

    monkeypatch.setattr(llm_service.TenantLLMService, "increase_usage_by_id_async", increase)
    config = {"id": "model-id", "llm_factory": "OpenAI", "llm_name": "gpt-image-2", "api_key": "synthetic-key", "api_base": "https://api.openai.test/v1", "model_type": "image_generation"}
    bundle = llm_service.LLMBundle.from_prepared(PreparedTenantLLM("tenant", config, None))
    try:
        result = await bundle.async_generate_image("a red kite", quality="low")
    finally:
        await bundle.aclose()

    assert result.images == [GeneratedImage(PNG, "image/png")]
    assert recorded == [("model-id", 839)]


# --- Volcengine Ark: Seedream 5.5 ---------------------------------------------------------------------------------

SEEDREAM = "doubao-seedream-5-5-261028"
ARK_USAGE = {"generated_images": 1, "output_tokens": 4096, "total_tokens": 4096}


def _ark(monkeypatch: pytest.MonkeyPatch, handler: Any, key: str = "synthetic-key") -> VolcEngineImage:
    """The real driver and SDK over a transport that answers in place of Ark."""

    def client(**options: Any) -> AsyncOpenAI:
        return AsyncOpenAI(**options, http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler)))

    monkeypatch.setattr(driver_module, "AsyncOpenAI", client)
    return VolcEngineImage(key, SEEDREAM, "https://ark.test/api/v3")


def _ark_answer(*images: tuple[bytes, dict[str, Any]], usage: dict[str, Any] | None = None) -> httpx2.Response:
    """An answer as Seedream 5.5 gives it: each image with what Ark says about it, the counts in the usage."""
    data = [{"b64_json": base64.b64encode(image).decode(), **facts} for image, facts in images]
    return httpx2.Response(200, json={"model": SEEDREAM, "created": 1, "data": data, "usage": usage or {**ARK_USAGE, "generated_images": len(images)}})


def _ark_error(status: int, code: str, message: str, param: str | None = None) -> httpx2.Response:
    error = {"code": code, "message": f"{message} Request id: 021781234567890abcdef0123456789abcdef", "type": "BadRequest" if status == 400 else "Error"}
    return httpx2.Response(status, json={"error": {**error, "param": param} if param else error})


def _recorder(answer: httpx2.Response) -> tuple[list[httpx2.Request], Any]:
    requests: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return answer

    return requests, handler


def test_volcengine_is_registered_and_says_which_parameters_seedream_takes() -> None:
    declared = VolcEngineImage.PARAMETERS

    assert ImageGenerationModel["VolcEngine"] is VolcEngineImage
    # Every request field of Ark's image API that Seedream 5.5 takes, besides the prompt and the images.
    assert list(declared) == [
        "size",
        "background",
        "output_format",
        "watermark",
        "seed",
        "optimize_prompt_options",
        "safety_identifier",
        "layer_decomposition",
        "layer_decomposition_options",
    ]
    assert all(schema["type"] in {"string", "integer", "boolean", "object"} and schema["description"] for schema in declared.values())
    # A resolution or any size in pixels inside Ark's bounds: the usual ones are suggestions.
    assert "enum" not in declared["size"] and {"1K", "1.5K", "2K", "3840x2160"} <= set(declared["size"]["examples"])
    assert declared["background"]["enum"] == ["auto", "transparent", "opaque"]
    assert declared["output_format"]["enum"] == ["png", "jpeg"]
    assert (declared["seed"]["minimum"], declared["seed"]["maximum"]) == (-1, 2147483647)
    assert declared["safety_identifier"]["maxLength"] == 64
    assert declared["optimize_prompt_options"]["properties"]["mode"]["enum"] == ["standard"]
    options = declared["layer_decomposition_options"]["properties"]
    assert (options["max_images"]["type"], options["max_images"]["minimum"], options["max_images"]["maximum"]) == ("integer", 2, 100)
    assert options["text_recognition"]["type"] == "boolean"
    assert all(member["description"] for group in ("optimize_prompt_options", "layer_decomposition_options") for member in declared[group]["properties"].values())
    assert VolcEngineImage.PER_REQUEST == ("size", "background")
    assert VolcEngineImage.PER_REQUEST_UNLESS == ("layer_decomposition",)
    # The connection check asks for the lowest price step.
    assert VolcEngineImage.PROBE_PARAMS == {"size": "1K"}


def test_the_catalog_lists_the_seedream_the_driver_is_written_for(monkeypatch: pytest.MonkeyPatch) -> None:
    factory = next(item for item in get_factory_llm_infos() if item["name"] == "VolcEngine")
    monkeypatch.setattr(settings, "FACTORY_LLM_INFOS", [factory])
    models = {model.model_name: model for model in model_provider_service.catalog("VolcEngine")}

    # The newest generation only; an older one a connection discovers is registered by name, without a place here.
    assert [name for name, model in models.items() if "image_generation" in model.model_types] == [SEEDREAM]
    assert (models[SEEDREAM].model_types, models[SEEDREAM].max_tokens, models[SEEDREAM].is_tools) == (["image_generation"], 0, False)
    assert "IMAGE GENERATION" in factory["tags"]


@pytest.mark.parametrize(
    "stored",
    ["synthetic-key", '{"ark_api_key": "synthetic-key"}', '{"api_key": "synthetic-key", "endpoint_id": "ep-chat"}', '{"ark_api_key": "synthetic-key", "ep_id": "ep-chat"}'],
)
async def test_seedream_is_called_by_its_own_name_with_the_key_inside_the_stored_credential(stored: str) -> None:
    model = VolcEngineImage(stored, SEEDREAM)
    try:
        # The endpoint a connection names is its chat model's.
        assert (model.model_name, model.async_client.api_key) == (SEEDREAM, "synthetic-key")
        assert str(model.async_client.base_url) == "https://ark.cn-beijing.volces.com/api/v3/"
        assert model.async_client.max_retries == 0
    finally:
        await model.async_client.close()


async def test_a_seedream_request_carries_arks_own_parameters_and_asks_for_the_image_itself(monkeypatch: pytest.MonkeyPatch) -> None:
    requests, handler = _recorder(_ark_answer((PNG, {"size": "2048x2048", "background": "transparent"})))
    chosen = {
        "size": "2K",
        "background": "transparent",
        "output_format": "png",
        "watermark": False,
        "seed": 7,
        "optimize_prompt_options": {"mode": "standard"},
        "safety_identifier": "user-1",
    }

    result = await _ark(monkeypatch, handler).async_generate("a red kite", **chosen)

    assert requests[0].url == "https://ark.test/api/v3/images/generations"
    assert requests[0].headers["authorization"] == "Bearer synthetic-key"
    # Ark's links expire within a day: the image is asked for in the answer and kept as a file.
    assert json.loads(requests[0].content) == {"model": SEEDREAM, "prompt": "a red kite", "response_format": "b64_json", **chosen}
    assert result.images == [GeneratedImage(PNG, "image/png", {"size": "2048x2048", "background": "transparent"})]
    assert result.usage == ARK_USAGE
    assert result.total_tokens == 4096


async def test_images_to_work_from_go_inside_the_same_request(monkeypatch: pytest.MonkeyPatch) -> None:
    requests, handler = _recorder(_ark_answer((JPEG, {"size": "1024x1024"}), usage={**ARK_USAGE, "input_images": 2}))

    result = await _ark(monkeypatch, handler).async_generate("put the logo on the photo", [InputImage(PNG, "image/png", "photo.png"), InputImage(WEBP, "image/webp", "logo.webp")], size="1K")

    # Ark has no edits endpoint and no upload: a generation with images is the edit.
    assert requests[0].url == "https://ark.test/api/v3/images/generations"
    assert requests[0].headers["content-type"] == "application/json"
    assert json.loads(requests[0].content) == {
        "model": SEEDREAM,
        "prompt": "put the logo on the photo",
        "response_format": "b64_json",
        "size": "1K",
        "image": [f"data:image/png;base64,{base64.b64encode(PNG).decode()}", f"data:image/webp;base64,{base64.b64encode(WEBP).decode()}"],
    }
    assert result.images == [GeneratedImage(JPEG, "image/jpeg", {"size": "1024x1024"})]
    assert result.usage["input_images"] == 2


@pytest.mark.parametrize(
    ("params", "sent"),
    [
        ({"layer_decomposition": True, "layer_decomposition_options": {"max_images": 5}}, {"layer_decomposition": True, "layer_decomposition_options": {"max_images": 5}}),
        # Ark refuses the options of a split that is not asked for, also beside an explicit ``false``.
        ({"layer_decomposition": False, "layer_decomposition_options": {"max_images": 5}}, {"layer_decomposition": False}),
        ({"layer_decomposition_options": {"text_recognition": True}, "watermark": True}, {"watermark": True}),
    ],
)
async def test_the_options_of_a_split_go_only_with_a_split(monkeypatch: pytest.MonkeyPatch, params: dict[str, Any], sent: dict[str, Any]) -> None:
    requests, handler = _recorder(_ark_answer((PNG, {})))

    await _ark(monkeypatch, handler).async_generate("a red kite", **params)

    assert json.loads(requests[0].content) == {"model": SEEDREAM, "prompt": "a red kite", "response_format": "b64_json", **sent}
    # What the caller passed is its own.
    assert "layer_decomposition_options" in params


async def test_a_split_answers_with_the_base_image_and_every_layer_as_ark_describes_it(monkeypatch: pytest.MonkeyPatch) -> None:
    base = {"size": "2048x2048", "z_index": 0, "background": "opaque"}
    kite = {
        "size": "612x408",
        "z_index": 1,
        "background": "transparent",
        "name": "kite",
        "description": "A red kite",
        "bounding_box": {"absolute": [10, 20, 622, 428], "normalized": [0.005, 0.01, 0.304, 0.209]},
    }
    title = {"size": "300x80", "z_index": 2, "background": "transparent", "name": "title", "text_recognition": {"text": "FLY", "lines": [{"text": "FLY", "font": "sans", "color": "#ff0000"}]}}
    usage = {"input_images": 1, "generated_images": 3, "output_tokens": 17463, "total_tokens": 17463}
    requests, handler = _recorder(_ark_answer((JPEG, base), (PNG, kite), (PNG, title), usage=usage))

    result = await _ark(monkeypatch, handler).async_generate("", [InputImage(PNG, "image/png", "poster.png")], layer_decomposition=True, output_format="jpeg")

    assert json.loads(requests[0].content)["layer_decomposition"] is True
    # Everything Ark says about an image is kept with it, and the image itself is told from its bytes.
    assert result.images == [GeneratedImage(JPEG, "image/jpeg", base), GeneratedImage(PNG, "image/png", kite), GeneratedImage(PNG, "image/png", title)]
    assert (result.usage, result.total_tokens) == (usage, 17463)


@pytest.mark.parametrize(
    "answer",
    [
        httpx2.Response(200, json={"model": SEEDREAM, "created": 1, "data": [], "usage": ARK_USAGE}),
        httpx2.Response(200, json={"model": SEEDREAM, "created": 1, "data": [{"url": "https://ark.test/expires-tomorrow.png", "size": "1024x1024"}]}),
        httpx2.Response(200, json={"model": SEEDREAM, "created": 1, "data": [{"b64_json": base64.b64encode(b"not an image").decode()}]}),
    ],
)
async def test_a_seedream_answer_without_an_image_is_a_failure(monkeypatch: pytest.MonkeyPatch, answer: httpx2.Response) -> None:
    with pytest.raises(ValueError, match="without an image"):
        await _ark(monkeypatch, lambda _request: answer).async_generate("a red kite")


@pytest.mark.parametrize(
    ("code", "stage"),
    [
        ("InputTextSensitiveContentDetected", "input"),
        ("InputImageSensitiveContentDetected", "input"),
        ("OutputImageSensitiveContentDetected", "output"),
        ("InputTextRiskDetection", "input"),
        ("SensitiveContentDetected", None),
    ],
)
async def test_what_arks_moderation_refuses_is_a_refusal(monkeypatch: pytest.MonkeyPatch, code: str, stage: str | None) -> None:
    answer = _ark_error(400, code, "The request failed because the input text may contain sensitive information.")

    with pytest.raises(ImageRefusedError) as refused:
        await _ark(monkeypatch, lambda _request: answer).async_generate("something Ark refuses")

    assert refused.value.stage == stage
    # Ark's request ID is for its support, not part of what went wrong.
    assert str(refused.value) == "The request failed because the input text may contain sensitive information."


@pytest.mark.parametrize(
    ("code", "param", "message"),
    [
        ("InvalidParameter", "size", "The parameter `size` specified in the request is not valid: image size must be at least 921600 pixels."),
        ("InvalidParameter", "background", "The parameter `background` specified in the request is not valid: background is not supported with layer_decomposition."),
        ("MissingParameter", "image", "The request failed because it is missing `image` parameter: layer_decomposition requires exactly one input image."),
        ("InvalidImageURL.InvalidFormat", "image", "The image format is not supported."),
    ],
)
async def test_a_request_ark_does_not_accept_is_told_in_arks_words(monkeypatch: pytest.MonkeyPatch, code: str, param: str, message: str) -> None:
    with pytest.raises(ImageRequestError) as invalid:
        await _ark(monkeypatch, lambda _request: _ark_error(400, code, message, param)).async_generate("a red kite", size="640x480")

    assert str(invalid.value) == message
    assert isinstance(invalid.value.__cause__, APIStatusError)


@pytest.mark.parametrize(
    ("status", "code"),
    [(401, "AuthenticationError"), (404, "ModelNotOpen"), (429, "ModelAccountIpmRateLimitExceeded"), (500, "InternalServiceError"), (400, "ContentSecurityDetectionError")],
)
async def test_any_other_failure_of_ark_stays_the_providers_error(monkeypatch: pytest.MonkeyPatch, status: int, code: str) -> None:
    with pytest.raises(APIStatusError) as failure:
        await _ark(monkeypatch, lambda _request: _ark_error(status, code, "The request failed.")).async_generate("a red kite")

    assert (failure.value.status_code, failure.value.code) == (status, code)


async def test_the_connection_check_of_seedream_is_one_image_of_the_lowest_price_step(monkeypatch: pytest.MonkeyPatch) -> None:
    requests, handler = _recorder(_ark_answer((PNG, {"size": "1024x1024"})))
    _ark(monkeypatch, handler)
    declaration = ModelRegistration(model_name=SEEDREAM, model_types=["image_generation"], max_tokens=0)

    assert await verify_model("VolcEngine", "synthetic-key", "https://ark.test/api/v3", declaration) == {"verified": True, "model_name": SEEDREAM, "model_type": "image_generation"}
    assert [json.loads(request.content) for request in requests] == [{"model": SEEDREAM, "prompt": "A plain blue square", "response_format": "b64_json", "size": "1K"}]


def _ark_tool(monkeypatch: pytest.MonkeyPatch, bundle: _Bundle, params: dict[str, Any] | None = None) -> ImageGeneration:
    tool = _tool(monkeypatch, bundle, params)
    monkeypatch.setattr(tool, "_resolve_image_model", lambda: ("VolcEngine", SEEDREAM))
    return tool


async def test_tool_and_gallery_use_the_same_seedream_revision_for_the_form_and_dispatch(monkeypatch: pytest.MonkeyPatch) -> None:
    _Files(monkeypatch, {})
    fast = {"optimize_prompt_options": {"mode": "fast"}}
    bundle = _Bundle(ImageResult([GeneratedImage(PNG, "image/png")]))
    legacy = _tool(monkeypatch, bundle, fast)
    monkeypatch.setattr(legacy, "_resolve_image_model", lambda: ("VolcEngine", "doubao-seedream-4-0-20260415"))
    assert set(legacy.get_meta()["function"]["parameters"]["properties"]) == {"prompt", "image_ids", "size"}
    await legacy.invoke_async(prompt="a kite", size="1K", background="transparent")
    assert bundle.calls == [("a kite", [], {**fast, "size": "1K"})]

    blocked = _Bundle(ImageResult([]))
    other = _ark_tool(monkeypatch, blocked, fast)
    assert "Invalid image generation parameters" in await other.invoke_async(prompt="a kite")
    assert blocked.calls == []
    split = _tool(monkeypatch, blocked, {"layer_decomposition": True})
    monkeypatch.setattr(split, "_resolve_image_model", lambda: ("VolcEngine", "doubao-seedream-4-0-20260415"))
    assert "Invalid image generation parameters" in await split.invoke_async(prompt="split", image_ids=["b" * 32])
    assert blocked.calls == []


def test_the_model_decides_seedreams_size_and_background_unless_the_tool_sets_them(monkeypatch: pytest.MonkeyPatch) -> None:
    free = _ark_tool(monkeypatch, _Bundle(ImageResult([])), {"watermark": False}).get_meta()["function"]
    sized = _ark_tool(monkeypatch, _Bundle(ImageResult([])), {"size": "2K"}).get_meta()["function"]

    assert set(free["parameters"]["properties"]) == {"prompt", "image_ids", "size", "background"}
    # The bounds of a size in pixels are in the description the model reads.
    assert "921600" in free["parameters"]["properties"]["size"]["description"] and "1:16" in free["parameters"]["properties"]["size"]["description"]
    assert set(sized["parameters"]["properties"]) == {"prompt", "image_ids", "background"}
    assert free["description"] == sized["description"] == ImageGenerationParam().get_meta()["function"]["description"]


def test_a_tool_set_to_split_layers_leaves_nothing_to_the_model_and_says_how_to_call_it(monkeypatch: pytest.MonkeyPatch) -> None:
    tool = _ark_tool(monkeypatch, _Bundle(ImageResult([])), {"layer_decomposition": True, "layer_decomposition_options": {"max_images": 5, "text_recognition": ""}, "size": ""})

    function = tool.get_meta()["function"]

    # A split takes no background and no size in pixels: neither is the model's to choose.
    assert set(function["parameters"]["properties"]) == {"prompt", "image_ids"}
    # It works from the image alone: the model may call it without a word.
    assert function["parameters"]["required"] == []
    assert function["description"].startswith(ImageGenerationParam().get_meta()["function"]["description"])
    assert function["description"].endswith("pass exactly one file ID in image_ids. The prompt may say which elements to split out.")
    # A switch that is off changes nothing.
    off = _ark_tool(monkeypatch, _Bundle(ImageResult([])), {"layer_decomposition": False}).get_meta()["function"]
    assert set(off["parameters"]["properties"]) == {"prompt", "image_ids", "size", "background"} and "split" not in off["description"]
    assert off["parameters"]["required"] == ["prompt"]


async def test_a_split_is_asked_for_without_a_prompt_and_a_generation_is_not(monkeypatch: pytest.MonkeyPatch) -> None:
    _Files(monkeypatch, {"c" * 32: ("poster.png", "image/png", PNG)})
    bundle = _Bundle(ImageResult([GeneratedImage(PNG, "image/png", {"z_index": 0}), GeneratedImage(PNG, "image/png", {"z_index": 1})]))
    split, _ = _events_of(_ark_tool(monkeypatch, bundle, {"layer_decomposition": True}))

    answer = await split.tool_call_async("image_generation_0", {"prompt": "  ", "image_ids": ["c" * 32]})

    # Ark takes the empty prompt of a split as none.
    assert bundle.calls == [("", [InputImage(PNG, "image/png", "poster.png")], {"layer_decomposition": True})] and "2 image(s) edited" in answer
    # Every other call says what to make: Ark answers one that does not with an error.
    refused = _Bundle(ImageResult([GeneratedImage(PNG, "image/png")]))
    plain, events = _events_of(_ark_tool(monkeypatch, refused, {"size": "1K"}))
    assert await plain.tool_call_async("image_generation_0", {"prompt": ""}) == "prompt is required"
    assert refused.calls == [] and events[-1][1]["error_code"] == "invalid_arguments"


@pytest.mark.parametrize(
    ("params", "fixed"),
    [
        # An unset member of a group, and a group with nothing set, are not sent.
        ({"optimize_prompt_options": {"mode": ""}, "layer_decomposition_options": {"max_images": 5, "text_recognition": None}}, {"layer_decomposition_options": {"max_images": 5}}),
        # A switch turned off and a seed of zero are settings, not gaps.
        ({"watermark": False, "seed": 0, "size": "", "background": None}, {"watermark": False, "seed": 0}),
        ({"layer_decomposition": True, "layer_decomposition_options": {"text_recognition": False}}, {"layer_decomposition": True, "layer_decomposition_options": {"text_recognition": False}}),
    ],
)
def test_only_what_a_form_set_is_fixed_also_inside_a_group_of_options(params: dict[str, Any], fixed: dict[str, Any]) -> None:
    saved = json.loads(json.dumps(params))
    param = ImageGenerationParam()
    param.params = params

    assert param.fixed_params() == fixed
    # The stored configuration is left as the form saved it.
    assert param.params == saved


async def test_what_the_provider_says_about_each_image_reaches_the_model_and_the_images_output(monkeypatch: pytest.MonkeyPatch) -> None:
    files = _Files(monkeypatch, {"c" * 32: ("poster.png", "image/png", PNG)})
    base = {"size": "2048x2048", "z_index": 0, "background": "opaque"}
    kite = {"size": "612x408", "z_index": 1, "background": "transparent", "name": "风筝", "bounding_box": {"absolute": [10, 20, 622, 428]}}
    bundle = _Bundle(ImageResult([GeneratedImage(JPEG, "image/jpeg", base), GeneratedImage(PNG, "image/png", kite), GeneratedImage(PNG, "image/png")], {"generated_images": 3}))
    tool = _ark_tool(monkeypatch, bundle, {"layer_decomposition": True, "layer_decomposition_options": {"max_images": 3}})
    session, events = _events_of(tool)

    answer = await session.tool_call_async("image_generation_0", {"prompt": "split out the kite", "image_ids": ["c" * 32], "size": "1K", "background": "transparent"})

    # What the model chose for a split is not sent: nothing was its to choose.
    assert bundle.calls == [("split out the kite", [InputImage(PNG, "image/png", "poster.png")], {"layer_decomposition": True, "layer_decomposition_options": {"max_images": 3}})]
    assert [stored[1] for stored in files.stored] == ["image-1.jpg", "image-2.png", "image-3.png"]
    first, second, third = (artifact["id"] for artifact in tool.output("_ARTIFACTS"))
    # The model reads which file is the base image and which layer is what, in the provider's words.
    said = json.loads(answer.split("by file ID: ", 1)[1])
    assert said == {first: base, second: kite}
    assert "风筝" in answer and "3 image(s) edited" in answer
    # Whatever reads the tool's output finds the same beside each image; one Ark said nothing about has none.
    assert [image.get("details") for image in tool.output("images")] == [base, kite, None]
    assert [set(image) - {"details"} for image in tool.output("images")] == [{"id", "name", "url", "mime_type", "size"}] * 3
    # The page shows the files; what Ark says about them is the model's and the workflow's.
    ended = events[-1][1]
    assert ended["status"] == "completed" and [set(file) for file in ended["files"]] == [{"id", "name", "url", "mime_type", "size"}] * 3


async def test_an_image_without_details_keeps_the_answer_it_always_had(monkeypatch: pytest.MonkeyPatch) -> None:
    _Files(monkeypatch)
    tool = _ark_tool(monkeypatch, _Bundle(ImageResult([GeneratedImage(PNG, "image/png")], ARK_USAGE)))

    answer = await tool.invoke_async(prompt="a red kite")

    assert answer == f"1 image(s) generated and shown to the user. File ID(s): {FIRST}. Pass a file ID in image_ids to change that image."
    assert tool.output("images") == tool.output("_ARTIFACTS")


async def test_a_request_the_provider_does_not_accept_is_the_models_to_correct(monkeypatch: pytest.MonkeyPatch) -> None:
    files = _Files(monkeypatch)
    told = "The parameter `size` specified in the request is not valid: image size must be at least 921600 pixels."
    bundle = _Bundle(ImageRequestError(told))
    tool = _ark_tool(monkeypatch, bundle)
    session, events = _events_of(tool)

    answer = await session.tool_call_async("image_generation_0", {"prompt": "a red kite", "size": "640x480"})

    # Unlike a refusal, this is worth another call: the model is told what Ark told us.
    assert told in answer and "Do not call this tool again" not in answer
    ended = events[-1][1]
    assert (ended["status"], ended["error_code"]) == ("failed", "invalid_arguments")
    assert files.stored == [] and bundle.closed == 1


@pytest.mark.parametrize(
    "canvas,origin",
    [
        (_RunCanvas(), MADE_IN),
        (_RunCanvas(_run_context=SimpleNamespace(principal=None)), MADE_IN),
        # Somebody was signed in to the run: its files are theirs to read, and no share link's.
        (_RunCanvas(_run_context=SimpleNamespace(principal=object())), {**MADE_IN, "has_principal": True}),
        # A debug run has no saved session for a viewer to open.
        (_RunCanvas(artifact_session_id=None), None),
        (_RunCanvas(_id=None), None),
    ],
)
def test_a_run_records_itself_as_where_its_files_were_made(canvas: _RunCanvas, origin: dict[str, Any] | None) -> None:
    assert canvas.run_file_origin() == origin
