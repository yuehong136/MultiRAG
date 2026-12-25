"""What a call costs, from LiteLLM's model cost map.

The gateway does not keep its own price list. It reads the cost map that
ships with the ``litellm`` dependency (the same file LiteLLM's proxy falls
back to), keeps LiteLLM's field names, and applies the same arithmetic as
``litellm.litellm_core_utils.llm_cost_calc.utils.generic_cost_per_token``
for text tokens: cached prompt tokens are charged at the cache-read rate and
taken out of the prompt, and a prompt above a ``_above_<n>k_tokens`` threshold
or inside a ``tiered_pricing`` range is charged at that tier's rates. A model
the map prices by the image and not by the token (Volcengine's Seedream) is
charged per image, as ``litellm.cost.image.providers.volcengine`` charges it.
A transcription is charged by the tokens or by the time its service reports,
never both, as ``litellm`` charges it. Speech is charged by the length of the
text where the map prices it so, else by its tokens, those of its sound at
their own rate.

The file is read from disk; ``litellm`` itself is not imported, so the data
plane does not pay its import time. Prices are USD per token. A model
without a price costs ``None``, never zero.
"""

import json
import logging
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from functools import lru_cache
from importlib.util import find_spec
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_COST_MAP_FILE = "model_prices_and_context_window_backup.json"
_ABOVE = re.compile(r"^input_cost_per_token_above_(\d+)k_tokens$")
LITELLM = "litellm"
CUSTOM = "custom"

# Registered provider name -> LiteLLM ``litellm_provider`` values whose prices
# apply. Self-hosted servers and resellers are absent: their price is whatever
# the operator sets on the model.
PROVIDER_SLUGS: dict[str, tuple[str, ...]] = {
    "OpenAI": ("openai", "text-completion-openai"),
    "Tongyi-Qianwen": ("dashscope",),
    "DeepSeek": ("deepseek",),
    "Moonshot": ("moonshot",),
    "ZHIPU-AI": ("zai",),
    "MiniMax": ("minimax",),
    "VolcEngine": ("volcengine",),
    "NovitaAI": ("novita",),
    "OpenRouter": ("openrouter",),
    "xAI": ("xai",),
    "Groq": ("groq",),
    "TogetherAI": ("together_ai",),
    "DeepInfra": ("deepinfra",),
    "Mistral": ("mistral",),
    "Anthropic": ("anthropic",),
    "Gemini": ("gemini",),
}


def _decimal(value: Any) -> Decimal | None:
    if isinstance(value, bool) or not isinstance(value, int | float | str | Decimal):
        return None
    try:
        number = Decimal(str(value))
    except ArithmeticError:
        return None
    return number if number.is_finite() and number >= 0 else None


@dataclass(frozen=True, slots=True)
class Rates:
    """USD per token for one price tier."""

    input: Decimal
    output: Decimal = Decimal(0)
    # ``None`` charges cached prompt tokens like any other prompt token.
    cache_read: Decimal | None = None
    # Prompt tokens written to the cache (Anthropic); ``None`` charges them like any other prompt token.
    cache_write: Decimal | None = None
    # Image tokens of an image model, read and made (LiteLLM's ``*_cost_per_image_token``); ``None`` charges them like text.
    input_image: Decimal | None = None
    output_image: Decimal | None = None
    cache_read_image: Decimal | None = None
    # Audio tokens a transcription read (LiteLLM's ``input_cost_per_audio_token``); ``None`` charges them like text.
    input_audio: Decimal | None = None
    # Audio tokens a speech model made (LiteLLM's ``output_cost_per_audio_token``); ``None`` charges them like text.
    output_audio: Decimal | None = None


# LiteLLM's price steps for a Volcengine image, by its pixels: with the 5% Ark allows on each side, up to 1536x1536
# at the ``_1K`` price and up to 2048x2048 at the ``_2K`` one. A larger image is charged the first price the map has
# of ``_VOLCENGINE_TOP_STEPS``: its own step where Ark lists one, else the step below.
_VOLCENGINE_STEPS = (("1K", int(1536 * 1536 * 1.05 * 1.05)), ("2K", int(2048 * 2048 * 1.05 * 1.05)))
_VOLCENGINE_TOP_STEPS = ("4K", "2K")


