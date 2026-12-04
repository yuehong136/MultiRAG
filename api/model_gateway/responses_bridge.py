"""``/v1/responses`` in front of services that only take chat completions.

A caller that speaks OpenAI's Responses API (Codex, the OpenAI SDKs' default)
is served by a model whose service has no such API: the request goes out as a
chat completion and the answer comes back as a response object, or as the
Responses event stream (``responses_stream``).

The request is turned by LiteLLM's own Responses-to-chat transformation
(``litellm/responses/litellm_completion_transformation``): input items to
messages, with a turn's reasoning, text and tool calls merged into one
assistant message; namespaces flattened to functions named
``<namespace>__<name>``; custom tools offered as functions that take the
free-form input as ``content``; ``text.format`` to ``response_format``. It is
not part of LiteLLM's public API, so ``_TRANSFORM_MODULE`` is the one place
that names it, and ``litellm`` is loaded on first use as in ``anthropic``.
Only its request side is used. Its complete answer is not what Codex reads
(see ``responses_stream``), and its way back keeps tool calls in a
process-wide cache keyed by call id that this gateway, with many owners behind
it, must never fill.

What LiteLLM hands back is a request for ``litellm.completion``, not for a
service, so this module finishes it:

- Only what chat-completions services commonly take goes out (``_CHAT_FIELDS``); LiteLLM's own parameters,
  ``web_search_options`` and ``reasoning.summary`` among them, do not.
- ``developer`` is ``system`` to every service but OpenAI. The system and developer turns a conversation
  opens with become one system message, together with ``instructions``; a later one stays where it is.
- Content that is all text is a string, which is all some services take. Images and files a tool returned
  move into a user message after the tool results, as in ``anthropic``.
- Tools a chat completion cannot carry are not offered: the hosted ones (``web_search``, ``file_search``,
  ``code_interpreter``, ``computer_use``, ``image_generation``, ``mcp``, the shell and patch tools,
  ``tool_search``) run at the service that has the Responses API, and no service is asked to run them here.
  The model answers without them. The response object lists the tools the model was offered. The records such
  a tool left in the conversation (``web_search_call`` and the like) are left out as well: LiteLLM would hand
  the model a search call as a line of assistant text, which a model takes for a way to search.

What the Responses API keeps for a caller between requests has no place in a
chat completion: a request that refers to it (``previous_response_id``,
``conversation``, a stored ``prompt``, ``background``, an ``item_reference`` or
``compaction`` item) is refused rather than answered without its history.
"""

import asyncio
import importlib
import json
import logging
from collections.abc import AsyncIterator, Mapping
from typing import Any

from api.model_gateway.anthropic import attachments_after_tool_results, upstream_user
from api.model_gateway.responses_stream import ResponseStream, ToolNames, response_object, sse

logger = logging.getLogger(__name__)

# Not part of LiteLLM's public API. When it moves, this line changes.
_TRANSFORM_MODULE = "litellm.responses.litellm_completion_transformation.transformation"
# What LiteLLM is told the model is called, and whose protocol it speaks. It decides by both whether the target
# is Claude, Bedrock or Gemini and then keeps cache marks and thinking blocks in their form; a caller's name for a
# model says nothing about the service behind it.
_NEUTRAL_MODEL, _NEUTRAL_PROVIDER = "chat-model", "openai"
# The tools a chat completion can carry: functions, namespaces of them, and custom tools offered as functions.
_OFFERED = frozenset({"function", "namespace", "custom"})
# What goes to the service. LiteLLM's transformation also returns parameters of its own.
_CHAT_FIELDS = ("messages", "tools", "tool_choice", "parallel_tool_calls", "max_tokens", "temperature", "top_p", "response_format", "reasoning_effort", "user")
# Request fields with the same name and meaning in both APIs that LiteLLM leaves behind.
_SAME_IN_BOTH = ("presence_penalty", "frequency_penalty")
# The input items a chat completion has a place for.
_CONVERSATION_ITEMS = frozenset({"message", "reasoning", "function_call", "function_call_output", "custom_tool_call", "custom_tool_call_output"})
# What the Responses API keeps between requests, by the request field that refers to it.
_STORED = ("previous_response_id", "conversation", "prompt")
_STORED_ITEMS = frozenset({"item_reference", "compaction"})
_FALLBACK_MESSAGE = "The model service rejected the request."
_UNTRANSLATABLE = "The model service sent a response the gateway could not translate."

