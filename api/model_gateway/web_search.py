"""Web search run by the gateway, for callers that declare Anthropic's ``web_search`` server tool.

Anthropic's API runs that tool itself. Other model services do not: a request
that declares it is answered from the model's memory, worded as if a search
had been made (DashScope's Messages API drops the tool without a word, and so
did the translation to chat completions). Claude Code's WebSearch is such a
request: it asks the model, in a call of its own, to "perform a web search".

So for a model that is not served by Anthropic the gateway takes the tool
over, the way LiteLLM's web search interception does. The model is given a
function tool of the same name; when it calls it, the gateway runs the search
with the provider the owner configured, hands the results back, and lets the
model go on, until it answers. The caller sees one message, in the blocks
Anthropic's API would have sent: ``server_tool_use``, ``web_search_tool_result``
and text, with the searches counted in ``usage.server_tool_use``. Unlike
LiteLLM, which buffers such a turn whole, each upstream answer is passed on as
it streams.

Without a configured provider the search fails with ``unavailable``: the model
then says it could not search instead of inventing results.

Searches go through LiteLLM's search API (``litellm.asearch``), which speaks
to Tavily, Brave, Exa, SearXNG and others in one shape. It is imported on
first use, like the Messages adapter.
"""

import asyncio
import base64
import binascii
import contextlib
import json
import logging
import uuid
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Iterator
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)

# Anthropic names its versions of the tool "web_search_20250305", "web_search_20260209", ...
_TOOL_TYPE_PREFIX = "web_search_"
SERVER_TOOL_USE = "server_tool_use"
RESULT = "web_search_tool_result"
# What a caller may ask for at most in one turn, whatever ``max_uses`` it declares, and what it gets when it declares none.
MAX_USES_CEILING = 10
DEFAULT_MAX_USES = 5
# Anthropic's limit on a query; a longer one is refused with ``query_too_long``.
_MAX_QUERY_LENGTH = 1000
_SEARCH_TIMEOUT_SECONDS = 20.0
_MAX_SNIPPET_LENGTH = 2000
DEFAULT_MAX_RESULTS = 5
# What marks ``encrypted_content`` as written here: the snippet, to give back to the model on a later turn.
_SEAL = "gw1."

# Anthropic's ``error_code`` values of a ``web_search_tool_result_error``, and what the model is told for each.
UNAVAILABLE = "unavailable"
MAX_USES_EXCEEDED = "max_uses_exceeded"
TOO_MANY_REQUESTS = "too_many_requests"
INVALID_INPUT = "invalid_tool_input"
QUERY_TOO_LONG = "query_too_long"
_FAILURE_WORDS = {
    UNAVAILABLE: "The web search could not be run: it is not available on this gateway right now. Do not guess what it would have found; say that you could not search.",
    MAX_USES_EXCEEDED: "The web search was not run: this turn has used all the searches it may make. Answer from the results you already have.",
    TOO_MANY_REQUESTS: "The web search could not be run: the search service is rate limited right now. Do not guess what it would have found.",
    INVALID_INPUT: "The web search was not run: the call needs a non-empty `query` string.",
    QUERY_TOO_LONG: "The web search was not run: the query is too long. Search again with a shorter query.",
}

# The search services offered, by LiteLLM's name for each, and what each needs to be reached.
# LiteLLM's "duckduckgo" is left out: it is the Instant Answer API, which has an abstract for a well-known
# name and nothing for an ordinary query (tried on 2026-12-03: no results).
PROVIDERS: dict[str, tuple[bool, bool]] = {
    # name: (needs an API key, needs an address)
    "tavily": (True, False),
    "brave": (True, False),
    "exa_ai": (True, False),
    "serper": (True, False),
    "perplexity": (True, False),
    "firecrawl": (True, False),
    "linkup": (True, False),
    "searxng": (False, True),
}


@dataclass(frozen=True, slots=True)
class SearchSettings:
    """The owner's search service."""

    provider: str
    api_key: str = ""
    api_base: str = ""
    max_results: int = DEFAULT_MAX_RESULTS