@dataclass(frozen=True, slots=True)
class ImageRates:
    """USD per image, for a model the cost map prices by the image (``output_cost_per_image``) and not by the token."""

    # A made image whose size the answer does not say.
    output: Decimal
    # ``(pixels up to, rate)``, ascending: the map's ``output_cost_per_image_<step>`` keys.
    by_pixels: tuple[tuple[int, Decimal], ...] = ()
    # A made image larger than every step above; ``None`` charges it like one of unknown size.
    largest: Decimal | None = None
    # An image given to work from (``input_cost_per_image``); ``None`` charges nothing for it.
    input: Decimal | None = None
    free_inputs: int = 0
    # Ark can price each returned layer (including the base) differently from an ordinary image.
    layers: "ImageRates | None" = None

    def cost(self, input_images: int, generated_images: int, image_pixels: Sequence[int]) -> Decimal:
        largest = self.largest if self.largest is not None else self.output
        sized = sum((next((rate for upper, rate in self.by_pixels if pixels <= upper), largest) for pixels in image_pixels[:generated_images]), Decimal(0))
        unsized = max(generated_images - len(image_pixels), 0) * self.output
        return sized + unsized + max(input_images - self.free_inputs, 0) * (self.input or Decimal(0))

    def span(self) -> tuple[Decimal, Decimal]:
        """The lowest and the highest price of an image it makes."""
        rates = [self.output, *(rate for _, rate in self.by_pixels), *([self.largest] if self.largest is not None else [])]
        return min(rates), max(rates)


@dataclass(frozen=True, slots=True)
class ModelPrice:
    """The rates of one model and where they come from."""

    base: Rates
    source: str = LITELLM
    # Set for a model priced by the image: its calls cost what their images cost, and ``base`` charges nothing.
    images: ImageRates | None = None
    # USD per second of audio, for a transcription whose service reports time. A model that has only this price has a
    # ``base`` that charges nothing; one that has both is charged by whichever its answer reports.
    per_second: Decimal | None = None
    # USD per character of the text, for a speech model the map prices so; its ``base`` charges nothing.
    per_character: Decimal | None = None
    # ``(prompt tokens above, rates)``, ascending: LiteLLM's ``_above_<n>k_tokens`` keys.
    above: tuple[tuple[int, Rates], ...] = ()
    # ``(prompt tokens up to, rates)``, ascending: LiteLLM's ``tiered_pricing`` ranges.
    ranges: tuple[tuple[float, Rates], ...] = ()
    max_input_tokens: int | None = None
    max_output_tokens: int | None = None

    @property
    def timed(self) -> bool:
        """Whether the model has a price for time alone, so that tokens it reports cost nothing by themselves."""
        return self.per_second is not None and not self.base.input and not self.base.output

    @property
    def by_tokens(self) -> bool:
        """Whether tokens are what the model is charged by, and not its images, the time or the length of a text."""
        return self.images is None and self.per_character is None and not self.timed

    def rates_for(self, prompt_tokens: int) -> Rates:
        if self.ranges:
            # ``lo < tokens <= hi``; a prompt beyond the last range uses the last tier.
            return next((rates for upper, rates in self.ranges if prompt_tokens <= upper), self.ranges[-1][1])
        chosen = self.base
        for threshold, rates in self.above:
            if prompt_tokens > threshold:
                chosen = rates
        return chosen

    def cost(
        self,
        prompt_tokens: int | None,
        completion_tokens: int | None,
        cache_read_tokens: int | None = None,
        cache_write_tokens: int | None = None,
        *,
        input_image_tokens: int | None = None,
        output_image_tokens: int | None = None,
        input_images: int | None = None,
        generated_images: int | None = None,
        image_pixels: Sequence[int] = (),
        layer_decomposition: bool = False,
        input_audio_tokens: int | None = None,
        audio_seconds: Decimal | None = None,
        output_audio_tokens: int | None = None,
        characters: int | None = None,
    ) -> Decimal | None:
        """The price of one call, or ``None`` when its usage is unknown.

        The image tokens are part of the prompt and of the completion. An image model prices them apart from text,
        and its output above all: charged as text, a generated image would cost next to nothing. A model priced by
        the image is charged for the images it was given and made, whatever tokens it reports.
        """
        if self.images is not None:
            if input_images is None and generated_images is None:
                return None
            image_rates = self.images.layers if layer_decomposition and self.images.layers else self.images
            return image_rates.cost(input_images or 0, generated_images or 0, image_pixels)
        if self.per_character is not None:
            return characters * self.per_character if characters is not None else None
        counted = prompt_tokens is not None or completion_tokens is not None
        if self.per_second is not None and (self.timed or not counted):
            return audio_seconds * self.per_second if audio_seconds is not None else None
        if not counted:
            return None
        prompt, completion = prompt_tokens or 0, completion_tokens or 0
        rates = self.rates_for(prompt)
        # OpenAI-shaped usage counts cached tokens inside the prompt.
        cached = min(cache_read_tokens or 0, prompt)
        written = min(cache_write_tokens or 0, prompt - cached)
        cache_rate = rates.cache_read if rates.cache_read is not None else rates.input
        write_rate = rates.cache_write if rates.cache_write is not None else rates.input
        image_in = min(input_image_tokens or 0, prompt - cached - written)
        image_out = min(output_image_tokens or 0, completion)
        audio_in = min(input_audio_tokens or 0, prompt - cached - written - image_in)
        audio_out = min(output_audio_tokens or 0, completion - image_out)
        audio_in_rate = rates.input_audio if rates.input_audio is not None else rates.input
        audio_out_rate = rates.output_audio if rates.output_audio is not None else rates.output
        image_in_rate = rates.input_image if rates.input_image is not None else rates.input
        image_out_rate = rates.output_image if rates.output_image is not None else rates.output
        text = (prompt - cached - written - image_in - audio_in) * rates.input + cached * cache_rate + written * write_rate + (completion - image_out - audio_out) * rates.output
        return text + image_in * image_in_rate + image_out * image_out_rate + audio_in * audio_in_rate + audio_out * audio_out_rate


