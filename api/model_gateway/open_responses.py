"""The Responses API's response object, filled in to what the Open Responses specification requires.

``/v1/responses`` is relayed, not rebuilt, and services that offer the API do not all fill the response object
in. The specification (https://www.openresponses.org) requires every field of it, a ``null`` standing for
"none". DashScope, measured with ``qwen3.5-flash`` on 2026-12-03, leaves ten out (``truncation``, ``error``,
``instructions``, ``reasoning`` and others) and ``strict`` on each tool. The OpenAI SDKs and Codex read such an
answer without complaint; a client that checks what it reads against the specification refuses it.

What is missing is put in here: from the request where the field repeats what the caller asked for, and as
the specification's "none" or the API's own default otherwise. Nothing a service sent is changed, so an answer
that lacks nothing goes on byte for byte.
"""

import copy
from collections.abc import Mapping
from typing import Any

# What the response repeats from the request: the types the specification gives the field, and what stands for
# "the caller did not say".
_REPEATED: dict[str, tuple[tuple[type, ...], Any]] = {
    "previous_response_id": ((str,), None),
    "instructions": ((str,), None),
    "tool_choice": ((str, dict), "auto"),
    "truncation": ((str,), "disabled"),
    "parallel_tool_calls": ((bool,), True),
    "top_p": ((int, float), 1),
    "presence_penalty": ((int, float), 0),
    "frequency_penalty": ((int, float), 0),
    "top_logprobs": ((int,), 0),
    "temperature": ((int, float), 1),
    "max_output_tokens": ((int,), None),
    "max_tool_calls": ((int,), None),
    "store": ((bool,), True),
    "background": ((bool,), False),
    "service_tier": ((str,), "default"),
    "metadata": ((dict,), {}),
    "safety_identifier": ((str,), None),
    "prompt_cache_key": ((str,), None),
}
# What only the service can say; ``null`` is the specification's word for "nothing to report".
_REPORTED = ("completed_at", "incomplete_details", "error", "usage")
_TOOL_FIELDS = ("description", "parameters", "strict")


def _stated(value: Any, types: tuple[type, ...]) -> bool:
    # ``True`` is an ``int`` to Python and not a number to the API.
    return isinstance(value, types) and (bool in types or not isinstance(value, bool))


def _tools(request: Mapping[str, Any]) -> list[Any]:
    tools = request.get("tools")
    return copy.deepcopy(tools) if isinstance(tools, list) else []


def _complete_tools(tools: list[Any], request: Mapping[str, Any]) -> bool:
    """Give each function tool the fields the specification lists; the caller's own wording of a tool comes first."""
    asked = {tool.get("name"): tool for tool in _tools(request) if isinstance(tool, dict) and tool.get("type") == "function"}
    changed = False
    for tool in tools:
        if not isinstance(tool, dict) or tool.get("type") != "function":
            continue
        for name in _TOOL_FIELDS:
            if name not in tool:
                tool[name] = asked.get(tool.get("name"), {}).get(name)
                changed = True
    return changed


def complete(response: dict[str, Any], request: Mapping[str, Any]) -> bool:
    """Add what the specification requires of a response object and ``response`` lacks; ``True`` when anything was added.

    ``request`` is the caller's request body. A response in progress is completed the same way: it is the same
    object with less in it.
    """
    changed = False
    for name, (types, unstated) in _REPEATED.items():
        if name not in response:
            asked = request.get(name)
            response[name] = copy.deepcopy(asked) if _stated(asked, types) else copy.deepcopy(unstated)
            changed = True
    for name in _REPORTED:
        if name not in response:
            response[name] = None
            changed = True
    if "reasoning" not in response:
        asked = request.get("reasoning")
        # Both of its fields are required once the object is there.
        response["reasoning"] = {"effort": None, "summary": None, **copy.deepcopy(asked)} if isinstance(asked, dict) else None
        changed = True
    if "text" not in response:
        asked = request.get("text")
        response["text"] = copy.deepcopy(asked) if isinstance(asked, dict) and isinstance(asked.get("format"), dict) else {"format": {"type": "text"}}
        changed = True
    if "tools" not in response:
        response["tools"] = _tools(request)
        changed = True
    if isinstance(response["tools"], list) and _complete_tools(response["tools"], request):
        changed = True
    return changed
