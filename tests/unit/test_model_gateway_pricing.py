"""Prices from LiteLLM's cost map and the arithmetic applied to a call's usage."""

import json
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest

from api.model_gateway import management, pricing
from api.model_gateway.directory import DirectoryModel
from api.model_gateway.limits import Limits
from api.model_gateway.pricing import CUSTOM, LITELLM, ImageRates, ModelPrice, PriceTable, Rates, custom_price, default_table, price_from_entry, resolve_price
from api.model_gateway.store import RequestLogEntry
from api.model_gateway.usage import image_usage_from_payload

D = Decimal
TABLE = PriceTable(
    {
        "sample_spec": {"input_cost_per_token": 0, "litellm_provider": "one of ..."},
        "gpt-4o": {
            "litellm_provider": "openai",
            "input_cost_per_token": 2.5e-06,
            "output_cost_per_token": 1e-05,
            "cache_read_input_token_cost": 1.25e-06,
            "max_input_tokens": 128000,
            "max_output_tokens": 16384,
        },
        "dashscope/qwen-plus": {"litellm_provider": "dashscope", "input_cost_per_token": 4e-07, "output_cost_per_token": 1.2e-06, "max_input_tokens": 129024},
        "gemini/gemini-2.5-pro": {
            "litellm_provider": "gemini",
            "input_cost_per_token": 1.25e-06,
            "output_cost_per_token": 1e-05,
            "cache_read_input_token_cost": 1.25e-07,
            "input_cost_per_token_above_200k_tokens": 2.5e-06,
            "output_cost_per_token_above_200k_tokens": 1.5e-05,
        },
        "dashscope/qwen-flash": {
            "litellm_provider": "dashscope",
            "tiered_pricing": [
                {"input_cost_per_token": 5e-08, "output_cost_per_token": 4e-07, "range": [0, 256000.0]},
                {"input_cost_per_token": 2.5e-07, "output_cost_per_token": 2e-06, "range": [256000.0, 1000000.0]},
            ],
        },
        "azure/gpt-4o": {"litellm_provider": "azure", "input_cost_per_token": 9e-06},
        "dall-e-3": {"litellm_provider": "openai", "output_cost_per_image": 0.04},
    }
)


def test_vision_support_is_read_from_the_same_entry_as_the_price():
    table = PriceTable(
        {
            "gpt-4o": {"litellm_provider": "openai", "supports_vision": True},
            "dashscope/qwen-vl-max": {"litellm_provider": "dashscope", "supports_vision": True},
            "dashscope/qwen-turbo": {"litellm_provider": "dashscope", "supports_vision": False},
            "azure/gpt-4o": {"litellm_provider": "azure", "supports_vision": True},
        }
    )

    assert table.supports_vision("OpenAI", "GPT-4o") and table.supports_vision("Tongyi-Qianwen", "qwen-vl-max")
    assert not table.supports_vision("Tongyi-Qianwen", "qwen-turbo")
    # Another provider's entry, an unlisted model and a self-hosted server say nothing.
    assert not table.supports_vision("Tongyi-Qianwen", "gpt-4o")
    assert not table.supports_vision("OpenAI", "gpt-unknown")
    assert not table.supports_vision("VLLM", "gpt-4o")


def test_lookup_goes_by_provider_and_upstream_model_name():
    assert TABLE.lookup("OpenAI", "gpt-4o").base.input == D("0.0000025")
    assert TABLE.lookup("OpenAI", "GPT-4o").max_input_tokens == 128000
    assert TABLE.lookup("Tongyi-Qianwen", "qwen-plus").base.output == D("0.0000012")
    # A bare entry belongs to the provider it names; another provider's model of the same name has no price.
    assert TABLE.lookup("Tongyi-Qianwen", "gpt-4o") is None
    # Self-hosted servers and unknown models have no listed price.
    assert TABLE.lookup("VLLM", "gpt-4o") is None
    assert TABLE.lookup("OpenAI", "gpt-unknown") is None
    assert TABLE.lookup("OpenAI", "") is None
    # An entry without a per-token input rate that prices its images is a price per image, not per token.
    assert TABLE.lookup("OpenAI", "dall-e-3") == ModelPrice(base=Rates(input=D(0)), images=ImageRates(output=D("0.04")))
    # One that prices neither is no price.
    assert PriceTable({"sora": {"litellm_provider": "openai", "output_cost_per_second": 0.1}}).lookup("OpenAI", "sora") is None