def custom_price(input_cost_per_token: Decimal | None, output_cost_per_token: Decimal | None, cache_read_input_token_cost: Decimal | None) -> ModelPrice | None:
    """An operator's price for a model; it needs at least the input rate."""
    if input_cost_per_token is None:
        return None
    return ModelPrice(base=Rates(input=input_cost_per_token, output=output_cost_per_token or Decimal(0), cache_read=cache_read_input_token_cost), source=CUSTOM)


def _rates(entry: Mapping[str, Any], suffix: str = "", fallback: Rates | None = None) -> Rates | None:
    cost = _decimal(entry.get(f"input_cost_per_token{suffix}"))
    if cost is None:
        return None
    output = _decimal(entry.get(f"output_cost_per_token{suffix}"))
    cache_read = _decimal(entry.get(f"cache_read_input_token_cost{suffix}"))
    cache_write = _decimal(entry.get(f"cache_creation_input_token_cost{suffix}"))
    input_image = _decimal(entry.get(f"input_cost_per_image_token{suffix}"))
    output_image = _decimal(entry.get(f"output_cost_per_image_token{suffix}"))
    cached_image = _decimal(entry.get(f"cache_read_input_image_token_cost{suffix}"))
    input_audio = _decimal(entry.get(f"input_cost_per_audio_token{suffix}"))
    output_audio = _decimal(entry.get(f"output_cost_per_audio_token{suffix}"))
    return Rates(
        input=cost,
        output=output if output is not None else (fallback.output if fallback else Decimal(0)),
        cache_read=cache_read if cache_read is not None else (fallback.cache_read if fallback else None),
        cache_write=cache_write if cache_write is not None else (fallback.cache_write if fallback else None),
        input_image=input_image if input_image is not None else (fallback.input_image if fallback else None),
        output_image=output_image if output_image is not None else (fallback.output_image if fallback else None),
        cache_read_image=cached_image if cached_image is not None else (fallback.cache_read_image if fallback else None),
        input_audio=input_audio if input_audio is not None else (fallback.input_audio if fallback else None),
        output_audio=output_audio if output_audio is not None else (fallback.output_audio if fallback else None),
    )


def _limit(value: Any) -> int | None:
    return value if type(value) is int and value > 0 else None


