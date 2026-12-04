"""``/v1/messages``: Anthropic's Messages API in front of OpenAI-protocol upstreams.

LiteLLM's Messages adapter turns the request into a chat completion and a
complete answer back into a message. This module feeds it, removes what an
OpenAI-protocol upstream would reject (the adapter passes unknown Anthropic
fields through), and frames the result; streamed answers go through
``anthropic_stream``.

``litellm`` takes seconds to import, so it is loaded on first use (or by
``warm_up`` at start) and never at import time of the data plane. ``_load``
is the only place that imports it.
"""

import asyncio
import hashlib
import importlib
import json
import logging
import os
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

from api.model_gateway.anthropic_stream import MessageStream, sse, stop_reason, usage_fields, with_pings
from api.model_gateway.errors import GatewayError
from common.file_utils import get_project_base_directory

logger = logging.getLogger(__name__)

_ERROR_TYPES = {
    400: "invalid_request_error",
    401: "authentication_error",
    403: "permission_error",
    404: "not_found_error",
    413: "request_too_large",
    429: "rate_limit_error",
    503: "overloaded_error",
    504: "timeout_error",
    529: "overloaded_error",
}
_FALLBACK_MESSAGE = "The model service rejected the request."
# Messages fields an OpenAI-protocol upstream does not know. The adapter forwards them untouched,
# and keeps ``thinking`` and ``output_config`` as they are for a model whose name reads like Claude or Bedrock.
_ANTHROPIC_ONLY = (
    "top_k",
    "output_config",
    "context_management",
    "service_tier",
    "thinking",
    "web_search_options",
    "container",
    "mcp_servers",
    "inference_geo",
    "speed",
    "betas",
    "anthropic_beta",
    "anthropic_version",
)


def error_type(status_code: int) -> str:
    """Anthropic's error type for an HTTP status."""
    return _ERROR_TYPES.get(status_code, "api_error" if status_code >= 500 else "invalid_request_error")


def error_body(status_code: int, message: str, request_id: str | None = None) -> dict[str, Any]:
    body: dict[str, Any] = {"type": "error", "error": {"type": error_type(status_code), "message": message}}
    if request_id:
        body["request_id"] = request_id
    return body


def gateway_error_body(error: GatewayError, request_id: str | None = None) -> dict[str, Any]:
    return error_body(error.status_code, error.message, request_id)


def upstream_error_body(status_code: int, raw: bytes, request_id: str | None = None) -> bytes:
    """An upstream's OpenAI-shaped refusal as Anthropic's error envelope."""
    message = _FALLBACK_MESSAGE
    try:
        error = json.loads(raw).get("error")
        if isinstance(error, dict) and isinstance(error.get("message"), str) and error["message"]:
            message = error["message"]
        elif isinstance(error, str) and error:
            message = error
    except (ValueError, UnicodeDecodeError, AttributeError):
        pass
    return json.dumps(error_body(status_code, message, request_id), ensure_ascii=False).encode("utf-8")


# The adapter is not part of LiteLLM's public API and has moved between releases
# (1.82: ``llms.anthropic.experimental_pass_through.adapters``). When it moves again, this line changes.
_ADAPTER_MODULE = "litellm.llms.anthropic.messages.adapters.transformation"

# The name tiktoken caches cl100k_base under. The images put the platform's copy in the project directory (see Dockerfile).
_CL100K_BASE_FILE = "9b5ad71b2ce5302211f9c61530b329a4922fc6a4"

_litellm: Any = None
_adapter: Any = None


def _load() -> None:
    """Import LiteLLM once. Nothing else in the gateway imports from it."""
    global _litellm, _adapter
    if _adapter is None:
        import litellm

        # The adapter looks every model name up among LiteLLM's providers and, for a name it
        # does not know (most names here are the operator's own), prints a notice to stdout.
        litellm.suppress_debug_info = True
        _litellm, _adapter = litellm, importlib.import_module(_ADAPTER_MODULE).AnthropicAdapter()


async def warm_up() -> None:
    """Import the adapter off the event loop so the first request does not wait for it."""
    try:
        await asyncio.to_thread(_load)
    except Exception:
        logger.exception("model gateway: LiteLLM's Anthropic adapter could not be loaded; /v1/messages will fail")


def _text_document(block: Any) -> Any:
    """A plain-text document block as the text it holds; the adapter drops it otherwise."""
    if isinstance(block, dict) and block.get("type") == "document":
        source = block.get("source")
        if isinstance(source, dict) and source.get("type") == "text" and isinstance(source.get("data"), str):
            return {"type": "text", "text": source["data"]}
    return block