def test_the_day_a_model_is_shut_down_is_read_from_the_same_entry_as_its_price():
    def dated(value: Any) -> dict[str, Any]:
        return {"litellm_provider": "openai", "deprecation_date": value}

    table = PriceTable({"leaving": dated("2027-02-26"), "staying": {"litellm_provider": "openai"}, "vague": dated("early 2027"), "odd": dated(20270226)})

    assert table.shutdown_date("OpenAI", "leaving") == "2027-02-26"
    # What is not a day is not passed on, and a name the provider does not own says nothing about its model.
    assert [table.shutdown_date("OpenAI", name) for name in ("staying", "vague", "odd", "unlisted")] == [None] * 4
    assert table.shutdown_date("OpenAI-API-Compatible", "leaving") is None
    # LiteLLM's own list still keeps the day under this name.
    entries = json.loads(pricing.cost_map_path().read_text(encoding="utf-8"))
    known = [name for name, entry in entries.items() if isinstance(entry, dict) and entry.get("litellm_provider") == "openai"]
    assert any(default_table().shutdown_date("OpenAI", name) for name in known)


def test_cached_prompt_tokens_are_charged_at_the_cache_rate_and_taken_out_of_the_prompt():
    price = TABLE.lookup("OpenAI", "gpt-4o")

    assert price.cost(1000, 500) == D("0.0025") + D("0.005")
    assert price.cost(1000, 500, 400) == 600 * D("0.0000025") + 400 * D("0.00000125") + 500 * D("0.00001")
    # More cached tokens than prompt tokens cannot make the prompt negative.
    assert price.cost(100, 0, 500) == 100 * D("0.00000125")
    # Without a cache rate cached tokens cost what any prompt token costs.
    assert TABLE.lookup("Tongyi-Qianwen", "qwen-plus").cost(1000, 0, 400) == 1000 * D("0.0000004")


def test_unknown_usage_has_no_cost_and_partial_usage_counts_what_is_known():
    price = TABLE.lookup("OpenAI", "gpt-4o")

    assert price.cost(None, None) is None
    assert price.cost(2048, None) == 2048 * D("0.0000025")
    assert price.cost(0, 0) == 0


def test_a_prompt_above_a_threshold_uses_that_tiers_rates_for_the_whole_call():
    price = TABLE.lookup("Gemini", "gemini-2.5-pro")

    assert price.cost(200_000, 10) == 200_000 * D("0.00000125") + 10 * D("0.00001")
    assert price.cost(200_001, 10) == 200_001 * D("0.0000025") + 10 * D("0.000015")
    # The tier has no cache rate of its own, so the base one applies.
    assert price.rates_for(300_000).cache_read == D("0.000000125")


def test_tiered_pricing_ranges_pick_one_tier_by_prompt_size():
    price = TABLE.lookup("Tongyi-Qianwen", "qwen-flash")

    assert price.cost(256_000, 100) == 256_000 * D("0.00000005") + 100 * D("0.0000004")
    assert price.cost(256_001, 100) == 256_001 * D("0.00000025") + 100 * D("0.000002")
    # Beyond the last range the last tier applies.
    assert price.rates_for(5_000_000).input == D("0.00000025")


def test_an_operators_price_replaces_the_listed_one_and_keeps_the_context_limits():
    custom = custom_price(D("0.000001"), D("0.000002"), None)
    priced = resolve_price("OpenAI", "gpt-4o", custom, TABLE)

    assert (priced.source, priced.base.input, priced.max_input_tokens) == (CUSTOM, D("0.000001"), 128000)
    assert priced.cost(10, 10, 5) == D("0.00003")
    assert resolve_price("VLLM", "qwen3", custom, TABLE).source == CUSTOM
    assert resolve_price("OpenAI", "gpt-4o", None, TABLE).source == LITELLM
    assert resolve_price("VLLM", "qwen3", None, TABLE) is None
    # A price needs an input rate; an output rate alone is not one.
    assert custom_price(None, D("0.000002"), None) is None


@pytest.mark.parametrize("value", [True, "abc", -1, float("nan"), None, []])
def test_malformed_rates_are_not_prices(value):
    assert price_from_entry({"input_cost_per_token": value}) is None