_transform: Any = None


def _load() -> None:
    global _transform
    if _transform is None:
        import litellm

        # As in ``anthropic``: LiteLLM prints a notice for every model name it does not know.
        litellm.suppress_debug_info = True
        _transform = importlib.import_module(_TRANSFORM_MODULE).LiteLLMCompletionResponsesConfig


async def warm_up() -> None:
    """Import the transformation off the event loop so the first bridged request does not wait for it."""
    try:
        await asyncio.to_thread(_load)
    except Exception:
        logger.exception("model gateway: LiteLLM's Responses transformation could not be loaded; /v1/responses will fail for models without the Responses API")


def stored_state(payload: Mapping[str, Any]) -> str | None:
    """What of a request refers to something the service is to have kept; ``None`` for a request that brings everything with it."""
    for name in _STORED:
        if payload.get(name):
            return name
    if payload.get("background") is True:
        return "background"
    items = payload.get("input")
    for index, item in enumerate(items if isinstance(items, list) else []):
        if isinstance(item, dict) and item.get("type") in _STORED_ITEMS:
            return f"input[{index}]"
    return None


def stateless_only(model: str, field: str) -> str:
    """Why a request that refers to stored state cannot be answered by a model behind the bridge."""
    return f"The model '{model}' is served through chat completions, where nothing is kept between requests: '{field}' cannot be used. Send the whole conversation as input."


def _offered(tools: object) -> list[dict[str, Any]]:
    """The declared tools a chat completion can carry, as the caller declared them."""
    offered: list[dict[str, Any]] = []
    for tool in tools if isinstance(tools, list) else []:
        if not isinstance(tool, dict) or tool.get("type") not in _OFFERED:
            continue
        if tool["type"] == "namespace":
            members = [member for member in tool.get("tools") or [] if isinstance(member, dict) and member.get("type") in ("function", "custom")] if isinstance(tool.get("tools"), list) else []
            if not members:
                continue
            tool = {**tool, "tools": members}
        offered.append(tool)
    return offered


def _tool_choice(choice: object, offered: list[dict[str, Any]]) -> object:
    """The caller's choice among the tools that are offered."""
    if not isinstance(choice, dict):
        return choice
    kind = choice.get("type")
    if kind == "allowed_tools":
        # The subset is the service's to enforce; a chat completion knows only the mode.
        return "required" if choice.get("mode") == "required" else "auto"
    if kind in ("function", "custom"):
        named = any(tool["type"] != "namespace" and tool.get("name") == choice.get("name") for tool in offered) or isinstance(choice.get("function"), dict)
        return choice if named else "auto"
    # A hosted tool that is not offered cannot be forced.
    return kind if kind in ("auto", "none", "required") else "auto"


def _custom_names(offered: list[dict[str, Any]]) -> frozenset[str]:
    members = [member for tool in offered if tool["type"] == "namespace" for member in tool["tools"]]
    return frozenset(str(tool.get("name") or "") for tool in [*offered, *members] if tool.get("type") == "custom")


def _plain(value: Any) -> Any:
    """LiteLLM's typed values as JSON."""
    dump = getattr(value, "model_dump", None)
    if dump is None:
        raise TypeError(f"not JSON: {type(value).__name__}")
    return dump(exclude_none=True)


def _text(content: object, separator: str) -> str | None:
    """Content that is nothing but text, as one string; ``None`` when it holds anything else."""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return "" if content is None else None
    texts: list[str] = []
    for part in content:
        if isinstance(part, str):
            texts.append(part)
        elif isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str):
            texts.append(part["text"])
        else:
            return None
    return separator.join(texts)


def _texts_only(content: object) -> str:
    """The text of a system turn; a service reads nothing else there."""
    if isinstance(content, str):
        return content
    return "\n\n".join(part["text"] for part in content if isinstance(part, dict) and isinstance(part.get("text"), str)) if isinstance(content, list) else ""


def _tool_call(call: Any) -> dict[str, Any]:
    function = call.get("function") if isinstance(call, dict) else None
    function = function if isinstance(function, dict) else {}
    return {"id": str(call.get("id") or ""), "type": "function", "function": {"name": str(function.get("name") or ""), "arguments": str(function.get("arguments") or "")}}