# What the adapter is told the model is called. It decides by the name whether the target is Claude, Bedrock or
# Gemini and then leaves ``thinking`` and ``cache_control`` as they are; a caller's name for a model (Claude Code
# calls models by Claude names unless told otherwise) says nothing about the service behind it.
_ADAPTER_MODEL = "chat-model"
_ATTRIBUTION = "x-anthropic-billing-header:"
_ATTACHMENT_NOTE = "[Attached in the next message.]"
# The longest ``user`` OpenAI-protocol services are known to take.
_MAX_USER_LENGTH = 64


def _is_attribution(block: Any) -> bool:
    """Claude Code's first system block: its version and entry point for Anthropic's billing, of no use to another service."""
    return isinstance(block, dict) and isinstance(block.get("text"), str) and block["text"].startswith(_ATTRIBUTION)


def _prepare(payload: dict[str, Any]) -> dict[str, Any]:
    """The request as the adapter can take it: what it would drop silently is moved to where it reads."""
    request = dict(payload)
    request["model"] = _ADAPTER_MODEL
    declared = request.get("system")
    system: list[Any] = [{"type": "text", "text": declared}] if isinstance(declared, str) and declared else list(declared) if isinstance(declared, list) else []
    folded = any(_is_attribution(block) for block in system)
    system = [block for block in system if not _is_attribution(block)]
    messages: list[Any] = []
    for message in request["messages"]:
        if isinstance(message, dict) and message.get("role") == "system":
            # Claude Code sends system turns inside ``messages`` for models it does not know.
            content = message.get("content")
            system.extend(content if isinstance(content, list) else [{"type": "text", "text": str(content or "")}])
            folded = True
            continue
        if isinstance(message, dict) and isinstance(message.get("content"), list):
            message = {**message, "content": [_text_document(block) for block in message["content"]]}
        messages.append(message)
    request["messages"] = messages
    if folded:
        request["system"] = system
    stops = request.pop("stop_sequences", None)
    if isinstance(stops, list):
        # The adapter hands every entry on as ``stop``; OpenAI-protocol upstreams take four strings at most.
        request["stop_sequences"] = [stop for stop in stops if isinstance(stop, str)][:4]
    if isinstance(request.get("tools"), list):
        # Server-side tools (bash, web search, ...) run at Anthropic; other upstreams cannot honour them.
        request["tools"] = [tool for tool in request["tools"] if isinstance(tool, dict) and "input_schema" in tool]
        if not request["tools"]:
            request.pop("tools")
            request.pop("tool_choice", None)
    return request


def _pdf_part(part: Any) -> Any:
    """A PDF the adapter filed as an image, as the chat-completions ``file`` part."""
    if isinstance(part, dict) and part.get("type") == "image_url":
        image = part.get("image_url")
        url = image.get("url") if isinstance(image, dict) else image
        if isinstance(url, str) and url.startswith("data:application/pdf"):
            return {"type": "file", "file": {"filename": "document.pdf", "file_data": url}}
    return part


def _finish(body: dict[str, Any]) -> dict[str, Any]:
    """The adapter's chat completion without the Anthropic-only parts it left in."""
    for key in _ANTHROPIC_ONLY:
        body.pop(key, None)
    if isinstance(body.get("tools"), list):
        # ``eager_input_streaming`` is Anthropic's per-tool streaming hint; the adapter leaves it beside ``function``.
        body["tools"] = [{key: value for key, value in tool.items() if key != "eager_input_streaming"} for tool in body["tools"] if isinstance(tool, dict) and tool.get("type") == "function"]
        if not body["tools"]:
            body.pop("tools")
            body.pop("tool_choice", None)
    for message in body.get("messages") or []:
        if not isinstance(message, dict):
            continue
        message.pop("thinking_blocks", None)
        if isinstance(message.get("content"), list):
            message["content"] = [_pdf_part(part) for part in message["content"]]
    if isinstance(body.get("messages"), list):
        body["messages"] = attachments_after_tool_results(body["messages"])
    if isinstance(body.get("user"), str):
        body["user"] = upstream_user(body["user"])
    return body