def test_the_cost_map_bundled_with_litellm_is_read_without_importing_it():
    import sys

    already_imported = "litellm" in sys.modules
    table = default_table()

    assert len(table) > 1000
    assert ("litellm" in sys.modules) == already_imported
    assert table.lookup("OpenAI", "gpt-4o").base.input > 0
    assert table.lookup("DeepSeek", "deepseek-chat").base.cache_read is not None
    assert table.lookup("Tongyi-Qianwen", "qwen-plus") is not None
    assert table.lookup("Moonshot", "moonshot-v1-8k") is not None


# LiteLLM's entry for an OpenAI image model: text read at one rate, images read and made at their own.
_IMAGE_MODEL = {
    "litellm_provider": "openai",
    "mode": "image_generation",
    "input_cost_per_token": 5e-06,
    "input_cost_per_image_token": 8e-06,
    "output_cost_per_image_token": 3e-05,
}


def test_image_tokens_are_charged_at_the_image_rates():
    price = PriceTable({"gpt-image-2.6-sunburst": _IMAGE_MODEL}).lookup("OpenAI", "gpt-image-2.6-sunburst")

    assert (price.base.input_image, price.base.output_image) == (D("0.000008"), D("0.00003"))
    # 20 text tokens and 100 image tokens read, 272 image tokens made.
    assert price.cost(120, 272, input_image_tokens=100, output_image_tokens=272) == 20 * D("0.000005") + 100 * D("0.000008") + 272 * D("0.00003")
    # Charged as text, the image would cost nothing: the entry has no text output rate.
    assert price.cost(120, 272) == 120 * D("0.000005")


def test_a_model_without_image_rates_charges_image_tokens_like_text():
    price = TABLE.lookup("OpenAI", "gpt-4o")

    assert price.cost(100, 50, input_image_tokens=40, output_image_tokens=50) == price.cost(100, 50)
    # More image tokens than tokens is a usage the service got wrong; it does not make the call cheaper.
    assert price.cost(10, 5, input_image_tokens=99, output_image_tokens=99) == price.cost(10, 5)


def _listed(name: str, price: ModelPrice | None = None, provider: str = "OpenAI", kind: str = "image_generation") -> dict[str, Any]:
    model = DirectoryModel(name, name, provider, "instance", provider, (kind,), (kind,), None, True, True, None, False, None, Limits(), (name,), False, 0, price)
    return management._pricing_view(model)["pricing"]


def test_the_price_shown_for_a_model_names_what_its_image_tokens_cost(monkeypatch: pytest.MonkeyPatch) -> None:
    table = PriceTable({"gpt-image-2.6-sunburst": _IMAGE_MODEL, "gpt-4o": {"litellm_provider": "openai", "input_cost_per_token": 2.5e-06, "output_cost_per_token": 1e-05}})
    monkeypatch.setattr(pricing, "default_table", lambda: table)

    # The image model's output is image tokens: its text output rate alone would read as free.
    assert _listed("gpt-image-2.6-sunburst") == {
        "source": LITELLM,
        "input_cost_per_token": 5e-06,
        "output_cost_per_token": 0.0,
        "cache_read_input_token_cost": None,
        "input_cost_per_image_token": 8e-06,
        "output_cost_per_image_token": 3e-05,
        "input_cost_per_image": None,
        "output_cost_per_image": None,
        "cost_per_second": None,
        "input_cost_per_audio_token": None,
        "input_cost_per_character": None,
        "output_cost_per_audio_token": None,
        "tiered": False,
    }
    # Where a price has no image rates, they are absent, not zero: such tokens are charged like text.
    for shown in (_listed("gpt-4o"), _listed("gpt-image-2.6-sunburst", custom_price(D("0.000001"), D("0.000002"), None))):
        assert (shown["input_cost_per_image_token"], shown["output_cost_per_image_token"]) == (None, None)


# Seedream 5.5 as LiteLLM's cost map lists it: yuan per image at 7.0 to the dollar, 0.13 up to 1536x1536 with the
# 5% Ark allows on each side, 0.23 above, 0.05 for an image given.
_SEEDREAM = {
    "litellm_provider": "volcengine",
    "mode": "image_generation",
    "output_cost_per_image": 0.032857143,
    "output_cost_per_image_1K": 0.018571429,
    "output_cost_per_image_2K": 0.032857143,
    "input_cost_per_image": 0.007142857,
}
_SMALL, _LARGE, _GIVEN = D("0.018571429"), D("0.032857143"), D("0.007142857")