def _messages(converted: list[Any]) -> list[dict[str, Any]]:
    """LiteLLM's messages as a chat-completions service takes them."""
    messages: list[dict[str, Any]] = []
    opening: list[str] = []
    opened = False
    for message in attachments_after_tool_results([item for item in converted if isinstance(item, dict)]):
        role = "system" if message.get("role") == "developer" else message.get("role")
        content = message.get("content")
        if role == "system":
            instructions = _texts_only(content)
            if not opened:
                opening.append(instructions)
            elif instructions:
                messages.append({"role": "system", "content": instructions})
            continue
        opened = True
        text = _text(content, "" if role == "assistant" else "\n\n")
        if role == "assistant":
            calls = [_tool_call(call) for call in message.get("tool_calls") or [] if isinstance(call, dict)]
            said: Any = text if text is not None else content
            # A turn that only calls tools says nothing, which the API writes as null.
            turn: dict[str, Any] = {"role": "assistant", "content": (said or None) if calls else (said or "")}
            if calls:
                turn["tool_calls"] = calls
            if isinstance(message.get("reasoning_content"), str) and message["reasoning_content"]:
                # A turn's thinking goes back to the service that wrote it, where services expect it.
                turn["reasoning_content"] = message["reasoning_content"]
            if not said and not calls and "reasoning_content" not in turn:
                continue
            messages.append(turn)
        elif role == "tool":
            messages.append({"role": "tool", "tool_call_id": str(message.get("tool_call_id") or ""), "content": text if text is not None else json.dumps(content, ensure_ascii=False)})
        else:
            messages.append({"role": str(role or "user"), "content": text if text is not None else content})
    system = "\n\n".join(text for text in opening if text)
    return [{"role": "system", "content": system}, *messages] if system else messages


def _tools(converted: object) -> list[dict[str, Any]]:
    """LiteLLM's tools with what the chat completions API defines for a function and nothing else."""
    tools: list[dict[str, Any]] = []
    for tool in converted if isinstance(converted, list) else []:
        function = tool.get("function") if isinstance(tool, dict) and tool.get("type") == "function" else None
        if not isinstance(function, dict) or not function.get("name"):
            continue
        kept = {name: function[name] for name in ("name", "description", "parameters") if function.get(name) is not None}
        if function.get("strict") is True:
            # ``false`` is what leaving it out means, and not every service knows the field.
            kept["strict"] = True
        tools.append({"type": "function", "function": kept})
    return tools


def _finish(converted: dict[str, Any], payload: Mapping[str, Any]) -> dict[str, Any]:
    """LiteLLM's request for ``litellm.completion`` as a request for a chat-completions service."""
    body: dict[str, Any] = {name: converted[name] for name in _CHAT_FIELDS if converted.get(name) is not None}
    body["messages"] = _messages(converted.get("messages") or [])
    tools = _tools(converted.get("tools"))
    if tools:
        body["tools"] = tools
        choice = body.get("tool_choice")
        if not (isinstance(choice, str) or (isinstance(choice, dict) and choice.get("type") == "function")):
            body.pop("tool_choice", None)
    else:
        for name in ("tools", "tool_choice", "parallel_tool_calls"):
            body.pop(name, None)
    if not isinstance(body.get("reasoning_effort"), str):
        body.pop("reasoning_effort", None)
    for name in _SAME_IN_BOTH:
        if isinstance(payload.get(name), (int, float)) and not isinstance(payload.get(name), bool):
            body[name] = payload[name]
    if isinstance(body.get("user"), str):
        body["user"] = upstream_user(body["user"])
    else:
        body.pop("user", None)
    # The relay puts each deployment's own model name here.
    body["model"] = str(payload.get("model"))
    if payload.get("stream") is True:
        body["stream"] = True
        # The event that ends a Responses stream reports the usage, so the upstream has to send it.
        body["stream_options"] = {"include_usage": True}
    return body


def _chunk(line: bytes) -> dict[str, Any] | None:
    data = line.strip()
    if not data.startswith(b"data:"):
        return None
    try:
        chunk = json.loads(data[5:])
    except ValueError:
        return None
    return chunk if isinstance(chunk, dict) else None


