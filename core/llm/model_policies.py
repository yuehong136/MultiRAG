"""Provider-independent model generation constraints."""

import re
from copy import deepcopy
from typing import Any

_CLAUDE_VERSION_RE = re.compile(r"claude-(?:opus|sonnet|haiku|fable|mythos)-(\d+)(?:-(\d{1,2}))?(?!\d)")
_CLAUDE_LEGACY_VERSION_RE = re.compile(r"claude-(\d)(?:-(\d))?-(?:opus|sonnet|haiku)")


def qwen3_requires_thinking(model_name: str) -> bool:
    """These variants reject requests with reasoning turned off."""
    name = model_name.casefold()
    return "qwen3" in name and ("-preview" in name or "2.4t-a95b" in name)


def chat_template_request_options(model_name: str, options: dict[str, Any], *, native_qwen: bool = False) -> dict[str, Any]:
    """Encode template overrides in the OpenAI-compatible extension body."""
    result = dict(options)
    value = result.pop("chat_template_kwargs", None)
    if value is not None:
        if not isinstance(value, dict):
            raise ValueError("chat_template_kwargs must be a JSON object or null.")
        body = deepcopy(result.get("extra_body") or {})
        body["chat_template_kwargs"] = {**(body.get("chat_template_kwargs") or {}), **deepcopy(value)}
        result["extra_body"] = body
    if "qwen3" not in model_name.lower():
        return result

    # The caller may pass template options after the generation config has
    # already been cleaned. Enforce the wire shape at the last merge, too.
    body = dict(result.get("extra_body") or {})
    required = qwen3_requires_thinking(model_name)
    mode = result.pop("thinking", None)
    body.pop("thinking", None)
    flag = result.pop("enable_thinking", body.pop("enable_thinking", None))
    if mode in ("enabled", "disabled"):
        flag = mode == "enabled"
    template = dict(body.get("chat_template_kwargs") or {})
    if native_qwen:
        body["enable_thinking"] = required or flag is True
        # Preserve the caller's native template, even an empty one, unless
        # an explicit override would disable mandatory reasoning.
        if required and "enable_thinking" in template:
            del template["enable_thinking"]
            if template:
                body["chat_template_kwargs"] = template
            else:
                del body["chat_template_kwargs"]
    else:
        template["enable_thinking"] = required or template.get("enable_thinking", flag) is True
        body["chat_template_kwargs"] = template
    result["extra_body"] = body
    return result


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
