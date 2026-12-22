"""Provider-independent model generation constraints."""

import re
from typing import Any

_CLAUDE_VERSION_RE = re.compile(r"claude-(?:opus|sonnet|haiku|fable|mythos)-(\d+)(?:-(\d{1,2}))?(?!\d)")
_CLAUDE_LEGACY_VERSION_RE = re.compile(r"claude-(\d)(?:-(\d))?-(?:opus|sonnet|haiku)")


def uses_modern_openai_parameters(model_name: str) -> bool:
    """Families using completion limits without caller-supplied sampling controls."""
    name = model_name.lower()
    return "gpt-5" in name or "gpt-6" in name


def apply_claude_sampling_policy(model_name: str, *targets: dict[str, Any]) -> None:
    """Normalize Anthropic and regional Bedrock names before applying policy."""
    if "claude" not in model_name:
        return
    if any(marker in model_name for marker in ("claude-opus-4-7", "claude-opus-4-8", "claude-sonnet-5", "claude-fable", "claude-mythos")):
        for target in targets:
            for key in ("temperature", "top_p", "top_k"):
                target.pop(key, None)
        return
    match = _CLAUDE_VERSION_RE.search(model_name) or _CLAUDE_LEGACY_VERSION_RE.search(model_name)
    if match and (int(match[1]), int(match[2] or 0)) < (4, 1):
        return
    if any("temperature" in target for target in targets) and any("top_p" in target for target in targets):
        for target in targets:
            target.pop("top_p", None)


_TOOL_OPTIONS = frozenset({"tools", "tool_choice", "parallel_tool_calls", "functions", "function_call"})


def without_tool_options(options: dict[str, Any]) -> dict[str, Any]:
    """Copy only request options. Keep tool history and unrelated generation settings intact."""
    filtered = {key: value for key, value in options.items() if key not in _TOOL_OPTIONS}
    for key in ("extra_body", "chat_template_kwargs"):
        if isinstance(filtered.get(key), dict):
            filtered[key] = without_tool_options(filtered[key])
    return filtered