def upstream_user(user: str) -> str:
    """Who a call is made for, as an OpenAI-protocol service is told.

    Claude Code's ``metadata.user_id`` is a JSON text with the device and session ids. The upstream gets a
    stand-in that still tells its callers apart and identifies nobody; the request log keeps the original.
    """
    if len(user) > _MAX_USER_LENGTH or user.lstrip().startswith(("{", "[")):
        return "u_" + hashlib.sha256(user.encode("utf-8")).hexdigest()[:30]
    return user


def _is_attachment(part: Any) -> bool:
    return isinstance(part, dict) and part.get("type") in ("image_url", "file")


def attachments_after_tool_results(messages: list[Any]) -> list[Any]:
    """Images and files a tool returned, moved into a user message after the tool results.

    Chat completions takes them in user messages only. Left in the tool
    message, some services refuse the request and others read the picture as
    text, and the model asks for it again and again.
    """
    result: list[Any] = []
    waiting: list[Any] = []
    for message in messages:
        tool = isinstance(message, dict) and message.get("role") == "tool"
        if waiting and not tool:
            if isinstance(message, dict) and message.get("role") == "user":
                # The rest of the same user turn: the attachments go in front of what the user wrote.
                content = message.get("content")
                written = content if isinstance(content, list) else [{"type": "text", "text": content}] if isinstance(content, str) and content else []
                message = {**message, "content": [*waiting, *written]}
            else:
                result.append({"role": "user", "content": waiting})
            waiting = []
        if tool:
            content = message.get("content")
            parts: list[Any] = (
                content if isinstance(content, list) else [{"type": "image_url", "image_url": {"url": content}}] if isinstance(content, str) and content.startswith("data:image/") else []
            )
            attached = [part for part in parts if _is_attachment(part)]
            if attached:
                waiting += [{"type": "text", "text": f"Returned by tool call {message.get('tool_call_id')}:"}, *attached]
                texts: list[str] = [str(part["text"]) for part in parts if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str)]
                message = {**message, "content": "\n".join([*texts, _ATTACHMENT_NOTE])}
        result.append(message)
    if waiting:
        result.append({"role": "user", "content": waiting})
    return result


def _chunk(line: bytes) -> dict[str, Any] | None:
    data = line.strip()
    if not data.startswith(b"data:"):
        return None
    data = data[5:].strip()
    if not data or data == b"[DONE]":
        return None
    try:
        chunk = json.loads(data)
    except ValueError:
        return None
    return chunk if isinstance(chunk, dict) else None