@dataclass(frozen=True, slots=True)
class SearchTool:
    """The web search tool as a caller declared it."""

    name: str
    max_uses: int = DEFAULT_MAX_USES
    allowed_domains: tuple[str, ...] = ()
    blocked_domains: tuple[str, ...] = ()
    country: str | None = None


@dataclass(frozen=True, slots=True)
class Hit:
    title: str
    url: str
    snippet: str = ""
    date: str | None = None


class SearchFailed(Exception):
    """A search that gave no results to hand on.

    ``code`` is one of Anthropic's error codes, which is all a caller's model
    is told. ``detail`` is what went wrong, for the owner trying a service out.
    """

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(code)
        self.code = code
        self.detail = detail


class LegFailed(Exception):
    """An upstream answer of a turn under way could not be had; ``message`` is for the caller."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


# Runs one search for a caller's tool; raises ``SearchFailed``.
Searcher = Callable[[SearchSettings, str, SearchTool], Awaitable[list[Hit]]]


def settings_of(stored: Any) -> SearchSettings | None:
    """The search service as an owner's settings row holds it; ``None`` when none is set up."""
    if not isinstance(stored, dict) or stored.get("provider") not in PROVIDERS:
        return None
    results = stored.get("max_results")
    return SearchSettings(
        provider=stored["provider"],
        api_key=str(stored.get("api_key") or ""),
        api_base=str(stored.get("api_base") or ""),
        max_results=results if type(results) is int and 1 <= results <= 20 else DEFAULT_MAX_RESULTS,
    )


def _domains(value: Any) -> tuple[str, ...]:
    return tuple(item.strip().lower() for item in value if isinstance(item, str) and item.strip()) if isinstance(value, list) else ()


def declared(payload: dict[str, Any]) -> SearchTool | None:
    """The web search server tool of a Messages request, if it declares one."""
    for tool in payload.get("tools") or []:
        if not isinstance(tool, dict) or "input_schema" in tool or not str(tool.get("type") or "").startswith(_TOOL_TYPE_PREFIX):
            continue
        uses = tool.get("max_uses")
        location = tool.get("user_location")
        country = location.get("country") if isinstance(location, dict) else None
        return SearchTool(
            name=str(tool.get("name") or "web_search"),
            max_uses=min(uses, MAX_USES_CEILING) if type(uses) is int and uses > 0 else DEFAULT_MAX_USES,
            allowed_domains=_domains(tool.get("allowed_domains")),
            blocked_domains=_domains(tool.get("blocked_domains")),
            country=country if isinstance(country, str) and country else None,
        )
    return None


def _function_tool(tool: SearchTool) -> dict[str, Any]:
    return {
        "name": tool.name,
        "description": (
            "Search the web and get back the top results, each with its title, address and an excerpt. "
            "Use it for anything that may have changed since your training or that you are not sure of. One call runs one query."
        ),
        "input_schema": {"type": "object", "properties": {"query": {"type": "string", "description": "The search query."}}, "required": ["query"]},
    }


# --- what a search gave, in the caller's blocks and in the model's words ----------------------------------------------


def _seal(snippet: str) -> str:
    return _SEAL + base64.urlsafe_b64encode(snippet.encode("utf-8")).decode("ascii")


def _unseal(sealed: Any) -> str:
    if not isinstance(sealed, str) or not sealed.startswith(_SEAL):
        # Sealed by Anthropic's API on an earlier turn: only it can read that.
        return ""
    try:
        return base64.urlsafe_b64decode(sealed[len(_SEAL) :].encode("ascii")).decode("utf-8")
    except (binascii.Error, ValueError, UnicodeDecodeError):
        return ""


def result_content(hits: list[Hit]) -> list[dict[str, Any]]:
    """Search results as the content of Anthropic's ``web_search_tool_result`` block."""
    return [{"type": "web_search_result", "title": hit.title, "url": hit.url, "encrypted_content": _seal(hit.snippet), "page_age": hit.date} for hit in hits]


def error_content(code: str) -> dict[str, Any]:
    return {"type": "web_search_tool_result_error", "error_code": code}