def test_a_model_priced_by_the_image_is_charged_for_the_images_it_was_given_and_made():
    price = PriceTable({"volcengine/doubao-seedream-5-5-261028": _SEEDREAM}).lookup("VolcEngine", "doubao-seedream-5-5-261028")

    assert price.images == ImageRates(output=_LARGE, by_pixels=((2601123, _SMALL), (4624220, _LARGE)), largest=_LARGE, input=_GIVEN)
    # Each image is charged by its own pixels: 1K and 1.5K at the lower step, anything larger at the higher one. The
    # map lists no price above it for this model, so the largest images Ark makes are charged that one too.
    assert price.cost(None, 4096, generated_images=1, image_pixels=(1024 * 1024,)) == _SMALL
    assert price.cost(None, 9216, generated_images=1, image_pixels=(2048 * 1152,)) == _SMALL
    assert price.cost(None, 16384, generated_images=1, image_pixels=(2048 * 2048,)) == _LARGE
    assert price.cost(None, 32400, generated_images=1, image_pixels=(3840 * 2160,)) == _LARGE
    assert price.cost(None, 10162, generated_images=1, image_pixels=(1613 * 1613,)) == _LARGE
    # The images a call was given are charged too, each the same.
    assert price.cost(None, 4096, input_images=2, generated_images=1, image_pixels=(1024 * 1024,)) == _SMALL + 2 * _GIVEN
    # A split into layers: every image it returns is one image, by its own pixels.
    assert price.cost(None, 20000, input_images=1, generated_images=3, image_pixels=(2048 * 2048, 600 * 400, 300 * 300)) == _LARGE + 2 * _SMALL + _GIVEN
    # An image whose size the answer does not say is charged the listed price.
    assert price.cost(None, None, generated_images=2, image_pixels=(1024 * 1024,)) == _SMALL + _LARGE
    assert price.cost(None, None, generated_images=1) == _LARGE
    # More sizes than images billed charge the images billed.
    assert price.cost(None, None, generated_images=1, image_pixels=(1024 * 1024, 2048 * 2048)) == _SMALL
    # The tokens Ark reports are not what it charges; without a count of images the cost is unknown, not zero.
    assert price.cost(None, 4096) is None
    assert price.cost(None, None, generated_images=0) == D(0)


def test_ark_pro_free_reference_and_layer_rates_reach_the_gateway_log():
    price = price_from_entry(
        {
            "litellm_provider": "volcengine",
            "input_cost_per_image": 0.002857143,
            "output_cost_per_image": 0.085714286,
            "output_cost_per_image_1K": 0.042857143,
            "output_cost_per_image_2K": 0.085714286,
            "provider_specific_entry": {
                "volcengine_image": {
                    "free_input_images": 1,
                    "layer_output_cost_per_image_1K": 0.021428571,
                    "layer_output_cost_per_image_2K": 0.042857143,
                }
            },
        }
    )
    assert price is not None
    normal = price.cost(None, None, input_images=1, generated_images=2, image_pixels=(1024**2, 2048**2))
    assert normal == D("0.128571429")
    entry = RequestLogEntry("id", "tenant", "key", "name", "images.generations", datetime.now(UTC), price=price)
    entry.usage = image_usage_from_payload(
        {
            "usage": {"input_images": 2, "generated_images": 2},
            "data": [{"size": "2048x2048", "z_index": 0}, {"size": "512x512", "z_index": 1}],
        }
    )
    assert entry.cost == entry.image_cost == D("0.067142857")
    assert price.cost(None, None, input_images=0, generated_images=1, layer_decomposition=True) == D("0.085714286")


def test_partial_ark_tiers_are_safe_for_a_free_or_missing_rate():
    ark = {"free_input_images": True, "layer_output_cost_per_image_1K": 0, "layer_output_cost_per_image_2K": -1}
    price = price_from_entry({**_SEEDREAM, "provider_specific_entry": {"volcengine_image": ark}})
    assert price is not None
    assert price.cost(None, None, input_images=1, generated_images=2, image_pixels=(1024**2, 2048**2), layer_decomposition=True) == _LARGE + _GIVEN