def _image_rates(entry: Mapping[str, Any]) -> ImageRates | None:
    output = _decimal(entry.get("output_cost_per_image"))
    if output is None:
        return None
    given = _decimal(entry.get("input_cost_per_image"))
    if entry.get("litellm_provider") != "volcengine":
        return ImageRates(output=output, input=given)
    nested = entry.get("provider_specific_entry")
    ark = nested.get("volcengine_image") if isinstance(nested, Mapping) else None
    own = ark if isinstance(ark, Mapping) else {}
    free = _limit(own.get("free_input_images")) or 0

    def rates(*sources: tuple[Mapping[str, Any], str], layers: ImageRates | None = None) -> ImageRates:
        # LiteLLM checks the layer tiers before regular tiers. For a large image each source
        # tries 4K and then 2K, before proceeding to the next source.
        def step(*names: str) -> Decimal | None:
            return next((price for source, prefix in sources for name in names if (price := _decimal(source.get(f"{prefix}output_cost_per_image_{name}"))) is not None), None)

        steps = tuple((upper, price if (price := step(name)) is not None else output) for name, upper in _VOLCENGINE_STEPS) if step("1K", "2K", "4K") is not None else ()
        return ImageRates(output=output, by_pixels=steps, largest=step(*_VOLCENGINE_TOP_STEPS), input=given, free_inputs=free, layers=layers)

    ordinary = ((own, ""), (entry, ""))
    layers = rates((own, "layer_"), *ordinary) if any(_decimal(own.get(f"layer_output_cost_per_image_{step}")) is not None for step in ("1K", "2K", "4K")) else None
    return rates(*ordinary, layers=layers)


def _per_second(entry: Mapping[str, Any]) -> Decimal | None:
    """What a second of audio costs a transcription model.

    Only entries of that kind are read: elsewhere the map uses the same names for the seconds a machine ran.
    ``litellm.cost_calculator`` takes the output rate where it is above zero, else the input rate.
    """
    if entry.get("mode") != "audio_transcription":
        return None
    return _decimal(entry.get("output_cost_per_second")) or _decimal(entry.get("input_cost_per_second"))


def _per_character(entry: Mapping[str, Any]) -> Decimal | None:
    """What a character of its text costs a speech model. Only entries of that kind are read: old chat models have the same name for another price."""
    return _decimal(entry.get("input_cost_per_character")) if entry.get("mode") == "audio_speech" else None


def price_from_entry(entry: Mapping[str, Any]) -> ModelPrice | None:
    """One cost map entry as a price; ``None`` when it has no per-token input rate and no price per image, per second of audio or per character."""
    ranges: list[tuple[float, Rates]] = []
    for tier in entry.get("tiered_pricing") or []:
        bounds = tier.get("range") if isinstance(tier, dict) else None
        rates = _rates(tier) if isinstance(tier, dict) else None
        if rates is not None and isinstance(bounds, list) and len(bounds) == 2 and isinstance(bounds[1], int | float):
            ranges.append((float(bounds[1]), rates))
    base = _rates(entry) or (min(ranges, key=lambda item: item[0])[1] if ranges else None)
    per_second = _per_second(entry)
    if base is None:
        if per_second is not None:
            return ModelPrice(base=Rates(input=Decimal(0)), per_second=per_second)
        per_character = _per_character(entry)
        if per_character is not None:
            return ModelPrice(base=Rates(input=Decimal(0)), per_character=per_character)
        images = _image_rates(entry)
        return ModelPrice(base=Rates(input=Decimal(0)), images=images) if images is not None else None
    above = []
    for name in entry:
        match = _ABOVE.match(name)
        rates = _rates(entry, name.removeprefix("input_cost_per_token"), base) if match else None
        if match and rates is not None:
            above.append((int(match.group(1)) * 1000, rates))
    return ModelPrice(
        base=base,
        above=tuple(sorted(above, key=lambda item: item[0])),
        ranges=tuple(sorted(ranges, key=lambda item: item[0])),
        max_input_tokens=_limit(entry.get("max_input_tokens")) or _limit(entry.get("max_tokens")),
        max_output_tokens=_limit(entry.get("max_output_tokens")),
        per_second=per_second,
    )


