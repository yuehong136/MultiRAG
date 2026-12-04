"""Real coding agents against the model gateway: a scripted upstream, a recording gateway on a local port, and shape-only capture.

``tests/manual/model_gateway_clients.py`` starts the installed Claude Code and
Codex against this; ``tests/unit/test_model_gateway_client_corpus.py`` replays
the requests they sent. Nothing here reaches the network.
"""

import asyncio
import json
import os
import re
import shutil
import subprocess
import threading
import time
from collections.abc import Awaitable, Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import uvicorn
from fastapi import FastAPI

from api.model_gateway import errors
from api.model_gateway.app import create_app
from api.model_gateway.catalog import UpstreamTarget, upstream_from_config
from api.model_gateway.limits import QuotaUse
from api.model_gateway.store import Caller, KeyUsage, PublicModel, RequestLogEntry, ResolvedModel
from api.model_gateway.web_search import Searcher, SearchSettings
from common.app_config import ModelGatewayConfig
from tests.support.model_gateway import QUIET

CALLER_KEY = "gw-conformance-key"
# The name Claude Code gives Anthropic's web search tool in the request its own WebSearch makes.
SEARCH_FUNCTION = "web_search"
UPSTREAM_ROOT = "http://upstream.test/v1"
# A scenario is chosen by this marker in the prompt, so the scripted upstream needs no state of its own.
_MARKER = re.compile(r"\[\[gw:([a-z-]+)\]\]")
_TOKEN = re.compile(r"\b[A-Z]{4,}-\d{2,}\b")
# Where the gateway reads a Codex release's model files by default, and what the scripted upstream serves in their place.
CODEX_RELEASE_HOST = "raw.githubusercontent.com"
STAND_IN_INSTRUCTIONS = "You are a coding agent under test. These lines stand in for the instructions a Codex release ships.\n"
STAND_IN_STOCK_ENTRY: dict[str, Any] = {
    "slug": "gpt-stock",
    "display_name": "GPT Stock",
    "description": "A model the release knows.",
    "base_instructions": "Instructions the release wrote for gpt-stock.",
    "default_reasoning_level": "medium",
    "supported_reasoning_levels": [{"effort": "medium", "description": "Balanced"}, {"effort": "high", "description": "Deep"}],
    "shell_type": "unified_exec",
    "visibility": "hide",
    "supported_in_api": False,
    "priority": 7,
    "upgrade": {"model": "gpt-next-stock", "migration_markdown": "Try the next one."},
    "support_verbosity": True,
    "default_verbosity": "low",
    "apply_patch_tool_type": "freeform",
    "truncation_policy": {"mode": "tokens", "limit": 10000},
    "context_window": 272000,
    "experimental_supported_tools": [],
}
# The wording of a service that names no context window, only the allowed input range.
OVERFLOW_RANGE_MESSAGE = "<400> InternalError.Algo.InvalidParameter: Range of input length should be [1, 129024]"
# What the scripted model reports as used when a conversation has nearly filled its context, and how its summary of
# such a conversation begins. A client that shortens the conversation asks for a summary; what it goes on with holds it.
FULL_CONTEXT_TOKENS = 260_000
SUMMARY_MARK = "CONVERSATION-SUMMARY"
_SUMMARISING = re.compile(r"summar", re.IGNORECASE)
OVERFLOW_MESSAGE = "This model's maximum context length is 131072 tokens. However, you requested 140211 tokens (108211 in the messages, 32000 in the completion). Please reduce the length of the messages or completion."


@dataclass(slots=True)
class Exchange:
    """One HTTP request and what answered it."""

    method: str
    path: str
    query: str
    headers: dict[str, str]
    body: Any
    status: int = 0
    response: bytes = b""


@dataclass(slots=True)
class Recorder:
    """What the client sent the gateway and what the gateway sent upstream, in arrival order."""

    inbound: list[Exchange] = field(default_factory=list)
    upstream: list[Exchange] = field(default_factory=list)
    records: list[RequestLogEntry] = field(default_factory=list)
    names: list[tuple[str, str]] = field(default_factory=list)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def add(self, side: str, exchange: Exchange) -> None:
        with self._lock:
            (self.inbound if side == "inbound" else self.upstream).append(exchange)

    def clear(self) -> None:
        with self._lock:
            self.inbound.clear()
            self.upstream.clear()
            self.records.clear()
            self.names.clear()


def _json(raw: bytes) -> Any:
    try:
        return json.loads(raw) if raw else None
    except ValueError:
        return None