# Seedream 5.5 on BytePlus as the cost map lists it since LiteLLM's change of 2026-12-16: a third step above
# 2048x2048 with the same 5%, priced in Ark's own part of the entry.
_SEEDREAM_WITH_A_TOP_STEP = {
    "litellm_provider": "volcengine",
    "mode": "image_generation",
    "output_cost_per_image": 0.035,
    "output_cost_per_image_1K": 0.02,
    "output_cost_per_image_2K": 0.035,
    "input_cost_per_image": 0.008,
    "provider_specific_entry": {"volcengine_image": {"output_cost_per_image_4K": 0.079}},
}


# The sizes on either side of each cutoff are LiteLLM's own test cases (tests/unit/cost/image/providers/test_volcengine.py).
@pytest.mark.parametrize(
    ("width", "height", "expected"),
    [(1024, 1024, "0.02"), (1612, 1612, "0.02"), (1613, 1613, "0.035"), (2150, 2150, "0.035"), (2151, 2151, "0.079"), (2560, 2560, "0.079"), (3840, 2160, "0.079")],
)
def test_an_image_past_the_second_cutoff_is_charged_the_top_step(width: int, height: int, expected: str) -> None:
    price = price_from_entry(_SEEDREAM_WITH_A_TOP_STEP)

    assert price.images == ImageRates(output=D("0.035"), by_pixels=((2601123, D("0.02")), (4624220, D("0.035"))), largest=D("0.079"), input=D("0.008"))
    assert price.cost(None, None, generated_images=1, image_pixels=(width * height,)) == D(expected)


def test_a_step_is_priced_from_arks_own_part_of_the_entry_first_and_a_missing_one_falls_back() -> None:
    # Ark's own part wins over the entry for the same step.
    both = price_from_entry({**_SEEDREAM_WITH_A_TOP_STEP, "output_cost_per_image_4K": 0.5})
    assert both.cost(None, None, generated_images=1, image_pixels=(2560 * 2560,)) == D("0.079")
    # The step may also be listed on the entry itself.
    beside = price_from_entry({**_SEEDREAM, "output_cost_per_image_4K": 0.074285714})
    assert beside.cost(None, None, generated_images=1, image_pixels=(2560 * 2560,)) == D("0.074285714")
    # Without a top price the largest images are charged the step below; a step without a price, the listed one.
    partial = price_from_entry({"litellm_provider": "volcengine", "output_cost_per_image": 9.0, "output_cost_per_image_2K": 2.0})
    assert [partial.cost(None, None, generated_images=1, image_pixels=(side * side,)) for side in (1024, 2048, 2560)] == [D("9.0"), D("2.0"), D("2.0")]
    # An image of unknown size is charged the listed price, whatever the steps say.
    assert partial.cost(None, None, generated_images=1) == D("9.0")
    # An entry with no step at all is one flat price.
    assert price_from_entry({"litellm_provider": "volcengine", "output_cost_per_image": 0.03}).images == ImageRates(output=D("0.03"))


def test_the_size_steps_are_volcengines_and_other_per_image_prices_are_flat():
    entry = {"litellm_provider": "fal_ai", "output_cost_per_image": 0.03, "output_cost_per_image_1K": 0.01, "output_cost_per_image_2K": 0.05, "output_cost_per_image_4K": 0.09}

    assert price_from_entry(entry).images == ImageRates(output=D("0.03"))
    # A per-token price wins where an entry has both: the gateway then charges the tokens the service reports.
    both = price_from_entry({**_SEEDREAM, "input_cost_per_token": 1e-06, "output_cost_per_image_token": 1.6e-06})
    assert both.images is None and both.cost(10, 100, output_image_tokens=100) == 10 * D("0.000001") + 100 * D("0.0000016")