class PriceTable:
    """LiteLLM's cost map, looked up by registered provider and upstream model name."""

    def __init__(self, entries: Mapping[str, Any]) -> None:
        self._entries = {name.lower(): entry for name, entry in entries.items() if isinstance(entry, dict)}

    def __len__(self) -> int:
        return len(self._entries)

    def _entry(self, provider: str, model_name: str) -> Mapping[str, Any] | None:
        slugs = PROVIDER_SLUGS.get(provider)
        if not slugs or not model_name:
            return None
        name = model_name.lower()
        for slug in slugs:
            entry = self._entries.get(f"{slug}/{name}")
            if entry is not None:
                return entry
        # OpenAI models are listed without a prefix; the entry names its provider.
        entry = self._entries.get(name)
        return entry if entry is not None and entry.get("litellm_provider") in slugs else None

    def lookup(self, provider: str, model_name: str) -> ModelPrice | None:
        entry = self._entry(provider, model_name)
        return price_from_entry(entry) if entry is not None else None

    def limits(self, provider: str, model_name: str) -> tuple[int | None, int | None]:
        """The model's input window and largest output in tokens; ``None`` for what is not listed."""
        entry = self._entry(provider, model_name)
        if entry is None:
            return None, None
        return _limit(entry.get("max_input_tokens")) or _limit(entry.get("max_tokens")), _limit(entry.get("max_output_tokens"))

    def supports_reasoning(self, provider: str, model_name: str) -> bool:
        """LiteLLM's ``supports_reasoning`` for the model; false when it is not listed."""
        entry = self._entry(provider, model_name)
        return entry is not None and entry.get("supports_reasoning") is True

    def supports_vision(self, provider: str, model_name: str) -> bool:
        """LiteLLM's ``supports_vision`` for the model; false when it is not listed."""
        entry = self._entry(provider, model_name)
        return entry is not None and entry.get("supports_vision") is True

    def supported_endpoints(self, provider: str, model_name: str) -> tuple[str, ...]:
        """The paths of OpenAI's API the model is served on, as LiteLLM lists them; empty when it lists none."""
        entry = self._entry(provider, model_name)
        listed = entry.get("supported_endpoints") if entry is not None else None
        return tuple(path for path in listed if isinstance(path, str)) if isinstance(listed, list) else ()

    def shutdown_date(self, provider: str, model_name: str) -> str | None:
        """The day (``YYYY-MM-DD``) the provider stops serving the model, LiteLLM's ``deprecation_date``; ``None`` when it lists none."""
        entry = self._entry(provider, model_name)
        listed = entry.get("deprecation_date") if entry is not None else None
        try:
            return date.fromisoformat(listed).isoformat() if isinstance(listed, str) else None
        except ValueError:
            return None


def cost_map_path() -> Path | None:
    spec = find_spec("litellm")
    locations = list(spec.submodule_search_locations or []) if spec else []
    path = Path(locations[0]) / _COST_MAP_FILE if locations else None
    return path if path is not None and path.is_file() else None


_installed: PriceTable | None = None


def default_table() -> PriceTable:
    """The price table in use: the last one fetched, else the one bundled with ``litellm``."""
    return _installed if _installed is not None else bundled_table()


def install_table(entries: Mapping[str, Any] | None) -> None:
    """Use a fetched cost map from now on; ``None`` returns to the bundled one."""
    global _installed
    _installed = PriceTable(entries) if entries is not None else None


@lru_cache(maxsize=1)
def bundled_table() -> PriceTable:
    """The cost map bundled with the installed ``litellm``; empty when it cannot be read."""
    path = cost_map_path()
    if path is None:
        logger.warning("model gateway: LiteLLM cost map not found; calls are recorded without a cost unless a model has its own price")
        return PriceTable({})
    try:
        entries = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        logger.exception("model gateway: failed to read the LiteLLM cost map at %s", path)
        return PriceTable({})
    return PriceTable(entries if isinstance(entries, dict) else {})


def resolve_price(provider: str, model_name: str, custom: ModelPrice | None = None, table: PriceTable | None = None) -> ModelPrice | None:
    """The operator's price when there is one, else LiteLLM's."""
    if custom is not None:
        # Context limits are facts about the model, whoever prices it.
        listed = (table or default_table()).lookup(provider, model_name)
        if listed is None:
            return custom
        return ModelPrice(base=custom.base, source=CUSTOM, max_input_tokens=listed.max_input_tokens, max_output_tokens=listed.max_output_tokens)
    return (table or default_table()).lookup(provider, model_name)
