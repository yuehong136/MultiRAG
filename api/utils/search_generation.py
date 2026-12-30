"""Saved and effective generation settings for search apps."""

from copy import deepcopy
from typing import Any

_PARAMETERS = (
    ("temperature", 0.1, 0, 2),
    ("top_p", 0.3, 0, 1),
    ("frequency_penalty", 0.7, -2, 2),
    ("presence_penalty", 0.4, -2, 2),
)
_INVALID = "Invalid search generation configuration."


def search_settings(settings: object, *, previous: object = None) -> dict[str, Any]:
    """Merge a partial edit, preserving the value behind a disabled control."""
    if not isinstance(settings, dict):
        raise ValueError(_INVALID)
    saved = {**previous, **settings} if isinstance(previous, dict) else dict(settings)
    for key, default, low, high in _PARAMETERS:
        enabled = saved.setdefault(f"{key}_enabled", True)
        value = saved.get(key)
        if not isinstance(enabled, bool):
            raise ValueError(_INVALID)
        if value is None:
            saved[key] = default
        elif isinstance(value, bool) or not isinstance(value, (int, float)) or not low <= value <= high:
            raise ValueError(_INVALID)
    budget = saved.get("max_tokens")
    if budget is not None and (isinstance(budget, bool) or not isinstance(budget, int) or budget < 0):
        raise ValueError(_INVALID)
    return saved


def search_generation(config: dict[str, Any], *, summary: bool = False) -> dict[str, Any]:
    """Resolve request-local model options without mutating or forwarding UI controls."""
    saved = search_settings(config.get("llm_setting", {}))
    options = {key: deepcopy(value) for key, value in saved.items() if value is not None and key != "parameter" and not key.endswith("_enabled") and (not summary or key == "max_tokens")}
    for key, default, _, _ in _PARAMETERS:
        options[key] = saved[key] if saved[f"{key}_enabled"] else default
    if summary:
        options["thinking"] = "disabled"
    return options