def test_the_price_shown_for_a_model_priced_by_the_image_is_per_image(monkeypatch: pytest.MonkeyPatch) -> None:
    table = PriceTable({"volcengine/doubao-seedream-5-5-261028": _SEEDREAM, "dall-e-3": {"litellm_provider": "openai", "output_cost_per_image": 0.04}})
    monkeypatch.setattr(pricing, "default_table", lambda: table)

    # No price per token is shown: zero would read as free.
    assert _listed("doubao-seedream-5-5-261028", provider="VolcEngine") == {
        "source": LITELLM,
        "input_cost_per_token": None,
        "output_cost_per_token": None,
        "cache_read_input_token_cost": None,
        "input_cost_per_image_token": None,
        "output_cost_per_image_token": None,
        "input_cost_per_image": 0.007142857,
        "output_cost_per_image": [0.018571429, 0.032857143],
        "cost_per_second": None,
        "input_cost_per_audio_token": None,
        "input_cost_per_character": None,
        "output_cost_per_audio_token": None,
        "tiered": False,
    }
    flat = _listed("dall-e-3")
    assert (flat["input_cost_per_image"], flat["output_cost_per_image"]) == (None, [0.04, 0.04])
    # The highest price shown is the top step's where the map has one.
    monkeypatch.setattr(pricing, "default_table", lambda: PriceTable({"volcengine/dola-seedream-5-5-261028": _SEEDREAM_WITH_A_TOP_STEP}))
    assert _listed("dola-seedream-5-5-261028", provider="VolcEngine")["output_cost_per_image"] == [0.02, 0.079]
    # An operator's own price is per token and replaces it.
    own = _listed("doubao-seedream-5-5-261028", custom_price(D("0.000001"), D("0.000002"), None), provider="VolcEngine")
    assert (own["source"], own["input_cost_per_token"], own["output_cost_per_image"]) == (CUSTOM, 1e-06, None)


def test_the_bundled_cost_map_prices_the_current_openai_image_models():
    price = default_table().lookup("OpenAI", "gpt-image-2")

    assert price is not None and price.base.output_image is not None and price.base.output_image > price.base.input


# Speech-to-text as LiteLLM's cost map lists it: OpenAI's current models by the second, the ones before them by the token.
_BY_THE_SECOND = {"litellm_provider": "openai", "mode": "audio_transcription", "input_cost_per_second": 7.5e-05, "output_cost_per_second": 0.0}
_BY_THE_TOKEN = {"litellm_provider": "openai", "mode": "audio_transcription", "input_cost_per_token": 2.5e-06, "input_cost_per_audio_token": 6e-06, "output_cost_per_token": 1e-05}


def _speech(entry: dict[str, Any]) -> pricing.ModelPrice:
    price = PriceTable({"heard": entry}).lookup("OpenAI", "heard")
    assert price is not None
    return price


def test_a_transcription_is_charged_by_the_seconds_or_the_tokens_its_service_reports_and_never_both():
    timed, counted, both = _speech(_BY_THE_SECOND), _speech(_BY_THE_TOKEN), _speech({**_BY_THE_TOKEN, "input_cost_per_second": 1e-04})

    assert (timed.timed, counted.timed, both.timed) == (True, False, False)
    assert timed.cost(None, None, audio_seconds=D("8")) == 8 * D("0.000075")
    # Tokens of a model that is charged for time cost nothing by themselves, and without the time the cost is not known.
    assert timed.cost(100, 20, audio_seconds=D("8")) == 8 * D("0.000075")
    assert timed.cost(100, 20) is None and timed.cost(None, None) is None

    # The audio an answer read, the text of its prompt and the text it wrote.
    assert counted.cost(110, 20, input_audio_tokens=100) == 100 * D("0.000006") + 10 * D("0.0000025") + 20 * D("0.00001")
    assert counted.cost(None, None, audio_seconds=D("8")) is None
    assert both.cost(100, 0, input_audio_tokens=100, audio_seconds=D("8")) == 100 * D("0.000006")
    assert both.cost(None, None, audio_seconds=D("8")) == 8 * D("0.0001")


# A voice as the map lists it: by the length of its text, by its tokens, and OpenAI's realtime models.
_BY_THE_CHARACTER = {"litellm_provider": "openai", "mode": "audio_speech", "input_cost_per_character": 1.5e-05}
_SPEAKS = {
    "litellm_provider": "openai",
    "mode": "realtime",
    "input_cost_per_token": 6e-07,
    "cache_read_input_token_cost": 6e-08,
    "output_cost_per_token": 2.4e-06,
    "input_cost_per_audio_token": 1e-05,
    "output_cost_per_audio_token": 2e-05,
}


