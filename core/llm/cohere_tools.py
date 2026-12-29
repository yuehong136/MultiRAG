"""Cohere V2 sends named SSE events rather than one JSON object per line."""

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx2
from openai.types.chat.chat_completion_chunk import ChatCompletionChunk

from common import model_http


def _chunk(delta: dict[str, Any], finish: str | None = None, usage: dict[str, int] | None = None) -> ChatCompletionChunk:
    # Keep the SDK delta objects consumed by the common tool loop. It owns
    # argument assembly, ordered execution, replay and per-round usage.
    return ChatCompletionChunk.model_validate(
        {"id": "cohere", "object": "chat.completion.chunk", "created": 0, "model": "cohere", "choices": [{"index": 0, "delta": delta, "finish_reason": finish}], "usage": usage}
    )


async def _events(response: httpx2.Response) -> AsyncIterator[ChatCompletionChunk]:
    opened: set[int] = set()
    ids: set[str] = set()
    async for line in response.aiter_lines():
        if not line.startswith("data:"):
            continue
        if len(line) > 4 * 1024 * 1024:
            raise ValueError("Cohere event exceeds the response limit")
        event = json.loads(line[5:])
        kind = event["type"]
        delta = event.get("delta") or {}
        message = delta.get("message") or {}
        if event.get("error") or kind == "error":
            raise ValueError("Cohere stream error")
        if kind in ("tool-call-start", "tool-call-delta", "tool-call-end"):
            index = event["index"]
            if type(index) is not int or index < 0:
                raise ValueError("Invalid Cohere tool index")
            if kind == "tool-call-end":
                if index not in opened:
                    raise ValueError("Unexpected Cohere tool end")
                opened.remove(index)
                continue
            call = message["tool_calls"]
            if kind == "tool-call-start":
                if index != len(ids) or not call.get("id") or call["id"] in ids or not call["function"].get("name"):
                    raise ValueError("Invalid Cohere tool start")
                ids.add(call["id"])
                opened.add(index)
            elif index not in opened:
                raise ValueError("Unexpected Cohere tool delta")
            yield _chunk({"tool_calls": [{**call, "index": index}]})
        elif kind == "content-delta":
            part = message["content"]
            yield _chunk({"content": part.get("text"), "reasoning_content": part.get("thinking")})
        elif kind == "message-end":
            reason = delta["finish_reason"]
            if opened or reason not in {"COMPLETE", "TOOL_CALLS", "MAX_TOKENS"} or (reason == "TOOL_CALLS" and not ids) or (ids and reason == "MAX_TOKENS"):
                raise ValueError("Incomplete Cohere tool response")
            usage = None
            # These are alternative locations for one snapshot, never deltas.
            for frame in (event.get("response") or {}, delta, event):
                tokens = (frame.get("usage") or {}).get("tokens")
                if not tokens:
                    continue
                prompt, completion = tokens.get("input_tokens", 0), tokens.get("output_tokens", 0)
                if any(type(value) is not int or value < 0 for value in (prompt, completion)):
                    raise ValueError("Invalid Cohere usage")
                if prompt or completion:
                    usage = {"prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": prompt + completion}
                    break
            yield _chunk({}, "tool_calls" if ids else "length" if reason == "MAX_TOKENS" else "stop", usage)
            return
        elif kind not in {"message-start", "content-start", "content-end", "tool-plan-delta", "citation-start", "citation-end"}:
            raise ValueError("Unsupported Cohere event")
    raise ValueError("Incomplete Cohere stream")


@asynccontextmanager
async def stream_tools(options: dict[str, Any], timeout: int) -> AsyncIterator[AsyncIterator[ChatCompletionChunk]]:
    """Avoid the pinned LiteLLM V2 iterator's JSON-line-only decoder."""
    endpoint = options.get("api_base") or "https://api.cohere.com/v2/chat"
    body = {"model": options["model"].removeprefix("cohere_chat/").removeprefix("v2/"), "messages": options["messages"], "stream": True}
    for key in ("tools", "temperature", "max_tokens", "top_p", "frequency_penalty", "presence_penalty", "seed", "stop"):
        if key in options:
            value = options[key]
            if key == "stop" and isinstance(value, str):
                value = [value]
            body[{"top_p": "p", "stop": "stop_sequences"}.get(key, key)] = value
    if options.get("tool_choice") in {"none", "required"}:
        body["tool_choice"] = options["tool_choice"].upper()
    headers = {"Authorization": f"Bearer {options['api_key']}", "Accept": "text/event-stream"}
    try:
        async with (
            httpx2.AsyncClient(timeout=timeout, follow_redirects=False, trust_env=False, transport=model_http.AsyncSDKTransport()) as client,
            client.stream("POST", endpoint, json=body, headers=headers) as response,
        ):
            if response.status_code != 200:
                raise ValueError("Cohere rejected the tool request")
            yield _events(response)
    except (httpx2.HTTPError, ValueError, KeyError, TypeError, AttributeError):
        # Never include credentials, payloads or provider text in model errors.
        raise ValueError("Cohere tool stream failed") from None
