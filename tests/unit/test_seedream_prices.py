"""Mainland public estimates are independent of the USD price map and never guess a revision."""

import asyncio
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from api.db.services import image_usage_service, llm_service, seedream
from api.model_gateway import pricing
from core.llm.image_generation import GeneratedImage, ImageResult


def estimate(**changes: Any) -> seedream.Estimate | None:
    args = {"model": seedream.V55, "operation": "layers", "inputs": 1, "outputs": 3, "billed": 3, "sizes": ["1024x1024", "1183x886", "1722x609"]}
    return seedream.quote(pricing.PriceTable({}), **{**args, **changes})


def test_public_reference_is_available_without_usd_rates():
    quote = estimate()
    assert quote and quote.payload() == {"estimate": {"requests": 1, "cost_usd": None, "cost_cny": 0.44, "input_cny": 0.05, "output_cny": 0.39}}
    assert estimate(sizes=["2610x1000", "4630x1000", "3840x2160"]) == seedream.Estimate(1, 5, 88, None)
    assert estimate(model=seedream.PRO, inputs=1, sizes=["512x512", "2048x2048", "1024x1024"]) == seedream.Estimate(1, 0, 60, None)
    assert estimate(model=seedream.PRO, inputs=3, operation="edit", requests=2) == seedream.Estimate(2, 8, 180, None)
    assert estimate(model=seedream.FLASH, inputs=3, sizes=None) == seedream.Estimate(1, 0, 36, None)
    for model in seedream.V4:
        assert estimate(model=model, operation="edit", sizes=None) == seedream.Estimate(1, 0, 60, None)
    total = seedream.Estimate(1, 0, 15, Decimal("0.02"))
    total.add(quote)
    assert total == seedream.Estimate(2, 5, 54, None)


@pytest.mark.parametrize(
    "bad",
    [
        {"model": "ep-private"},
        {"model": "doubao-seedream-5-5"},
        {"inputs": -1},
        {"operation": "mask"},
        {"billed": 2},
        {"billed": None},
        {"billed": True, "outputs": 1},
        {"sizes": ["1024x1024"]},
        {"sizes": None},
        {"sizes": ["1024x1024", "0x1234", "1024x1024"]},
        {"sizes": ["4096x4096"] * 3},
        {"sizes": [None, 42, {}]},
    ],
)
def test_unsupported_or_ambiguous_quotes_stay_unpriced(bad: dict[str, Any]) -> None:
    assert estimate(**bad) is None


async def test_original_invocation_starts_refresh_before_awaiting_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    started = asyncio.Event()
    monkeypatch.setattr(llm_service, "prefetch_image_prices", started.set)
    monkeypatch.setattr(llm_service, "record_image_usage", AsyncMock())
    result = ImageResult([GeneratedImage(b"image", "image/png")])

    async def generate(*args: Any, **kwargs: Any) -> ImageResult:
        assert started.is_set()
        return result

    bundle = object.__new__(llm_service.LLMBundle)
    bundle.mdl = MagicMock(async_generate=generate)
    bundle.model_config = {"llm_factory": "VolcEngine"}
    bundle.llm_name = seedream.V55
    bundle.tenant_id = "fixture"
    bundle.db, bundle.langfuse = None, None
    assert await bundle.async_generate_image("example") is result


async def test_unusable_refresh_configuration_does_not_fail_a_paid_job(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(image_usage_service, "refresher_of", MagicMock(side_effect=RuntimeError("malformed configuration")))
    await image_usage_service._wait_for_missing_price(seedream.V55)