def test_a_voice_is_charged_by_the_length_of_the_text_or_by_its_tokens_with_sound_at_its_own_rate():
    lettered, counted = _speech(_BY_THE_CHARACTER), _speech(_SPEAKS)

    assert (lettered.by_tokens, counted.by_tokens) == (False, True)
    # Whatever else its service reports, the text is what is charged.
    assert lettered.cost(None, None, characters=53) == lettered.cost(17, 127, characters=53) == 53 * D("0.000015")
    assert lettered.cost(17, 127) is None and lettered.cost(None, None, characters=0) == 0
    # The text read, a part of it from the cache, the sound, and the words the model wrote down besides.
    spent = counted.cost(119, 144, cache_read_tokens=64, output_audio_tokens=91, characters=53)
    assert spent == 55 * D("0.0000006") + 64 * D("0.00000006") + 91 * D("0.00002") + 53 * D("0.0000024")
    assert counted.cost(None, None, characters=53) is None
    # Without a rate of its own sound costs what text does, and more sound than output does not make a call cheaper.
    text_only = custom_price(D("0.000001"), D("0.000002"), None)
    assert text_only is not None and text_only.cost(10, 100, output_audio_tokens=90) == text_only.cost(10, 100)
    assert counted.cost(10, 100, output_audio_tokens=500) == counted.cost(10, 100, output_audio_tokens=100)


def test_a_price_per_character_is_read_for_a_voice_only():
    # Old chat models have a price under the same name, beside the one per token they are charged at.
    assert PriceTable({"heard": {**_BY_THE_CHARACTER, "mode": "chat"}}).lookup("OpenAI", "heard") is None


def test_the_price_shown_for_a_voice_is_per_character_or_names_the_tokens_of_its_sound(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pricing, "default_table", lambda: PriceTable({"lettered": _BY_THE_CHARACTER, "counted": _SPEAKS}))

    lettered, counted = _listed("lettered", kind="tts"), _listed("counted", kind="tts")
    assert (lettered["input_cost_per_character"], lettered["input_cost_per_token"], lettered["output_cost_per_token"], lettered["output_cost_per_audio_token"]) == (1.5e-05, None, None, None)
    assert (counted["input_cost_per_character"], counted["input_cost_per_token"], counted["output_cost_per_token"], counted["output_cost_per_audio_token"]) == (None, 6e-07, 2.4e-06, 2e-05)
    # What it could hear is no price of reading aloud, and a chat model's rate for sound is not shown as one.
    assert counted["input_cost_per_audio_token"] is None and _listed("counted", kind="chat")["output_cost_per_audio_token"] is None


def test_only_the_price_of_a_transcription_is_read_as_a_price_per_second_of_audio():
    # Elsewhere the map uses the same name for the seconds a machine ran, and for the seconds of a video.
    assert PriceTable({"heard": {**_BY_THE_SECOND, "mode": "chat"}}).lookup("OpenAI", "heard") is None
    assert _speech({**_BY_THE_SECOND, "output_cost_per_second": 0.0002}).per_second == D("0.0002")


def test_the_price_shown_for_a_speech_model_is_per_second_or_names_its_audio_tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pricing, "default_table", lambda: PriceTable({"timed": _BY_THE_SECOND, "counted": _BY_THE_TOKEN}))

    timed, counted = _listed("timed", kind="speech2text"), _listed("counted", kind="speech2text")
    # No price per token: zero would read as free.
    assert (timed["cost_per_second"], timed["input_cost_per_token"], timed["output_cost_per_token"], timed["input_cost_per_audio_token"]) == (7.5e-05, None, None, None)
    assert (counted["cost_per_second"], counted["input_cost_per_token"], counted["output_cost_per_token"], counted["input_cost_per_audio_token"]) == (None, 2.5e-06, 1e-05, 6e-06)
    # What a chat model hears is charged like the text it reads, so no other rate is shown for it.
    assert _listed("counted", kind="chat")["input_cost_per_audio_token"] is None


def test_the_bundled_cost_map_prices_openais_current_speech_models():
    prices = {name: default_table().lookup("OpenAI", name) for name in ("gpt-transcribe", "gpt-live-transcribe", "whisper-1")}

    assert all(price is not None and price.timed for price in prices.values())
    # OpenAI's price page: $0.0045 and $0.017 a minute.
    assert [round(60 * price.per_second, 6) for price in prices.values() if price is not None and price.per_second is not None][:2] == [D("0.0045"), D("0.017")]