def _hits_of(content: Any) -> list[Hit] | str:
    """The results a ``web_search_tool_result`` block holds, or the error code it reports."""
    if isinstance(content, dict):
        return str(content.get("error_code") or UNAVAILABLE)
    hits = []
    for item in content if isinstance(content, list) else []:
        if isinstance(item, dict) and item.get("type") == "web_search_result" and isinstance(item.get("url"), str):
            age = item.get("page_age")
            hits.append(Hit(title=str(item.get("title") or ""), url=item["url"], snippet=_unseal(item.get("encrypted_content")), date=age if isinstance(age, str) else None))
    return hits


def words_for_model(outcome: list[Hit] | str) -> str:
    """What the model reads as the result of its search call."""
    if isinstance(outcome, str):
        return _FAILURE_WORDS.get(outcome, _FAILURE_WORDS[UNAVAILABLE])
    if not outcome:
        return "The search returned no results."
    entries = []
    for number, hit in enumerate(outcome, 1):
        lines = [f"[{number}] {hit.title or hit.url}", f"URL: {hit.url}"]
        if hit.date:
            lines.append(f"Published: {hit.date}")
        if hit.snippet:
            lines.append(hit.snippet)
        entries.append("\n".join(lines))
    return "\n\n".join(entries)


# --- the request the model is sent ------------------------------------------------------------------------------------


def _without_citations(block: dict[str, Any]) -> dict[str, Any]:
    # Citations point into search results by Anthropic's own index; no other service knows what to do with them.
    return {key: value for key, value in block.items() if key != "citations"} if block.get("type") == "text" and "citations" in block else block


def _history(messages: list[Any], name: str) -> list[Any]:
    """Earlier turns with their searches as ordinary tool calls and results.

    Anthropic keeps a search and its results inside one assistant message. To
    a model that calls a function tool they are a call, a user message with
    the result, and whatever the assistant said after it: the message is split
    there. A result that ends its message joins the user turn that follows.
    """
    rewritten: list[Any] = []
    # Results waiting for a user message to carry them.
    carried: list[dict[str, Any]] = []
    for message in messages:
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(message, dict) or not isinstance(content, list):
            if carried:
                rewritten.append({"role": "user", "content": carried})
                carried = []
            rewritten.append(message)
            continue
        if message.get("role") != "assistant":
            rewritten.append({**message, "content": [*carried, *content]} if carried else message)
            carried = []
            continue
        if carried:
            rewritten.append({"role": "user", "content": carried})
            carried = []
        said: list[Any] = []
        asked: list[str] = []
        for block in content:
            kind = block.get("type") if isinstance(block, dict) else None
            if kind == SERVER_TOOL_USE and block.get("name") == name:
                if carried:
                    # A further search after results: what was said so far and those results come first.
                    rewritten += [{"role": "assistant", "content": said}, {"role": "user", "content": carried}]
                    said, carried, asked = [], [], []
                said.append({"type": "tool_use", "id": block.get("id"), "name": name, "input": block.get("input") if isinstance(block.get("input"), dict) else {}})
                asked.append(str(block.get("id")))
            elif kind == RESULT:
                if block.get("tool_use_id") in asked:
                    asked.remove(block["tool_use_id"])
                    outcome = _hits_of(block.get("content"))
                    carried.append({"type": "tool_result", "tool_use_id": block["tool_use_id"], "content": words_for_model(outcome), **({"is_error": True} if isinstance(outcome, str) else {})})
            else:
                if carried and not asked:
                    rewritten += [{"role": "assistant", "content": said}, {"role": "user", "content": carried}]
                    said, carried = [], []
                said.append(_without_citations(block) if isinstance(block, dict) else block)
        # A search whose result never came would leave a call unanswered, which every service refuses.
        carried += [{"type": "tool_result", "tool_use_id": identifier, "content": _FAILURE_WORDS[UNAVAILABLE], "is_error": True} for identifier in asked]
        if said:
            rewritten.append({**message, "content": said})
    if carried:
        rewritten.append({"role": "user", "content": carried})
    return rewritten


def prepare(payload: dict[str, Any], tool: SearchTool) -> dict[str, Any]:
    """The caller's request as the model is sent it: the search as a function tool, earlier searches as tool calls, streamed."""
    request = dict(payload)
    request["tools"] = [
        _function_tool(tool) if isinstance(item, dict) and "input_schema" not in item and str(item.get("type") or "").startswith(_TOOL_TYPE_PREFIX) else item for item in payload.get("tools") or []
    ]
    request["messages"] = _history(list(payload.get("messages") or []), tool.name)
    request["stream"] = True
    return request