class Recording:
    """ASGI wrapper that keeps every request and response of the app it wraps."""

    def __init__(self, app: Any, recorder: Recorder) -> None:
        self._app, self._recorder = app, recorder

    async def __call__(self, scope: dict[str, Any], receive: Callable[[], Awaitable[dict[str, Any]]], send: Callable[[dict[str, Any]], Awaitable[None]]) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        body, answer = bytearray(), bytearray()
        exchange = Exchange(
            scope["method"],
            scope["path"],
            scope.get("query_string", b"").decode("latin-1"),
            {name.decode("latin-1").lower(): value.decode("latin-1") for name, value in scope.get("headers", [])},
            None,
        )

        async def receiving() -> dict[str, Any]:
            message = await receive()
            if message["type"] == "http.request":
                body.extend(message.get("body", b""))
            return message

        async def sending(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.start":
                exchange.status = int(message["status"])
            elif message["type"] == "http.response.body":
                answer.extend(message.get("body", b""))
            await send(message)

        try:
            await self._app(scope, receiving, sending)
        finally:
            exchange.body, exchange.response = _json(bytes(body)), bytes(answer)
            self._recorder.add("inbound", exchange)


class MemoryStore:
    """One key that may call any model name; every name is served by the same upstream."""

    def __init__(self, recorder: Recorder, upstream: Callable[[str, str], UpstreamTarget], listed: tuple[str | PublicModel, ...] = ()) -> None:
        self._recorder, self._upstream, self._listed = recorder, upstream, listed
        # The owner's search service; ``None`` while none is set up.
        self.search: SearchSettings | None = None
        self.caller = Caller(key_id="k" * 32, tenant_id="tenant-conformance", key_name="client-conformance", allow_all_models=True)

    async def authenticate(self, authorization: str | None) -> Caller:
        # Claude Code sends the key as a bearer token or in x-api-key; the app hands either over as ``authorization``.
        if authorization not in (f"Bearer {CALLER_KEY}", CALLER_KEY):
            raise errors.invalid_api_key()
        return self.caller

    async def visible_models(self, caller: Caller) -> list[PublicModel]:
        return [PublicModel(model, 1700000000, endpoints=("chat",)) if isinstance(model, str) else model for model in self._listed]

    async def resolve_deployments(self, caller: Caller, name: str, model_type: str) -> list[ResolvedModel]:
        self._recorder.names.append((model_type, name))
        return [ResolvedModel("a" * 32, name, model_type, self._upstream(name, model_type))]

    async def record(self, entry: RequestLogEntry) -> None:
        self._recorder.records.append(entry)

    async def quota_used_since(self, key_id: str, unit: str, since: datetime) -> int:
        return 0

    async def usage_since(self, key_id: str, since: datetime) -> KeyUsage:
        return KeyUsage(requests=len(self._recorder.records))

    async def open_quota_window(self, key_id: str, window: str, span: timedelta, now: datetime) -> datetime:
        return now

    async def quota_uses(self, caller: Caller, now: datetime) -> list[QuotaUse]:
        return []

    async def search_settings(self, caller: Caller) -> SearchSettings | None:
        return self.search


def live_target(factory: str, model: str, base_url: str, api_key: str) -> Callable[[str, str], UpstreamTarget]:
    """One real model of ``factory``, addressed by the production relay rules, serving every call name."""

    def target(name: str, model_type: str) -> UpstreamTarget:
        return upstream_from_config({"llm_factory": factory, "llm_name": model, "api_base": base_url, "api_key": api_key}, "a" * 32, model_type)

    return target


class RecordingTransport(httpx.AsyncBaseTransport):
    """The real network, keeping each request and the status that answered it; a refusal keeps its body too."""

    def __init__(self, recorder: Recorder) -> None:
        self._recorder, self._network = recorder, httpx.AsyncHTTPTransport()
        # A deployed gateway's client follows the environment's proxy settings; a client given a transport does not.
        proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
        self._proxied = httpx.AsyncHTTPTransport(proxy=proxy) if proxy else None
        self._direct_hosts = [host.strip().lstrip(".") for host in (os.environ.get("NO_PROXY") or os.environ.get("no_proxy") or "").split(",") if host.strip()]

    def _route(self, host: str) -> httpx.AsyncHTTPTransport:
        direct = any(name == "*" or host == name or host.endswith("." + name) for name in self._direct_hosts)
        return self._network if self._proxied is None or direct else self._proxied

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        try:
            body = _json(request.content)
        except httpx.RequestNotRead:
            body = None
        exchange = Exchange(request.method, request.url.path, request.url.query.decode("latin-1"), {name.lower(): value for name, value in request.headers.items()}, body)
        self._recorder.add("upstream", exchange)
        response = await self._route(request.url.host).handle_async_request(request)
        exchange.status = response.status_code
        if response.status_code < 400:
            return response
        exchange.response = await response.aread()
        await response.aclose()
        headers = [(name, value) for name, value in response.headers.items() if name.lower() not in ("content-encoding", "content-length", "transfer-encoding")]
        return httpx.Response(response.status_code, headers=headers, content=exchange.response, request=request)

    async def aclose(self) -> None:
        await self._network.aclose()
        if self._proxied is not None:
            await self._proxied.aclose()


# The one model the scripted service has no Responses API for. A Responses caller reaches it through the gateway's bridge.
CHAT_ONLY_MODEL = "chat-only"


def scripted_target(name: str, model_type: str) -> UpstreamTarget:
    """An OpenAI-protocol service that also offers the Responses API, as a self-hosted engine does, for every model but one."""
    return UpstreamTarget("a" * 32, "VLLM", "scripted-upstream", UPSTREAM_ROOT, "upstream-key", responses=name != CHAT_ONLY_MODEL)


def _texts(content: Any) -> list[str]:
    if isinstance(content, str):
        return [content]
    found: list[str] = []
    for part in content if isinstance(content, list) else []:
        if isinstance(part, dict):
            for key in ("text", "content", "output"):
                if isinstance(part.get(key), str):
                    found.append(part[key])
                elif isinstance(part.get(key), list):
                    found.extend(_texts(part[key]))
    return found


def _sse(payload: Mapping[str, Any], event: str | None = None) -> bytes:
    head = f"event: {event}\n".encode() if event else b""
    return head + b"data: " + json.dumps(payload, ensure_ascii=False).encode() + b"\n\n"


class _Chunks(httpx.AsyncByteStream):
    def __init__(self, chunks: list[bytes], *, cut: bool = False) -> None:
        self._chunks, self._cut = chunks, cut

    async def __aiter__(self) -> Any:
        for chunk in self._chunks:
            await asyncio.sleep(0.01)
            yield chunk
        if self._cut:
            raise httpx.ReadError("scripted upstream closed the stream")


@dataclass(frozen=True, slots=True)
class _Call:
    name: str
    arguments: dict[str, Any]


@dataclass(frozen=True, slots=True)
class _Turn:
    """What the scripted model says in one turn."""

    text: str = ""
    reasoning: str = ""
    calls: tuple[_Call, ...] = ()
    # Chat-completions quirks real upstreams show.
    indexed: bool = True
    finish: str | None = None
    status: int = 200
    error: dict[str, Any] | None = None
    cut: bool = False
    # Input tokens the answer reports; 0 leaves the script's usual small number.
    used: int = 0


class ScriptedUpstream:
    """A model service whose answers follow the scenario named in the prompt.

    ``workspace`` holds the files its tool calls ask for; ``reader`` builds the
    tool call that reads one of them for the client under test.
    """

    def __init__(self, recorder: Recorder, workspace: Path, *, output_limit: int | None = None, eager_tools: bool = False) -> None:
        self._recorder, self._workspace = recorder, workspace
        # The largest ``max_tokens`` the model takes; a larger one is refused the way DashScope words it.
        self._output_limit = output_limit
        # Asked without a scenario, the model calls the first function it was given, as a real one does when the
        # question is what the function is for. A suite that asks plain questions needs that to see a tool call.
        self._eager_tools = eager_tools

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == CODEX_RELEASE_HOST:
            # The gateway reading a Codex release's model files; the stand-ins keep the real ones out of test runs.
            return self._release_file(request.url.path)
        body = _json(request.content)
        exchange = Exchange(request.method, request.url.path, request.url.query.decode("latin-1"), {name.lower(): value for name, value in request.headers.items()}, body)
        self._recorder.add("upstream", exchange)
        if not isinstance(body, dict):
            response = httpx.Response(400, json={"error": {"message": "the scripted upstream takes JSON objects"}})
        elif self._output_limit is not None and any(type(body.get(name)) is int and body[name] > self._output_limit for name in ("max_tokens", "max_completion_tokens", "max_output_tokens")):
            message = f"<400> InternalError.Algo.InvalidParameter: Range of max_tokens should be [1, {self._output_limit}]"
            response = httpx.Response(400, json={"error": {"message": message, "type": "invalid_request_error", "param": None, "code": "invalid_parameter_error"}})
        elif request.url.path.endswith("/chat/completions"):
            response = self._chat(body)
        elif request.url.path.endswith("/responses"):
            response = self._responses(body)
        else:
            response = httpx.Response(404, json={"error": {"message": f"the scripted upstream has no {request.url.path}"}})
        exchange.status = response.status_code
        return response

    def _release_file(self, path: str) -> httpx.Response:
        if "rust-v0.0.1" in path:
            return httpx.Response(404, text="404: Not Found")
        if path.endswith("/prompt.md"):
            return httpx.Response(200, text=STAND_IN_INSTRUCTIONS)
        if path.endswith("/models.json"):
            return httpx.Response(200, json={"models": [STAND_IN_STOCK_ENTRY]})
        return httpx.Response(404, text="404: Not Found")

    # -- the script -------------------------------------------------------------------------------------------------

    def _turn(self, scenario: str, prompts: list[str], results: list[str], tools: dict[str, dict[str, Any]], responses_api: bool) -> _Turn:
        tokens = sorted({token for result in results for token in _TOKEN.findall(result)})
        read = lambda name: self._read_call(name, tools, responses_api)
        if SEARCH_FUNCTION in tools:
            # The request a client's search tool makes for itself, with the search offered as a function by the gateway:
            # a model searches, then sums up what came back.
            if not results:
                return _Turn(calls=(_Call(SEARCH_FUNCTION, {"query": "gateway conformance"}),))
            return _Turn(text="The search found " + (" and ".join(tokens) if tokens else "nothing to name") + ".")
        if scenario == "text":
            return _Turn(text="pong")
        if scenario in ("read", "think", "stop-reason", "image"):
            target = "pixel.png" if scenario == "image" else "notes.txt"
            if not results:
                call = read(target)
                if call is None:
                    return _Turn(text="NO-READ-TOOL")
                return _Turn(reasoning="I should read the file first." if scenario == "think" else "", calls=(call,), finish="stop" if scenario == "stop-reason" else None)
            return _Turn(reasoning="The file gave me the token." if scenario == "think" else "", text="The token is " + (tokens[0] if tokens else "MISSING") if scenario != "image" else "IMAGE-SEEN")
        if scenario in ("parallel", "parallel-noindex"):
            if not results:
                calls = tuple(call for call in (read("notes.txt"), read("other.txt")) if call is not None)
                return _Turn(calls=calls, indexed=scenario == "parallel") if len(calls) == 2 else _Turn(text="NO-READ-TOOL")
            return _Turn(text="The tokens are " + (" and ".join(tokens) if tokens else "MISSING"))
        if scenario == "search":
            if "WebSearch" in tools and len(results) < 2:
                return _Turn(calls=(_Call("WebSearch", {"query": "gateway conformance"}),))
            if "ToolSearch" in tools and not results:
                # Claude Code keeps WebSearch back until the model asks its tool search for it.
                return _Turn(calls=(_Call("ToolSearch", {"query": "select:WebSearch", "max_results": 5}),))
            return _Turn(text="SEARCH-DONE " + " ".join(tokens) if results else "NO-SEARCH-TOOL")
        if scenario == "toolong":
            # The conversation outgrows the model after the first tool result: the service refuses it until it is
            # shortened. A client that knows the refusal for what it is sums the conversation up and goes on.
            summaries = [prompt for prompt in prompts if SUMMARY_MARK in prompt]
            if summaries:
                kept = sorted({token for summary in summaries for token in _TOKEN.findall(summary)})
                return _Turn(text="The token is " + (kept[0] if kept else "MISSING"))
            if results and prompts and _SUMMARISING.search(prompts[-1]):
                return _Turn(text=f"{SUMMARY_MARK} [[gw:toolong]] The file notes.txt was read; its token is {tokens[0] if tokens else 'MISSING'}.")
            if results:
                return _Turn(status=400, error={"message": OVERFLOW_RANGE_MESSAGE, "type": "invalid_request_error", "param": None, "code": "invalid_parameter_error"})
            call = read("notes.txt")
            return _Turn(calls=(call,)) if call is not None else _Turn(text="NO-READ-TOOL")
        if scenario == "full":
            summaries = [prompt for prompt in prompts if SUMMARY_MARK in prompt]
            if summaries:
                # The conversation goes on from its summary: what that kept is all the model has.
                kept = sorted({token for summary in summaries for token in _TOKEN.findall(summary)})
                return _Turn(text="The token is " + (kept[0] if kept else "MISSING"))
            if results and prompts and _SUMMARISING.search(prompts[-1]):
                # Asked to sum the conversation up. The marker keeps what follows in this scenario.
                return _Turn(text=f"{SUMMARY_MARK} [[gw:full]] The file notes.txt was read; its token is {tokens[0] if tokens else 'MISSING'}.")
            if results:
                return _Turn(text="NOT-COMPACTED The token is " + (tokens[0] if tokens else "MISSING"))
            call = read("notes.txt")
            return _Turn(calls=(call,), used=FULL_CONTEXT_TOKENS) if call is not None else _Turn(text="NO-READ-TOOL")
        if scenario == "overflow":
            return _Turn(status=400, error={"message": OVERFLOW_MESSAGE, "type": "invalid_request_error", "param": "messages", "code": "context_length_exceeded"})
        if scenario == "overflow-range":
            return _Turn(status=400, error={"message": OVERFLOW_RANGE_MESSAGE, "type": "invalid_request_error", "param": None, "code": "invalid_parameter_error"})
        if scenario == "cut":
            return _Turn(text="partial answer that never", cut=True)
        if self._eager_tools and tools and not results:
            name, schema = next(iter(tools.items()))
            required = schema.get("required") if isinstance(schema, dict) else None
            return _Turn(calls=(_Call(name, dict.fromkeys(required if isinstance(required, list) else [], "example")),))
        return _Turn(text="ok")

    def _read_call(self, name: str, tools: dict[str, dict[str, Any]], responses_api: bool) -> _Call | None:
        path = str(self._workspace / name)
        if "Read" in tools:
            return _Call("Read", {"file_path": path})
        # Codex has no file tool; it reads through whichever shell tool this version offers.
        for tool, schema in tools.items():
            properties = schema.get("properties") if isinstance(schema, dict) else None
            if not isinstance(properties, dict):
                continue
            command = f'Get-Content -Raw "{path}"' if os.name == "nt" else f'cat "{path}"'
            if isinstance(properties.get("command"), dict):
                wanted = properties["command"].get("type")
                argv = ["powershell.exe", "-NoProfile", "-Command", command] if os.name == "nt" else ["bash", "-lc", command]
                return _Call(tool, {"command": argv if wanted == "array" else command})
            if isinstance(properties.get("cmd"), dict):
                return _Call(tool, {"cmd": command})
        return None

    # -- chat completions -------------------------------------------------------------------------------------------

    def _chat(self, body: dict[str, Any]) -> httpx.Response:
        messages = [message for message in body.get("messages") or [] if isinstance(message, dict)]
        prompts = [text for message in messages if message.get("role") == "user" for text in _texts(message.get("content"))]
        results = [
            text if isinstance(message.get("content"), str) else json.dumps(message.get("content"), ensure_ascii=False)
            for message in messages
            if message.get("role") == "tool"
            for text in [message.get("content")]
        ]
        tools = {tool["function"]["name"]: tool["function"].get("parameters") or {} for tool in body.get("tools") or [] if isinstance(tool, dict) and isinstance(tool.get("function"), dict)}
        turn = self._turn(_scenario(prompts), prompts, results, tools, responses_api=False)
        if turn.error is not None:
            return httpx.Response(turn.status, json={"error": turn.error})
        finish = turn.finish or ("tool_calls" if turn.calls else "stop")
        sent = turn.used or 1200
        usage = {"prompt_tokens": sent, "completion_tokens": 30, "total_tokens": sent + 30, "prompt_tokens_details": {"cached_tokens": 1000}}
        # Numbered on from the calls already answered: a client drops a call whose id it has seen in the conversation.
        calls = [{"id": f"call_{len(results) + index + 1}", "type": "function", "function": {"name": call.name, "arguments": json.dumps(call.arguments)}} for index, call in enumerate(turn.calls)]
        if not body.get("stream"):
            message: dict[str, Any] = {"role": "assistant", "content": turn.text or None}
            if turn.reasoning:
                message["reasoning_content"] = turn.reasoning
            if calls:
                message["tool_calls"] = calls
            return httpx.Response(
                200, json={"id": "chatcmpl-scripted", "object": "chat.completion", "model": body.get("model"), "choices": [{"index": 0, "message": message, "finish_reason": finish}], "usage": usage}
            )

        def chunk(delta: dict[str, Any], finish_reason: str | None = None) -> bytes:
            return _sse({"id": "chatcmpl-scripted", "object": "chat.completion.chunk", "model": body.get("model"), "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}]})

        chunks = [chunk({"role": "assistant", "content": ""})]
        chunks += [chunk({"reasoning_content": piece}) for piece in _pieces(turn.reasoning)]
        chunks += [chunk({"content": piece}) for piece in _pieces(turn.text)]
        for index, call in enumerate(calls):
            head, tail = call["function"]["arguments"][:8], call["function"]["arguments"][8:]
            position = {"index": index} if turn.indexed else {}
            chunks.append(chunk({"tool_calls": [{**position, "id": call["id"], "type": "function", "function": {"name": call["function"]["name"], "arguments": head}}]}))
            chunks.append(chunk({"tool_calls": [{**position, "function": {"arguments": tail}}]}))
        if not turn.cut:
            chunks.append(chunk({}, finish))
            if isinstance(body.get("stream_options"), dict) and body["stream_options"].get("include_usage"):
                chunks.append(_sse({"id": "chatcmpl-scripted", "object": "chat.completion.chunk", "model": body.get("model"), "choices": [], "usage": usage}))
            chunks.append(b"data: [DONE]\n\n")
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=_Chunks(chunks, cut=turn.cut))

    # -- responses --------------------------------------------------------------------------------------------------

    def _responses(self, body: dict[str, Any]) -> httpx.Response:
        items = [item for item in body.get("input") or [] if isinstance(item, dict)] if isinstance(body.get("input"), list) else []
        prompts = [text for item in items if item.get("role") == "user" for text in _texts(item.get("content"))]
        if isinstance(body.get("input"), str):
            prompts.append(body["input"])
        results = [
            item["output"] if isinstance(item.get("output"), str) else json.dumps(item.get("output"), ensure_ascii=False)
            for item in items
            if item.get("type") in ("function_call_output", "custom_tool_call_output")
        ]
        tools = {tool["name"]: tool.get("parameters") or {} for tool in body.get("tools") or [] if isinstance(tool, dict) and tool.get("type") == "function" and isinstance(tool.get("name"), str)}
        turn = self._turn(_scenario(prompts), prompts, results, tools, responses_api=True)
        if turn.error is not None:
            return httpx.Response(turn.status, json={"error": turn.error})
        output: list[dict[str, Any]] = []
        if turn.reasoning:
            output.append({"type": "reasoning", "id": "rs_1", "summary": [{"type": "summary_text", "text": turn.reasoning}]})
        for index, call in enumerate(turn.calls):
            number = len(results) + index + 1
            output.append({"type": "function_call", "id": f"fc_{number}", "call_id": f"call_{number}", "name": call.name, "arguments": json.dumps(call.arguments), "status": "completed"})
        if turn.text:
            output.append({"type": "message", "id": "msg_1", "role": "assistant", "status": "completed", "content": [{"type": "output_text", "text": turn.text, "annotations": []}]})
        sent = turn.used or 1200
        usage = {"input_tokens": sent, "input_tokens_details": {"cached_tokens": 1000}, "output_tokens": 30, "output_tokens_details": {"reasoning_tokens": 0}, "total_tokens": sent + 30}
        response = {"id": "resp_scripted", "object": "response", "created_at": 1700000000, "model": body.get("model"), "status": "completed", "output": output, "usage": usage}
        if not body.get("stream"):
            return httpx.Response(200, json=response)
        events = [_sse({"type": "response.created", "sequence_number": 0, "response": {**response, "status": "in_progress", "output": [], "usage": None}}, "response.created")]
        for index, item in enumerate(output):
            events.append(
                _sse(
                    {"type": "response.output_item.added", "sequence_number": len(events), "output_index": index, "item": {**item, "status": "in_progress"} if "status" in item else item},
                    "response.output_item.added",
                )
            )
            if item["type"] == "message":
                events.append(
                    _sse(
                        {"type": "response.output_text.delta", "sequence_number": len(events), "output_index": index, "item_id": item["id"], "content_index": 0, "delta": turn.text},
                        "response.output_text.delta",
                    )
                )
            events.append(_sse({"type": "response.output_item.done", "sequence_number": len(events), "output_index": index, "item": item}, "response.output_item.done"))
        if not turn.cut:
            events.append(_sse({"type": "response.completed", "sequence_number": len(events), "response": response}, "response.completed"))
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=_Chunks(events, cut=turn.cut))


def _scenario(prompts: list[str]) -> str:
    for prompt in reversed(prompts):
        found = _MARKER.findall(prompt)
        if found:
            return found[-1]
    return ""


def _pieces(text: str) -> list[str]:
    half = max(1, len(text) // 2)
    return [piece for piece in (text[:half], text[half:]) if piece]


def gateway_app(
    recorder: Recorder,
    transport: httpx.AsyncBaseTransport | None,
    upstream: Callable[[str, str], UpstreamTarget] = scripted_target,
    *,
    listed: tuple[str | PublicModel, ...] = (),
    search: SearchSettings | None = None,
    searcher: Searcher | None = None,
    **settings: Any,
) -> FastAPI:
    """The data plane with an in-memory store. ``transport=None`` reaches the real network.

    ``search`` is the owner's search service and ``searcher`` what runs a search at it; without them a model that
    asks for a web search is told there is none.
    """
    store = MemoryStore(recorder, upstream, listed)
    store.search = search
    return create_app(store=store, transport=transport, config=ModelGatewayConfig(**{"enabled": True, **QUIET, **settings}), searcher=searcher)


@contextmanager
def serve(app: Any, recorder: Recorder) -> Iterator[str]:
    """Run ``app`` on a free local port in a thread; yields its origin."""
    server = uvicorn.Server(uvicorn.Config(Recording(app, recorder), host="127.0.0.1", port=0, log_level="warning", lifespan="on"))
    thread = threading.Thread(target=server.run, name="gateway-under-test", daemon=True)
    thread.start()
    deadline = time.monotonic() + 60
    while not server.started:
        if not thread.is_alive() or time.monotonic() > deadline:
            raise RuntimeError("the gateway under test did not start")
        time.sleep(0.05)
    port = server.servers[0].sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(30)


# -- starting the clients -------------------------------------------------------------------------------------------

# Settings of the developer's own agent sessions must not leak into the client under test.
_FOREIGN = ("CLAUDE", "ANTHROPIC", "CODEX", "OPENAI", "MCP_")


def clean_environment(**added: str) -> dict[str, str]:
    environment = {name: value for name, value in os.environ.items() if not name.upper().startswith(_FOREIGN)}
    environment.update({"NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost", **added})
    return environment


@dataclass(slots=True)
class ClientRun:
    exit_code: int | None
    stdout: str
    stderr: str
    seconds: float
    # The final answer the client printed, when it could be read.
    answer: str = ""


def _run(command: list[str], prompt: str, cwd: Path, environment: dict[str, str], timeout: float) -> ClientRun:
    started = time.monotonic()
    try:
        done = subprocess.run(command, input=prompt, cwd=cwd, env=environment, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout, check=False)
        return ClientRun(done.returncode, done.stdout, done.stderr, time.monotonic() - started)
    except subprocess.TimeoutExpired as expired:
        out = expired.stdout.decode("utf-8", "replace") if isinstance(expired.stdout, bytes) else expired.stdout or ""
        err = expired.stderr.decode("utf-8", "replace") if isinstance(expired.stderr, bytes) else expired.stderr or ""
        return ClientRun(None, out, err, time.monotonic() - started)


def client_version(executable: str) -> str:
    path = shutil.which(executable)
    if path is None:
        return ""
    for _attempt in range(3):
        try:
            # Its own environment and no stdin: a client started with the developer's session variables, or left to
            # read an inherited pipe, can wait instead of answering.
            done = subprocess.run([path, "--version"], capture_output=True, text=True, stdin=subprocess.DEVNULL, env=clean_environment(), timeout=120, check=False)
        except subprocess.TimeoutExpired:
            continue
        found = re.search(r"\d+\.\d+\.\d+", done.stdout)
        if found:
            return found.group(0)
    raise RuntimeError(f"`{executable} --version` did not answer with a version; the captures are filed under it")


def run_claude_code(origin: str, home: Path, workspace: Path, prompt: str, *, model: str | None, extra: Mapping[str, str] | None = None, timeout: float = 240.0) -> ClientRun:
    """Claude Code in print mode with its own empty configuration directory, pointed at ``origin``."""
    executable = shutil.which("claude")
    if executable is None:
        raise RuntimeError("Claude Code is not installed (no `claude` on PATH)")
    environment = clean_environment(
        ANTHROPIC_BASE_URL=origin,
        ANTHROPIC_AUTH_TOKEN=CALLER_KEY,
        CLAUDE_CONFIG_DIR=str(home),
        CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1",
        DISABLE_AUTOUPDATER="1",
        **(extra or {}),
    )
    command = [executable, "-p", "--output-format", "json", "--max-turns", "8", "--strict-mcp-config", "--no-session-persistence", "--allowedTools", "Read", "WebSearch"]
    if model:
        command += ["--model", model]
    run = _run(command, prompt, workspace, environment, timeout)
    result = _json(run.stdout.encode("utf-8"))
    if isinstance(result, dict) and isinstance(result.get("result"), str):
        run.answer = result["result"]
    return run


def run_codex(origin: str, home: Path, workspace: Path, prompt: str, *, model: str, own_base_url: bool = False, timeout: float = 240.0) -> ClientRun:
    """Codex in exec mode with its own configuration directory, using ``origin`` as a custom Responses provider.

    ``own_base_url`` points it at the gateway's base URL for Codex instead of the plain ``/v1``.
    """
    executable = shutil.which("codex")
    if executable is None:
        raise RuntimeError("Codex is not installed (no `codex` on PATH)")
    home.mkdir(parents=True, exist_ok=True)
    provider = ['name = "gateway"', f'base_url = "{origin}{"/codex" if own_base_url else ""}/v1"', 'wire_api = "responses"', 'env_key = "GATEWAY_API_KEY"']
    if own_base_url:
        # What makes Codex ask a provider for its models at startup.
        provider.append(f'model_catalog_url = "{origin}/codex/v1/models"')
    (home / "config.toml").write_text("\n".join([f'model = "{model}"', 'model_provider = "gateway"', "", "[model_providers.gateway]", *provider, ""]), encoding="utf-8")
    answer = home / "last-message.txt"
    answer.unlink(missing_ok=True)
    environment = clean_environment(CODEX_HOME=str(home), GATEWAY_API_KEY=CALLER_KEY)
    command = [executable, "exec", "--json", "--skip-git-repo-check", "--ephemeral", "--sandbox", "read-only", "-C", str(workspace), "-o", str(answer), "-"]
    run = _run(command, prompt, workspace, environment, timeout)
    if answer.is_file():
        run.answer = answer.read_text(encoding="utf-8", errors="replace")
    return run


# -- shape-only capture ---------------------------------------------------------------------------------------------

# Values that say how a request is built rather than what the user or the client's prompt said.
_KEPT_KEYS = frozenset(
    {"type", "role", "name", "model", "id", "tool_use_id", "call_id", "media_type", "effort", "format", "ttl", "status", "$schema", "pattern", "namespace", "syntax", "summary_type"}
)
_KEPT_HEADERS = ("user-agent", "anthropic-version", "anthropic-beta", "anthropic-dangerous-direct-browser-access", "x-app", "content-type", "accept", "originator", "openai-beta", "version")
_SECRET_HEADERS = ("authorization", "x-api-key")
_HEX = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}|[0-9a-fA-F]{16,}")
_BILLING = re.compile(r"^x-anthropic-billing-header:")


def _mask(value: str) -> str:
    return _HEX.sub(lambda found: "<uuid>" if "-" in found.group(0) else "<hex>", value)


def shape(value: Any, key: str = "") -> Any:
    """``value`` with its structure, names and enumerations kept and every free text replaced by its length.

    The clients' system prompts and tool descriptions are their vendors' text
    and the workspace paths are this machine's; neither belongs in the repo.
    """
    if isinstance(value, dict):
        return {name: shape(item, name) for name, item in value.items()}
    if isinstance(value, list):
        return [shape(item, key) for item in value]
    if not isinstance(value, str):
        return value
    if _BILLING.match(value):
        # Claude Code's attribution block: the gateway has to recognise it, so its field names stay.
        return re.sub(r"=[^;]*", "=<value>", value)
    if key in _KEPT_KEYS or (
        len(value) <= 24
        and not any(character.isspace() for character in value)
        and key not in ("text", "thinking", "data", "signature", "arguments", "output", "content", "description", "encrypted_content")
    ):
        return _mask(value)
    return f"<{len(value)} chars>"


def shape_headers(headers: Mapping[str, str]) -> dict[str, str]:
    kept = {name: _mask(value) for name, value in headers.items() if name in _KEPT_HEADERS or name.startswith(("x-claude-code-", "x-stainless-", "x-codex-", "x-openai-"))}
    kept.update({name: "<credential>" for name in _SECRET_HEADERS if name in headers})
    kept.update({name: "<id>" for name in ("session_id", "session-id", "conversation_id", "x-client-request-id") if name in headers})
    return dict(sorted(kept.items()))


def shape_exchange(exchange: Exchange) -> dict[str, Any]:
    return {"method": exchange.method, "path": exchange.path, "query": _mask(exchange.query), "headers": shape_headers(exchange.headers), "body": shape(exchange.body), "status": exchange.status}
