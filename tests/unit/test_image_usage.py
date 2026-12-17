"""Platform usage, structured tracing and authenticated reporting."""

import asyncio
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient

from api.db.services import image_usage_service as usage
from api.db.services import llm_service
from api.identity.principal import AuthenticatedActor, AuthenticationContext, AuthenticationSource, IdentityAssurance, TenantMembershipEvidence, build_principal_from_authenticated_actor
from api.model_gateway.pricing import price_from_entry
from api.utils.api_utils import async_current_user
from core.llm.image_generation import GeneratedImage, ImageRefusedError, ImageResult, InputImage


def test_image_and_token_rates_keep_absent_usage_unknown() -> None:
    tokens = price_from_entry({"input_cost_per_token": 1, "input_cost_per_image_token": 2, "output_cost_per_image_token": 3})
    images = price_from_entry({"output_cost_per_image": 0.04, "input_cost_per_image": 0.01})
    made = GeneratedImage(b"image", "image/png", {"size": "1536x1024", "text": "secret"})
    no_tokens = usage._image_usage(ImageResult([made, made]))
    assert usage._cost(tokens, no_tokens, 1) is None
    assert usage._cost(None, no_tokens, 1) is None
    assert usage._cost(images, no_tokens, 1) == Decimal("0.09")
    assert no_tokens.total_tokens is None
    assert usage._details(no_tokens) == {"billable_images": 2, "image_sizes": ["1536x1024", "1536x1024"]}
    details = {"input_tokens": 6, "input_tokens_details": {"image_tokens": 4, "other": "secret"}, "output_tokens": 10}
    report = usage._image_usage(ImageResult([made], details))
    assert usage._cost(tokens, report, 1) == Decimal(40)
    assert "secret" not in repr(usage._details(report))
    assert usage._cost(tokens, usage._image_usage(ImageResult([made], {"input_tokens": 6})), 0) is None


@pytest.mark.parametrize("outcome", ["success", "failed", "refused", "cancelled"])
@pytest.mark.parametrize("write_failed", [False, True])
async def test_image_attempt_does_not_leak_or_change_provider_outcome(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, outcome: str, write_failed: bool) -> None:
    result = ImageResult([GeneratedImage(b"private-bytes", "image/png")])
    error = {"failed": ValueError(), "refused": ImageRefusedError("refused"), "cancelled": asyncio.CancelledError()}.get(outcome)
    generate = AsyncMock(return_value=result, side_effect=error)
    record = AsyncMock(side_effect=RuntimeError("private connection details") if write_failed else None)
    monkeypatch.setattr(llm_service, "record_image_usage", record)
    bundle = object.__new__(llm_service.LLMBundle)
    bundle.mdl = MagicMock(async_generate=generate)
    bundle.db = None
    bundle.tenant_id = "tenant"
    bundle.model_config = {"id": "model", "llm_factory": "OpenAI"}
    bundle.llm_name = "example-model"
    bundle.trace_context = {}
    bundle.langfuse = MagicMock()
    trace = MagicMock()
    monkeypatch.setattr(bundle, "_start_langfuse_observation", trace)
    context = usage.ImageUsageContext(actor_id="user", source="agent", agent_id="canvas", run_id="run", tool_call_id="call")
    files = [InputImage(b"reference", "image/png")]
    mask = ("mask.png", b"private-mask", "image/png")
    work = bundle.async_generate_image("private-prompt", files, mask=mask, usage_context=context)
    if error:
        with pytest.raises(type(error)):
            await work
    else:
        assert await work is result
    record.assert_awaited_once()
    detail = record.await_args.kwargs
    assert detail["outcome"] == outcome
    assert detail["context"] == context
    assert detail["input_images"] == 1 and detail["operation"] == "mask"
    assert detail["result"] is (None if error else result)
    assert trace.call_args.kwargs["input"] == {"images": 1, "operation": "mask", "mask": True}
    assert "private" not in repr(trace.mock_calls)
    assert ("Image usage write failed" in caplog.text) is write_failed
    assert "private" not in caplog.text
    if error is None:
        assert trace.return_value.update.call_args.kwargs["usage_details"] == {}
    generate.assert_awaited_once_with("private-prompt", files, mask=mask)


def test_summary_reads_server_identity_only(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    service = AsyncMock(return_value={"items": []})
    monkeypatch.setattr(usage, "image_usage_summary", service)
    user = client.app.dependency_overrides[async_current_user]()
    response = client.get("/api/v1/image-usage?tenant_id=other&actor_id=other")
    assert response.status_code == 200
    assert response.json()["data"]["items"] == []
    args = service.await_args.kwargs
    assert args["actor_id"] == user.platform_user_id and args["tenant_id"] == "tenant-unit"
    assert args["days"] == 7 and args["scope"] == "mine"
    service.side_effect = usage.ImageUsageDenied()
    assert client.get("/api/v1/image-usage?days=30&scope=tenant").status_code == 403
    for query in ["days=31", "scope=all"]:
        assert client.get("/api/v1/image-usage?" + query).status_code == 422
    assert service.await_count == 2


def test_summary_denies_sdk_credentials(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    service = AsyncMock()
    monkeypatch.setattr(usage, "image_usage_summary", service)
    overrides: dict[Any, Any] = client.app.dependency_overrides
    overrides[async_current_user] = lambda: build_principal_from_authenticated_actor(
        actor=AuthenticatedActor(platform_user_id="sdk"),
        membership=TenantMembershipEvidence(platform_user_id="sdk", tenant_id="tenant"),
        authentication=AuthenticationContext(source=AuthenticationSource.SDK_API_TOKEN, assurance=IdentityAssurance.AUTHENTICATED, validated_at=datetime.now(UTC)),
    )
    assert client.get("/api/v1/image-usage").status_code == 403
    service.assert_not_awaited()