# --- reading and writing Messages event streams -----------------------------------------------------------------------

_SEPARATORS = (b"\r\n\r\n", b"\n\n", b"\r\r")


async def events_of(stream: AsyncIterator[bytes]) -> AsyncGenerator[dict[str, Any], None]:
    """The events of a Messages stream, as the objects their ``data`` lines hold."""
    buffer = bytearray()
    async for chunk in stream:
        buffer += chunk
        while True:
            ends = [(index, len(separator)) for separator in _SEPARATORS if (index := buffer.find(separator)) >= 0]
            if not ends:
                break
            index, length = min(ends)
            raw = bytes(buffer[:index])
            del buffer[: index + length]
            data = b"\n".join(line[5:].lstrip(b" ") for line in raw.splitlines() if line.startswith(b"data:"))
            if not data:
                continue
            try:
                event = json.loads(data)
            except ValueError:
                continue
            if isinstance(event, dict) and isinstance(event.get("type"), str):
                yield event


def message_events(message: dict[str, Any]) -> Iterator[dict[str, Any]]:
    """A complete Messages answer as the events a stream of it would have had."""
    content = [block for block in message.get("content") or [] if isinstance(block, dict)]
    yield {"type": "message_start", "message": {**message, "content": [], "stop_reason": None, "stop_sequence": None}}
    for index, block in enumerate(content):
        kind = block.get("type")
        if kind == "text":
            yield {"type": "content_block_start", "index": index, "content_block": {**block, "text": ""}}
            yield {"type": "content_block_delta", "index": index, "delta": {"type": "text_delta", "text": block.get("text") or ""}}
        elif kind == "tool_use":
            yield {"type": "content_block_start", "index": index, "content_block": {**block, "input": {}}}
            yield {"type": "content_block_delta", "index": index, "delta": {"type": "input_json_delta", "partial_json": json.dumps(block.get("input") or {}, ensure_ascii=False)}}
        elif kind == "thinking":
            yield {"type": "content_block_start", "index": index, "content_block": {**block, "thinking": "", "signature": ""}}
            yield {"type": "content_block_delta", "index": index, "delta": {"type": "thinking_delta", "thinking": block.get("thinking") or ""}}
            if block.get("signature"):
                yield {"type": "content_block_delta", "index": index, "delta": {"type": "signature_delta", "signature": block["signature"]}}
        else:
            yield {"type": "content_block_start", "index": index, "content_block": block}
        yield {"type": "content_block_stop", "index": index}
    yield {"type": "message_delta", "delta": {"stop_reason": message.get("stop_reason"), "stop_sequence": message.get("stop_sequence")}, "usage": message.get("usage") or {}}
    yield {"type": "message_stop"}


def _apply(block: dict[str, Any], delta: dict[str, Any], partial: dict[int, str], index: int) -> None:
    kind = delta.get("type")
    if kind == "text_delta":
        block["text"] = str(block.get("text") or "") + str(delta.get("text") or "")
    elif kind == "thinking_delta":
        block["thinking"] = str(block.get("thinking") or "") + str(delta.get("thinking") or "")
    elif kind == "signature_delta":
        block["signature"] = str(block.get("signature") or "") + str(delta.get("signature") or "")
    elif kind == "input_json_delta":
        partial[index] = partial.get(index, "") + str(delta.get("partial_json") or "")
    elif kind == "citations_delta" and isinstance(delta.get("citation"), dict):
        block.setdefault("citations", []).append(delta["citation"])


def _closed(block: dict[str, Any], partial: dict[int, str], index: int) -> None:
    if index in partial:
        try:
            parsed = json.loads(partial.pop(index) or "{}")
        except ValueError:
            parsed = {}
        block["input"] = parsed if isinstance(parsed, dict) else {}