class Translation:
    """One Messages request: its chat-completion form and the way back."""

    def __init__(self, body: dict[str, Any], tool_names: dict[str, str], model: str) -> None:
        self.body = body
        self._tool_names = tool_names
        self._model = model

    def response(self, raw: bytes) -> bytes:
        """A complete chat completion as a Messages response. Raises ``ValueError`` when it is not one."""
        try:
            payload = json.loads(raw)
            usage = payload.get("usage")
            if not isinstance(usage, dict):
                # The adapter reads usage unconditionally; an upstream that reports none gets zeros.
                usage = {}
                payload["usage"] = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
            finish = payload["choices"][0].get("finish_reason")
            completion = _litellm.ModelResponse(**payload)
            message = _adapter.translate_completion_output_params(completion, self._tool_names)
        except Exception as error:
            raise ValueError("the upstream response is not a chat completion") from error
        if message is None:
            raise ValueError("the upstream response is not a chat completion")
        result: dict[str, Any] = dict(message if isinstance(message, dict) else message.model_dump())
        # The caller asked for its own model name, and Anthropic's ids, block shapes and usage fields.
        result["id"] = f"msg_{uuid.uuid4().hex}"
        result["model"] = self._model
        # The adapter reads a refusal out of the message as well and describes it in ``stop_details``;
        # everything else follows the upstream's finish reason.
        result["stop_reason"] = "refusal" if result.get("stop_reason") == "refusal" else stop_reason(finish)
        result["usage"] = usage_fields(usage)
        content = []
        for block in result.get("content") or []:
            if not isinstance(block, dict) or (block.get("type") == "text" and not block.get("text")):
                continue
            block = {key: value for key, value in block.items() if key != "provider_specific_fields"}
            if block.get("type") == "thinking" and block.get("signature") is None:
                block["signature"] = ""
            content.append(block)
        result["content"] = content
        return json.dumps(result, ensure_ascii=False).encode("utf-8")

    async def stream(self, upstream: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
        """Chat completion chunks as Messages events; a relay error ends the stream with an ``error`` event."""
        state = MessageStream(self._model, self._tool_names)
        pending = b""
        try:
            async for piece in with_pings(upstream):
                if piece is None:
                    for event in state.start():
                        yield sse(event)
                    yield sse({"type": "ping"})
                    continue
                pending += piece
                *lines, pending = pending.split(b"\n")
                for line in lines:
                    chunk = _chunk(line)
                    if chunk is None:
                        continue
                    if "error" in chunk and "choices" not in chunk:
                        # The relay's own report of a broken upstream stream.
                        error = chunk["error"] if isinstance(chunk["error"], dict) else {}
                        yield sse(error_body(502, str(error.get("message") or _FALLBACK_MESSAGE)))
                        return
                    for event in state.feed(chunk):
                        yield sse(event)
        except Exception:
            logger.exception("model gateway: translating a stream to the Messages format failed")
            yield sse(error_body(502, "The model service sent a response the gateway could not translate."))
            return
        for event in state.finish():
            yield sse(event)


async def translate_request(payload: dict[str, Any]) -> Translation:
    """A Messages request body as a chat completion. Raises ``ValueError`` for a body that is not one."""
    await asyncio.to_thread(_load)
    model = payload.get("model")
    if not isinstance(payload.get("messages"), list) or not payload["messages"]:
        raise ValueError("You must provide a non-empty messages parameter.")
    try:
        body, tool_names = _adapter.translate_completion_input_params_with_tool_mapping(_prepare(payload))
    except Exception as error:
        raise ValueError(f"The request is not a valid Messages request: {type(error).__name__}") from error
    if body is None:
        raise ValueError("The request is not a valid Messages request.")
    translated = _finish(dict(body))
    # The relay puts each deployment's own model name here.
    translated["model"] = str(model)
    if payload.get("stream") is True:
        translated["stream"] = True
        # The final ``message_delta`` reports usage, so the upstream has to send it.
        translated["stream_options"] = {"include_usage": True}
    return Translation(translated, dict(tool_names or {}), str(model))


def _use_platform_tokenizer() -> None:
    """Have cl100k_base in memory, from the platform's own copy, before LiteLLM asks tiktoken for it.

    tiktoken keeps one instance of an encoding per process. Without this LiteLLM
    reads the copy packaged with it, and tiktoken deletes a copy that fails its
    checksum and downloads another: the Windows wheel of LiteLLM 1.111.1 ships
    one with CRLF line endings. Where the platform has no copy (a host that only
    runs the data plane), the packaged one is used.
    """
    if os.path.isfile(get_project_base_directory(_CL100K_BASE_FILE)):
        import common.token_utils  # noqa: F401 - imported for its effect: it loads the encoding


def _has_image_by_url(messages: list[Any]) -> bool:
    """Whether a chat message holds an image that is not inline: measuring it would mean fetching it."""
    for message in messages:
        content = message.get("content") if isinstance(message, dict) else None
        for part in content if isinstance(content, list) else []:
            if isinstance(part, dict) and part.get("type") == "image_url":
                image = part.get("image_url")
                url = image.get("url") if isinstance(image, dict) else image
                if not (isinstance(url, str) and url.startswith("data:")):
                    return True
    return False


async def count_tokens(payload: dict[str, Any]) -> int:
    """Input tokens of a Messages request, counted on this host with cl100k_base.

    An estimate: the upstream's own tokenizer is not consulted. Neither is the
    model name, which is the operator's choice and says nothing about the
    upstream; LiteLLM would pick a tokenizer by it and download the ones it
    does not package. Inline images count by their size; when an image is given
    by URL, every image counts as one of default size and nothing is fetched.
    """
    translation = await translate_request({**payload, "stream": False})
    body = translation.body
    messages = body.get("messages") or []

    def count() -> int:
        _use_platform_tokenizer()
        return int(_litellm.token_counter(messages=messages, tools=body.get("tools"), tool_choice=body.get("tool_choice"), use_default_image_token_count=_has_image_by_url(messages)))

    try:
        return await asyncio.to_thread(count)
    except Exception as error:
        raise ValueError(f"The request could not be counted: {type(error).__name__}") from error


def models_page(models: list[tuple[str, int]]) -> dict[str, Any]:
    """Model names and creation times as Anthropic's ``GET /v1/models`` page."""
    data = [{"type": "model", "id": name, "display_name": name, "created_at": datetime.fromtimestamp(created, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")} for name, created in models]
    return {"data": data, "has_more": False, "first_id": data[0]["id"] if data else None, "last_id": data[-1]["id"] if data else None}
