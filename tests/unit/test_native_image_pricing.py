"""Only a trusted native result may contribute normalized image costs."""

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest

from api.model_gateway.pricing import custom_price, price_from_entry
from api.model_gateway.store import RequestLogEntry, daily_usage_upsert
from api.model_gateway.usage import image_usage_from_payload
from common.image_pricing import native_image_cost
from common.image_providers import MODELS

_GEMINI = {
    "input_tokens": 15,
    "output_tokens": 1127,
    "total_tokens": 1142,
    "input_tokens_details": {"text_tokens": 3, "image_tokens": 12},
    "output_tokens_details": {"image_tokens": 1120, "reasoning_tokens": 7},
}


@pytest.mark.parametrize("value", [None, "1.5", -1, 1_000_000, True, float("nan"), float("inf")])
def test_flux_only_accepts_settled_numeric_credits(value: object) -> None:
    assert native_image_cost("BFL", MODELS["BFL"], {"cost": value}) is None


def test_credits_are_model_specific_and_reported_zero_is_preserved() -> None:
    assert native_image_cost("BFL", MODELS["BFL"], {"cost": 0}) == 0
    assert native_image_cost("BFL", "other", {"cost": 1}) is None
    assert native_image_cost("OpenAI", MODELS["BFL"], {"cost": 1}) is None
    assert native_image_cost("BFL", MODELS["BFL"], {"generated_images": 1}) is None


@pytest.mark.parametrize("url", ["https://dashscope-intl.aliyuncs.com/api/v1", "https://ws-123.ap-southeast-1.maas.aliyuncs.com/compatible-mode/v1"])
def test_wan_prices_successful_outputs_only(url: str) -> None:
    usage = {"image_count": 2, "input_images": 4, "output_tokens": 1, "cost": 3}
    assert native_image_cost("Tongyi-Qianwen", MODELS["Tongyi-Qianwen"], usage, base_url=url) == Decimal("0.15")
    assert native_image_cost("Tongyi-Qianwen", MODELS["Tongyi-Qianwen"], {"generated_images": 1}, base_url=url) == Decimal("0.075")
    assert native_image_cost("Tongyi-Qianwen", MODELS["Tongyi-Qianwen"], {"image_count": True}, base_url=url) is None


@pytest.mark.parametrize("url", [None, "https://dashscope.aliyuncs.com", "https://ws.cn-beijing.maas.aliyuncs.com", "https://dashscope-intl.aliyuncs.com.example.org", "https://proxy.test"])
def test_wan_does_not_assume_a_usd_rate_on_domestic_or_unknown_routes(url: str | None) -> None:
    assert native_image_cost("Tongyi-Qianwen", MODELS["Tongyi-Qianwen"], {"image_count": 1}, base_url=url) is None


@pytest.mark.parametrize("patch", [{"output_tokens_details": None}, {"output_tokens_details": {"image_tokens": 1128}}, {"total_tokens": 1127}, {"input_tokens": True}, {"output_tokens": -1}])
def test_unusable_gemini_counts_are_not_estimated_from_the_image_count(patch: dict[str, Any]) -> None:
    assert native_image_cost("Gemini", MODELS["Gemini"], {**_GEMINI, **patch}) is None


@pytest.mark.parametrize("endpoint", ["images.generations", "images.edits"])
@pytest.mark.parametrize(
    "factory,usage,cost",
    [
        ("Gemini", _GEMINI, Decimal("0.033675")),
        ("Tongyi-Qianwen", {"image_count": 2, "generated_images": 2}, Decimal("0.15")),
        ("BFL", {"cost": 1.5, "generated_images": 1}, Decimal("0.015")),
        ("BFL", {"generated_images": 1}, None),
    ],
)
def test_native_image_cost_is_counted_once_in_both_budgets(endpoint: str, factory: str, usage: dict[str, Any], cost: Decimal | None) -> None:
    entry = RequestLogEntry("id", "tenant", "key", "test", endpoint, datetime.now(UTC))
    entry.usage = image_usage_from_payload({"usage": usage, "data": [{}]})
    entry.price = price_from_entry({"output_cost_per_image": 99})
    entry.native_image = True
    entry.reported_cost = native_image_cost(factory, MODELS[factory], usage, base_url="https://dashscope-intl.aliyuncs.com")
    assert entry.cost == entry.image_cost == cost
    params = daily_usage_upsert(entry).compile().params
    assert params["spend"] == params["image_spend"] == (cost or Decimal(0))
    entry.price = custom_price(Decimal("0.01"), Decimal("0.02"), None)
    assert entry.cost == (Decimal("22.69") if factory == "Gemini" else None)


def test_video_reported_cost_stays_out_of_image_spend() -> None:
    entry = RequestLogEntry("id", "tenant", "key", "test", "videos", datetime.now(UTC), reported_cost=Decimal("1.23"))
    assert entry.cost == Decimal("1.23") and entry.image_cost is None