def assemble(events: list[dict[str, Any]]) -> dict[str, Any]:
    """The complete Messages answer a stream of events adds up to."""
    message: dict[str, Any] = {}
    blocks: dict[int, dict[str, Any]] = {}
    partial: dict[int, str] = {}
    for event in events:
        kind = event.get("type")
        if kind == "message_start" and isinstance(event.get("message"), dict):
            message = dict(event["message"])
        elif kind == "content_block_start" and isinstance(event.get("content_block"), dict):
            blocks[event["index"]] = dict(event["content_block"])
        elif kind == "content_block_delta" and event.get("index") in blocks and isinstance(event.get("delta"), dict):
            _apply(blocks[event["index"]], event["delta"], partial, event["index"])
        elif kind == "content_block_stop" and event.get("index") in blocks:
            _closed(blocks[event["index"]], partial, event["index"])
        elif kind == "message_delta":
            delta = _object(event.get("delta"))
            message["stop_reason"], message["stop_sequence"] = delta.get("stop_reason"), delta.get("stop_sequence")
            if isinstance(event.get("usage"), dict):
                message["usage"] = {**(message.get("usage") or {}), **event["usage"]}
    message["content"] = [blocks[index] for index in sorted(blocks)]
    return message


# --- one turn ---------------------------------------------------------------------------------------------------------

_COUNTS = ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")


def _number(value: Any) -> int:
    return value if type(value) is int and value > 0 else 0


