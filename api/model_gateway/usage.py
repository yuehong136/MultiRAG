"""Token usage read from upstream responses without re-serialising them."""

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

# Only events whose usage is an object are parsed; ``"usage": null`` chunks are skipped.
_USAGE_OBJECT = re.compile(rb'"usage"\s*:\s*\{')
# The sentinel that ends an OpenAI chat stream.
_DONE_EVENT = re.compile(rb"^data:\s*\[DONE\]\s*$", re.MULTILINE)
_EVENT_SEPARATORS = (b"\r\n\r\n", b"\n\n", b"\r\r")
# An upstream that never ends an event must not grow the buffer without bound.
_MAX_EVENT_BYTES = 1 << 20


@dataclass(frozen=True, slots=True)
class Usage:
    """Token counts as reported upstream. ``None`` means unknown, never zero."""

    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    total_tokens: int | None = None
    details: dict[str, Any] | None = None
    source: str = "unavailable"
    # Prompt tokens served from the upstream's cache; part of ``prompt_tokens``.
    cache_read_tokens: int | None = None
    # Prompt tokens written to the upstream's cache, which Anthropic charges at another rate; part of ``prompt_tokens``.
    cache_write_tokens: int | None = None


UNAVAILABLE = Usage()


def _count(value: Any) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _usage_from_meta(payload: Any) -> Usage:
    """Cohere-shaped rerank answers report tokens under ``meta.tokens`` and have no ``usage``."""
    meta = payload.get("meta") if isinstance(payload, dict) else None
    tokens = meta.get("tokens") if isinstance(meta, dict) else None
    if not isinstance(tokens, dict):
        return UNAVAILABLE
    prompt, completion = _count(tokens.get("input_tokens")), _count(tokens.get("output_tokens"))
    if prompt is None and completion is None:
        return UNAVAILABLE
    return Usage(prompt_tokens=prompt, completion_tokens=completion, total_tokens=(prompt or 0) + (completion or 0), source="reported")


def usage_from_payload(payload: Any) -> Usage:
    """Read the ``usage`` object of an OpenAI-shaped response body or stream chunk."""
    usage = payload.get("usage") if isinstance(payload, dict) else None
    if not isinstance(usage, dict):
        return _usage_from_meta(payload)
    prompt, completion, total = _count(usage.get("prompt_tokens")), _count(usage.get("completion_tokens")), _count(usage.get("total_tokens"))
    if prompt is None and completion is None and total is None:
        return UNAVAILABLE
    details = {name: value for name, value in usage.items() if name.endswith("_details") and isinstance(value, dict)}
    # OpenAI reports cached tokens under prompt_tokens_details; DeepSeek as prompt_cache_hit_tokens.
    cached = _count(details.get("prompt_tokens_details", {}).get("cached_tokens"))
    if cached is None:
        cached = _count(usage.get("prompt_cache_hit_tokens"))
    return Usage(prompt_tokens=prompt, completion_tokens=completion, total_tokens=total, details=details or None, source="reported", cache_read_tokens=cached)


_ANTHROPIC_COUNTS = ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
# Under this name in a call's usage details: the web searches run for the model during the call, whoever ran them
# (the gateway, or a service that has the tool itself).
WEB_SEARCHES = "web_search_requests"
# Next to it, who ran them: the gateway at the owner's search service, or the model's service with a tool of its own.
WEB_SEARCHES_BY = "web_search_by"
BY_GATEWAY, BY_SERVICE = "gateway", "service"


def anthropic_usage(usage: Any) -> Usage:
    """Anthropic's ``usage`` object in the gateway's terms.

    Anthropic counts cached input apart from ``input_tokens``; here, as in
    OpenAI's usage, the prompt is everything that was sent.
    """
    if not isinstance(usage, dict):
        return UNAVAILABLE
    fresh, output, read, written = (_count(usage.get(name)) for name in _ANTHROPIC_COUNTS)
    if fresh is None and output is None:
        return UNAVAILABLE
    prompt = (fresh or 0) + (read or 0) + (written or 0)
    details: dict[str, Any] = {"cache_creation_input_tokens": written} if written else {}
    # Anthropic runs its web search tool itself and says how often it did.
    server_tools = usage.get("server_tool_use")
    searches = _count(server_tools.get(WEB_SEARCHES)) if isinstance(server_tools, dict) else None
    if searches:
        details[WEB_SEARCHES], details[WEB_SEARCHES_BY] = searches, BY_SERVICE
    return Usage(
        prompt_tokens=prompt,
        completion_tokens=output,
        total_tokens=prompt + (output or 0),
        details=details or None,
        source="reported",
        cache_read_tokens=read,
        cache_write_tokens=written,
    )


def anthropic_usage_from_payload(payload: Any) -> Usage:
    """The usage of a complete Messages answer."""
    return anthropic_usage(payload.get("usage")) if isinstance(payload, dict) else UNAVAILABLE


def event_payload(event: bytes) -> Any:
    """The JSON an SSE event carries as its data; ``None`` when it carries none."""
    return _event_payload(event)


def _event_payload(event: bytes) -> Any:
    data = [line[5:].lstrip(b" ") for line in event.splitlines() if line.startswith(b"data:")]
    if not data:
        return None
    try:
        return json.loads(b"\n".join(data))
    except (ValueError, UnicodeDecodeError):
        return None


