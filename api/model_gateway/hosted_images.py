"""Responses image-generation accounting. Only scalar billing facts may reach the log."""

import re
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from api.model_gateway.pricing import resolve_price

_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}")
_COUNTS = ("input_tokens", "output_tokens", "total_tokens", "cached_tokens")
_MAX_ITEMS = 4096


def _number(value: Any) -> int | None:
    return value if type(value) is int and 0 <= value < 2**63 else None


def _tools(payload: dict[str, Any]) -> list[dict[str, Any]]:
    tools = payload.get("tools")
    return [tool for tool in tools if isinstance(tool, dict) and tool.get("type") == "image_generation"] if isinstance(tools, list) else []


def declares_images(payload: dict[str, Any]) -> bool:
    choice = payload.get("tool_choice")
    if choice == "none":
        return False
    if isinstance(choice, dict) and choice.get("type") == "allowed_tools":
        return bool(_tools(choice))
    return bool(_tools(payload)) or (isinstance(choice, dict) and choice.get("type") == "image_generation")


def requires_images(payload: dict[str, Any]) -> bool:
    choice = payload.get("tool_choice")
    if isinstance(choice, dict):
        return choice.get("type") == "image_generation" or (choice.get("type") == "allowed_tools" and choice.get("mode") == "required" and requires_images({**choice, "tool_choice": "required"}))
    return choice == "required" and bool(_tools(payload)) and len(_tools(payload)) == len(payload["tools"])


def image_model(payload: dict[str, Any], fallback: str | None = None) -> str | None:
    names = [tool.get("model") for tool in _tools(payload)]
    if all(name is None for name in names):
        return fallback
    if isinstance(names[0], str) and _MODEL.fullmatch(names[0]) and all(name == names[0] for name in names):
        return str(names[0])
    return None


def _counts(raw: dict[str, Any]) -> dict[str, Any]:
    details: dict[str, Any] = {name: value for name in _COUNTS if (value := _number(raw.get(name))) is not None}
    for prefix in ("input", "output", "cached"):
        group = prefix + "_tokens_details"
        fields = raw.get(group)
        if isinstance(fields, dict):
            names = ("cached_text_tokens", "cached_image_tokens") if prefix == "cached" else ("text_tokens", "image_tokens")
            details[group] = {name: value for name in names if (value := _number(fields.get(name))) is not None}
    return details


def _cost(details: dict[str, Any], provider: str) -> Decimal | None:
    # Only a known image price can be used. Unknown cache splits must not be
    # priced as text cache, which would silently discount arbitrary image input.
    model = details.get("model")
    if not model or not provider:
        return None
    price = resolve_price(provider, model)
    if price is None:
        return None
    prompt, output = details.get("input_tokens"), details.get("output_tokens")
    if prompt is None or output is None or prompt + output != details.get("total_tokens", prompt + output):
        return None
    if not output and details.get("generated_images"):
        return None
    inputs = details.get("input_tokens_details", {})
    images = inputs.get("image_tokens")
    if images is None or images > prompt or images + inputs.get("text_tokens", prompt - images) != prompt:
        return None
    outputs = details.get("output_tokens_details", {})
    made = outputs.get("image_tokens", output - outputs.get("text_tokens", 0))
    if not 0 <= made <= output or made + outputs.get("text_tokens", output - made) != output:
        return None
    cached = details.get("cached_tokens_details", {})
    total_cached = details.get("cached_tokens", sum(cached.values()))
    if images and prompt != images and total_cached and not cached:
        return None
    cached_images = cached.get("cached_image_tokens", total_cached - cached.get("cached_text_tokens", 0) if images else 0)
    cached_text = cached.get("cached_text_tokens", total_cached - cached_images)
    if cached_images + cached_text != total_cached or not 0 <= cached_images <= images or not 0 <= cached_text <= prompt - images:
        return None
    rates = price.rates_for(prompt)
    if rates.output_image is None or (images and rates.input_image is None) or (cached_text and rates.cache_read is None) or (output > made and not rates.output):
        return None
    # Keep the full input for tier selection. ModelPrice initially prices every cache hit
    # as text, so substitute the image cache rate for the image hits only.
    amount = price.cost(prompt, output, total_cached, input_image_tokens=images - cached_images, output_image_tokens=made)
    if not cached_images or amount is None:
        return amount
    if rates.cache_read_image is None:
        return None
    text_cache_rate = rates.cache_read if rates.cache_read is not None else rates.input
    return amount + cached_images * (rates.cache_read_image - text_cache_rate)


@dataclass
class HostedImages:
    """Count final image items across output_item.done and the response snapshot, never previews."""

    requested_model: str | None = None
    provider: str = "OpenAI"
    _calls: set[str] = field(default_factory=set)
    _made: set[str] = field(default_factory=set)
    _models: set[str] = field(default_factory=set)
    _ids_by_index: dict[int, str] = field(default_factory=dict)

    def see(self, item: Any, index: Any) -> None:
        if not isinstance(item, dict) or item.get("type") != "image_generation_call":
            return
        identity = item.get("id") or item.get("call_id")
        position = _number(index)
        if isinstance(identity, str) and 0 < len(identity) <= 256:
            key = "id:" + identity
            if position is not None:
                # A done event may omit the ID supplied by the final snapshot, or vice versa.
                # Promote the anonymous observation without losing a result seen only there.
                anonymous = f"index:{position}"
                self._calls.discard(anonymous)
                if anonymous in self._made:
                    self._made.remove(anonymous)
                    self._made.add(key)
                if len(self._ids_by_index) < _MAX_ITEMS:
                    self._ids_by_index[position] = key
        elif position is not None:
            key = self._ids_by_index.get(position, f"index:{position}")
        else:
            return
        if len(self._calls) >= _MAX_ITEMS and key not in self._calls:
            return
        self._calls.add(key)
        if isinstance(model := item.get("model"), str) and _MODEL.fullmatch(model):
            self._models.add(model)
        if item.get("status") in (None, "completed") and isinstance(item.get("result"), str) and item["result"]:
            self._made.add(key)

    def report(self, response: dict[str, Any]) -> dict[str, Any] | None:
        output = response.get("output")
        if isinstance(output, list):
            for index, item in enumerate(output):
                self.see(item, index)
        tools = response.get("tool_usage")
        raw = tools.get("image_gen") if isinstance(tools, dict) else None
        details = _counts(raw) if isinstance(raw, dict) else {}
        if not self._calls and not any(details.get(key) for key in _COUNTS):
            return None
        model = image_model(response, self.requested_model)
        if self._models:
            model = next(iter(self._models)) if len(self._models) == 1 else None
        details.update(model=model, calls=len(self._calls), generated_images=len(self._made))
        cost = _cost(details, self.provider)
        details["cost_usd"] = str(cost) if cost is not None else None
        details["cost_status"] = "estimated" if cost is not None else "unknown"
        return details