def _object(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


@dataclass(slots=True)
class _Call:
    """A search the model asked for in the answer being read."""

    upstream_id: str
    caller_id: str
    query: Any


@dataclass(slots=True)
class Turn:
    """One answer to the caller, built from as many upstream answers as the model's searches take."""

    payload: dict[str, Any]
    tool: SearchTool
    # Runs a query; raises ``SearchFailed``.
    search: Callable[[str], Awaitable[list[Hit]]]
    # The request of the upstream answer being read; the first one is ready when the turn is made.
    request: dict[str, Any] = field(init=False)
    # Searches run, and those the model asked for, whether they were run or refused.
    searches: int = 0
    asked: int = 0
    # Token counts of all upstream answers together, in Anthropic's fields.
    counts: dict[str, int] = field(default_factory=lambda: dict.fromkeys(_COUNTS, 0))
    # Whether the turn ended with an ``error`` event instead of an answer.
    failed: bool = False
    _next_index: int = 0
    _started: bool = False
    _done: dict[str, list[Hit] | str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.request = prepare(self.payload, self.tool)

    @property
    def usage(self) -> dict[str, Any]:
        """The turn's usage as its last event reports it."""
        return {**self.counts, "server_tool_use": {"web_search_requests": self.searches}}

    async def run(self, first: AsyncIterator[bytes], following: Callable[[dict[str, Any]], Awaitable[AsyncIterator[bytes]]]) -> AsyncGenerator[dict[str, Any], None]:
        """The events of the caller's one message. ``following`` opens the next upstream answer; it raises ``LegFailed``."""
        stream = first
        # After its first answer the model gets one more for every search it may make, and one to answer in.
        last = self.tool.max_uses + 1
        for number in range(last + 1):
            blocks: list[dict[str, Any]] = []
            calls: list[_Call] = []
            leg = _Leg()
            # Closed level by level when the caller hangs up, so the upstream connection is given back at once.
            async with contextlib.aclosing(self._read(stream, blocks, calls, leg)) as reading:
                async for event in reading:
                    yield event
            if self.failed:
                return
            if leg.stop is None:
                async for event in self._fail("The model service ended its answer early."):
                    yield event
                return
            if not calls:
                yield {"type": "message_delta", "delta": {"stop_reason": leg.stop, "stop_sequence": leg.stop_sequence}, "usage": self.usage}
                yield {"type": "message_stop"}
                return
            results = []
            for call in calls:
                outcome = await self._outcome(call.query)
                index, self._next_index = self._next_index, self._next_index + 1
                content = error_content(outcome) if isinstance(outcome, str) else result_content(outcome)
                yield {"type": "content_block_start", "index": index, "content_block": {"type": RESULT, "tool_use_id": call.caller_id, "content": content}}
                yield {"type": "content_block_stop", "index": index}
                results.append({"type": "tool_result", "tool_use_id": call.upstream_id, "content": words_for_model(outcome), **({"is_error": True} if isinstance(outcome, str) else {})})
            if leg.caller_tools:
                # The model also called tools of the caller's own: the turn is theirs now, and comes back with their results.
                yield {"type": "message_delta", "delta": {"stop_reason": "tool_use", "stop_sequence": None}, "usage": self.usage}
                yield {"type": "message_stop"}
                return
            if number == last:
                # It went on searching to the end: it is asked nothing more, and the turn ends with what it has said.
                break
            self.request = {**self.request, "messages": [*self.request["messages"], {"role": "assistant", "content": blocks}, {"role": "user", "content": results}]}
            if isinstance(self.request.get("tool_choice"), dict) and self.request["tool_choice"].get("type") in ("tool", "any"):
                # A forced call was made; forcing it again would never let the model answer.
                self.request["tool_choice"] = {"type": "auto"}
            try:
                stream = await following(self.request)
            except LegFailed as error:
                async for event in self._fail(error.message):
                    yield event
                return
        yield {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None}, "usage": self.usage}
        yield {"type": "message_stop"}

    async def _fail(self, message: str) -> AsyncIterator[dict[str, Any]]:
        self.failed = True
        yield {"type": "error", "error": {"type": "api_error", "message": message}}

    async def _read(self, stream: AsyncIterator[bytes], blocks: list[dict[str, Any]], calls: list[_Call], leg: "_Leg") -> AsyncGenerator[dict[str, Any], None]:
        """Pass one upstream answer on, renumbered into the caller's message, with its search calls as server tool uses."""
        counts: dict[str, int] = {}
        position: dict[int, tuple[int, int]] = {}
        partial: dict[int, str] = {}
        searching: dict[int, str] = {}
        try:
            async with contextlib.aclosing(events_of(stream)) as events:
                async for event in events:
                    kind = event["type"]
                    if kind == "message_start":
                        reported = _object(_object(event.get("message")).get("usage"))
                        counts.update({name: _number(reported[name]) for name in _COUNTS if name in reported})
                        if not self._started:
                            self._started = True
                            yield event
                    elif kind == "content_block_start" and isinstance(event.get("content_block"), dict) and type(event.get("index")) is int:
                        block = dict(event["content_block"])
                        position[event["index"]] = (len(blocks), self._next_index)
                        blocks.append(block)
                        if block.get("type") == "tool_use" and block.get("name") == self.tool.name:
                            searching[event["index"]] = f"srvtoolu_{uuid.uuid4().hex[:24]}"
                            shown: dict[str, Any] = {"type": SERVER_TOOL_USE, "id": searching[event["index"]], "name": self.tool.name, "input": {}}
                        else:
                            leg.caller_tools = leg.caller_tools or block.get("type") == "tool_use"
                            # A copy: the block kept here goes on growing with its deltas, the event already sent must not.
                            shown = dict(block)
                        yield {"type": "content_block_start", "index": self._next_index, "content_block": shown}
                        self._next_index += 1
                    elif kind == "content_block_delta" and event.get("index") in position and isinstance(event.get("delta"), dict):
                        held, shown_at = position[event["index"]]
                        _apply(blocks[held], event["delta"], partial, event["index"])
                        yield {**event, "index": shown_at}
                    elif kind == "content_block_stop" and event.get("index") in position:
                        held, shown_at = position[event["index"]]
                        _closed(blocks[held], partial, event["index"])
                        if event["index"] in searching:
                            block = blocks[held]
                            block.setdefault("input", {})
                            calls.append(_Call(upstream_id=str(block.get("id")), caller_id=searching[event["index"]], query=block["input"].get("query")))
                        yield {**event, "index": shown_at}
                    elif kind == "message_delta":
                        delta, reported = _object(event.get("delta")), _object(event.get("usage"))
                        leg.stop, leg.stop_sequence = str(delta.get("stop_reason") or "end_turn"), delta.get("stop_sequence")
                        counts.update({name: _number(reported[name]) for name in _COUNTS if name in reported})
                    elif kind == "ping":
                        yield event
                    elif kind == "error":
                        self.failed = True
                        yield event
                        break
                    elif kind == "message_stop":
                        break
        finally:
            close = getattr(stream, "aclose", None)
            if close is not None:
                await close()
        for name, value in counts.items():
            self.counts[name] += value
        # An empty text block is what a model leaves before a tool call; no service takes it back.
        blocks[:] = [block for block in blocks if not (block.get("type") == "text" and not block.get("text"))]

    async def _outcome(self, query: Any) -> list[Hit] | str:
        """What one search call of the model comes to: results, or the code of why there are none."""
        self.asked += 1
        if not isinstance(query, str) or not query.strip():
            return INVALID_INPUT
        query = query.strip()
        if len(query) > _MAX_QUERY_LENGTH:
            return QUERY_TOO_LONG
        if query in self._done:
            # The same question again in one turn has the same answer.
            return self._done[query]
        if self.searches >= self.tool.max_uses:
            return MAX_USES_EXCEEDED
        try:
            outcome: list[Hit] | str = _allowed(await self.search(query), self.tool)
            self.searches += 1
        except SearchFailed as error:
            outcome = error.code
        self._done[query] = outcome
        return outcome


@dataclass(slots=True)
class _Leg:
    """How one upstream answer of a turn ended."""

    stop: str | None = None
    stop_sequence: Any = None
    caller_tools: bool = False


def _host_in(url: str, domains: tuple[str, ...]) -> bool:
    host = (urlsplit(url).hostname or "").lower()
    return any(host == domain or host.endswith("." + domain) for domain in domains)


def _allowed(hits: list[Hit], tool: SearchTool) -> list[Hit]:
    """The results the caller's tool lets through; a search service may not have honoured the domain lists itself."""
    if tool.allowed_domains:
        hits = [hit for hit in hits if _host_in(hit.url, tool.allowed_domains)]
    return [hit for hit in hits if not _host_in(hit.url, tool.blocked_domains)]


# --- the search itself ------------------------------------------------------------------------------------------------

_litellm: Any = None


def _load() -> Any:
    global _litellm
    if _litellm is None:
        import litellm

        litellm.suppress_debug_info = True
        _litellm = litellm
    return _litellm


def _status_of(error: Exception) -> int | None:
    status = getattr(error, "status_code", None)
    return status if type(status) is int else None


async def search(settings: SearchSettings, query: str, tool: SearchTool) -> list[Hit]:
    """One query at the owner's search service, through LiteLLM's search API."""
    litellm = _litellm or await asyncio.to_thread(_load)
    options: dict[str, Any] = {"max_results": settings.max_results, "timeout": _SEARCH_TIMEOUT_SECONDS}
    if settings.api_key:
        options["api_key"] = settings.api_key
    if settings.api_base:
        options["api_base"] = settings.api_base
    if tool.allowed_domains:
        options["search_domain_filter"] = list(tool.allowed_domains)
    if tool.country:
        options["country"] = tool.country
    try:
        async with asyncio.timeout(_SEARCH_TIMEOUT_SECONDS + 5):
            answer = await litellm.asearch(query=query, search_provider=settings.provider, **options)
    except Exception as error:
        # LiteLLM raises its own and the transport's exceptions alike; none of them may end the caller's turn.
        logger.warning("model gateway: web search at %s failed: %s", settings.provider, type(error).__name__)
        status = _status_of(error)
        detail = " ".join(f"{type(error).__name__}{f' ({status})' if status else ''}: {error}".split())[:300]
        if settings.api_key:
            # Some services are sent the key in the address, and an error may quote it.
            detail = detail.replace(settings.api_key, "***")
        raise SearchFailed(TOO_MANY_REQUESTS if status == 429 else UNAVAILABLE, detail) from None
    hits = []
    for result in getattr(answer, "results", None) or []:
        url = getattr(result, "url", None)
        if isinstance(url, str) and url:
            date = getattr(result, "date", None) or getattr(result, "last_updated", None)
            hits.append(
                Hit(
                    title=str(getattr(result, "title", "") or ""),
                    url=url,
                    snippet=str(getattr(result, "snippet", "") or "")[:_MAX_SNIPPET_LENGTH],
                    date=date if isinstance(date, str) and date else None,
                )
            )
    return hits[: settings.max_results]