class SSEUsageTap:
    """Pass an SSE byte stream through event by event while reading usage.

    Events are forwarded byte for byte. When the gateway asked the upstream
    for usage on the caller's behalf (``hide_usage_only_chunk``), the trailing
    chunk that carries usage and no choices is consumed instead of forwarded,
    so the caller sees the stream it asked for.
    """

    def __init__(self, *, hide_usage_only_chunk: bool) -> None:
        self._buffer = bytearray()
        self._hide = hide_usage_only_chunk
        self.usage = UNAVAILABLE
        # True once the stream's terminating event has passed through.
        self.finished = False

    def feed(self, chunk: bytes) -> bytes:
        self._buffer += chunk
        forwarded = bytearray()
        while True:
            end = self._next_event_end()
            if end < 0:
                break
            event = bytes(self._buffer[:end])
            del self._buffer[:end]
            forwarded += self._forward(event)
        if len(self._buffer) > _MAX_EVENT_BYTES:
            forwarded += self._buffer
            self._buffer.clear()
        return bytes(forwarded)

    def flush(self) -> bytes:
        rest = bytes(self._buffer)
        self._buffer.clear()
        return self._forward(rest) if rest else b""

    def _forward(self, event: bytes) -> bytes:
        """What of one event goes on to the caller: the event as it came, or nothing."""
        return event if self._keep(event) else b""

    def _next_event_end(self) -> int:
        start, end = -1, -1
        for separator in _EVENT_SEPARATORS:
            index = self._buffer.find(separator)
            if index >= 0 and (start < 0 or index < start):
                start, end = index, index + len(separator)
        return end

    def _keep(self, event: bytes) -> bool:
        if _DONE_EVENT.search(event):
            self.finished = True
            return True
        if not _USAGE_OBJECT.search(event):
            return True
        payload = _event_payload(event)
        if not isinstance(payload, dict):
            return True
        usage = usage_from_payload(payload)
        if usage.source == "reported":
            self.usage = usage
        return not (self._hide and payload.get("choices") == [])


def responses_usage_from_payload(payload: Any) -> Usage:
    """The usage of an OpenAI Responses answer: ``input_tokens`` and ``output_tokens``, cached input counted inside the input.

    A service that has the web search tool runs it for the model; each search is a ``web_search_call`` item of the answer.
    """
    usage = payload.get("usage") if isinstance(payload, dict) else None
    if not isinstance(usage, dict):
        return UNAVAILABLE
    prompt, completion, total = _count(usage.get("input_tokens")), _count(usage.get("output_tokens")), _count(usage.get("total_tokens"))
    if prompt is None and completion is None and total is None:
        return UNAVAILABLE
    details: dict[str, Any] = {name: value for name, value in usage.items() if name.endswith("_details") and isinstance(value, dict)}
    cached = _count(details.get("input_tokens_details", {}).get("cached_tokens"))
    output = payload.get("output")
    searches = sum(1 for item in output if isinstance(item, dict) and item.get("type") == "web_search_call") if isinstance(output, list) else 0
    if searches:
        details[WEB_SEARCHES], details[WEB_SEARCHES_BY] = searches, BY_SERVICE
    return Usage(prompt_tokens=prompt, completion_tokens=completion, total_tokens=total, details=details or None, source="reported", cache_read_tokens=cached)


# The events that end a Responses stream; each carries the final response object.
_RESPONSES_FINAL = frozenset({"response.completed", "response.incomplete", "response.failed"})


def _with_payload(event: bytes, payload: dict[str, Any]) -> bytes:
    """``event`` carrying ``payload`` as its data; its other fields (``event:``, ``id:``) stay as they came."""
    kept = [line for line in event.splitlines() if line and not line.startswith(b"data:")]
    return b"\n".join([*kept, b"data: " + json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")]) + b"\n\n"


class ResponsesUsageTap(SSEUsageTap):
    """Pass a Responses event stream through while reading its usage, which is on the event that ends it.

    There is no ``[DONE]`` sentinel: the stream ends with ``response.completed``,
    ``response.incomplete`` or ``response.failed``.

    ``complete`` fills in the response object that the events about the response as a whole carry (see
    ``open_responses``). An event it adds nothing to, and every other event, goes on byte for byte.
    """

    def __init__(self, complete: Callable[[dict[str, Any]], bool] | None = None) -> None:
        super().__init__(hide_usage_only_chunk=False)
        self._complete = complete

    def _forward(self, event: bytes) -> bytes:
        if b"response." not in event:
            return event
        payload = _event_payload(event)
        if not isinstance(payload, dict):
            return event
        response = payload.get("response")
        if payload.get("type") in _RESPONSES_FINAL:
            # The stream is over with this event, whatever it carries.
            self.finished = True
            usage = responses_usage_from_payload(response)
            if usage.source == "reported":
                self.usage = usage
        if self._complete is not None and isinstance(response, dict) and self._complete(response):
            return _with_payload(event, payload)
        return event


class AnthropicUsageTap(SSEUsageTap):
    """Pass a Messages event stream through untouched while reading its usage.

    ``message_start`` carries the input counts and ``message_delta`` the
    running output count; later values replace earlier ones. The stream ends
    with ``message_stop``.
    """

    def __init__(self) -> None:
        super().__init__(hide_usage_only_chunk=False)
        self._counts: dict[str, Any] = {}

    def _keep(self, event: bytes) -> bool:
        if b"message_" not in event:
            return True
        payload = _event_payload(event)
        if not isinstance(payload, dict):
            return True
        kind = payload.get("type")
        if kind == "message_stop":
            self.finished = True
            return True
        message = payload.get("message")
        usage = message.get("usage") if kind == "message_start" and isinstance(message, dict) else payload.get("usage") if kind == "message_delta" else None
        if isinstance(usage, dict):
            self._counts.update({name: usage[name] for name in _ANTHROPIC_COUNTS if _count(usage.get(name)) is not None})
            if isinstance(usage.get("server_tool_use"), dict):
                self._counts["server_tool_use"] = usage["server_tool_use"]
            self.usage = anthropic_usage(self._counts)
        return True