class Bridge:
    """One Responses request: its chat-completion form and the way back."""

    def __init__(self, body: dict[str, Any], request: Mapping[str, Any], names: ToolNames) -> None:
        self.body = body
        # The caller's request with the tools the model was offered; the response object repeats it.
        self._request = request
        self._names = names

    def response(self, raw: bytes) -> bytes:
        """A complete chat completion as a response object. Raises ``ValueError`` when it is not one."""
        try:
            completion = json.loads(raw)
        except (ValueError, UnicodeDecodeError) as error:
            raise ValueError("the upstream response is not a chat completion") from error
        return json.dumps(response_object(completion, self._request, self._names), ensure_ascii=False).encode("utf-8")

    async def stream(self, upstream: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
        """Chat completion chunks as Responses events; a broken upstream stream ends it with ``response.failed``."""
        state = ResponseStream(self._request, self._names)
        pending = b""
        try:
            for event in state.start():
                yield sse(event)
            async for piece in upstream:
                pending += piece
                *lines, pending = pending.split(b"\n")
                for line in lines:
                    if line.strip().removeprefix(b"data:").strip() == b"[DONE]":
                        state.done = True
                        continue
                    chunk = _chunk(line)
                    if chunk is None:
                        continue
                    if "error" in chunk and "choices" not in chunk:
                        # The relay's report of a broken upstream stream, or the service's own of a failed answer.
                        error = chunk["error"] if isinstance(chunk["error"], dict) else {}
                        for event in state.fail(str(error.get("message") or _FALLBACK_MESSAGE)):
                            yield sse(event)
                        return
                    for event in state.feed(chunk):
                        yield sse(event)
        except Exception:
            logger.exception("model gateway: translating a stream to the Responses format failed")
            for event in state.fail(_UNTRANSLATABLE):
                yield sse(event)
            return
        finally:
            close = getattr(upstream, "aclose", None)
            if close is not None:
                await close()
        for event in state.finish():
            yield sse(event)


async def translate_request(payload: Mapping[str, Any]) -> Bridge:
    """A Responses request body as a chat completion. Raises ``ValueError`` for a body that cannot be one."""
    await asyncio.to_thread(_load)
    model = str(payload.get("model"))
    kept = stored_state(payload)
    if kept is not None:
        raise ValueError(stateless_only(model, kept))
    source = payload.get("input")
    if not (isinstance(source, str) and source) and not (isinstance(source, list) and source and all(isinstance(item, dict) for item in source)):
        raise ValueError("You must provide an input parameter: a text or a list of input items.")
    if isinstance(source, list):
        # What is left out are a service's records of the hosted tools it ran, which only that service can read back.
        source = [item for item in source if item.get("type", "message") in _CONVERSATION_ITEMS]
    offered = _offered(payload.get("tools"))
    request: dict[str, Any] = {**payload, "tools": offered}
    if "tool_choice" in payload:
        request["tool_choice"] = _tool_choice(payload["tool_choice"], offered)
    if not offered:
        request.pop("tool_choice", None)
    # What LiteLLM reads: the request without the parts it would turn into parameters of its own.
    reasoning = payload.get("reasoning")
    asked = {name: value for name, value in request.items() if name not in ("model", "input", "stream", "reasoning", "context_management", "metadata", "service_tier", "safety_identifier")}
    if isinstance(reasoning, dict) and isinstance(reasoning.get("effort"), str):
        # The summary setting has no chat equivalent, and LiteLLM would look the model up to decide what to do with it.
        asked["reasoning"] = {"effort": reasoning["effort"]}
    try:
        converted = _transform.transform_responses_api_request_to_chat_completion_request(
            model=_NEUTRAL_MODEL, input=source, responses_api_request=asked, custom_llm_provider=_NEUTRAL_PROVIDER, stream=payload.get("stream") is True
        )
        converted = json.loads(json.dumps(converted, default=_plain))
        body = _finish(converted, payload)
        names = ToolNames(namespaced=dict(_transform.namespace_tool_name_map(offered)), custom=_custom_names(offered))
    except Exception as error:
        raise ValueError(f"The request is not a valid Responses request: {type(error).__name__}") from error
    if not body["messages"]:
        raise ValueError("The input holds nothing a model can answer.")
    return Bridge(body, request, names)
