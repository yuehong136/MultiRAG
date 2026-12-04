"""A chat completion as the Responses API's response object and event stream.

The bridge of ``responses_bridge`` sends a Responses request to a service that
only takes chat completions; this module turns what comes back into what the
caller asked for. The events and their order follow the Open Responses
specification (https://www.openresponses.org) and what OpenAI's own API sends:

    response.created, response.in_progress
    response.output_item.added            one per output item, ``output_index`` counting up from 0
      response.reasoning_summary_part.added / response.reasoning_summary_text.delta / .done / ..._part.done
      response.content_part.added / response.output_text.delta / .done / response.content_part.done
      response.function_call_arguments.delta / .done
    response.output_item.done
    response.completed | response.incomplete | response.failed

LiteLLM ships the same translation (``litellm/responses/litellm_completion_transformation``).
Its stream side reads LiteLLM's own chunk objects from LiteLLM's own stream
wrapper and rebuilds the answer with ``stream_chunk_builder``, where the relay
holds the upstream's bytes; and its complete answer writes a model's reasoning
as an ``output_text`` part of the reasoning item, which neither the
specification nor Codex reads. So the answer is built here, by one state
machine for both forms: a complete chat completion is fed to it as a single
chunk, and a streamed and an unstreamed answer cannot differ in shape.

What a chat completion says and how it is told here:

- ``reasoning_content`` (or ``reasoning``) is a ``reasoning`` item whose text is its ``summary``. Codex shows
  the summary and sends it back with the next request, which is how the reasoning returns to services that
  want it replayed; the raw ``reasoning_text`` content it neither shows by default nor sends back.
- ``content`` is a ``message`` item with one ``output_text`` part; ``refusal`` one with a ``refusal`` part.
- Each tool call is a ``function_call`` item. Calls stay open until the turn ends, so the arguments of
  parallel calls may arrive interleaved. A name the bridge built from a namespace is split again; a call of a
  custom tool comes back as ``custom_tool_call`` with the tool's free-form input.
- ``finish_reason`` ``length`` and ``content_filter`` end the response as ``incomplete``, anything else as
  ``completed``. A stream that ends without one, and without ``[DONE]``, has ``failed``.
"""

import copy
import json
import time
import uuid
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any

from api.model_gateway import open_responses

# What the specification gives as reasons for an incomplete response.
_INCOMPLETE = {"length": "max_output_tokens", "content_filter": "content_filter"}
CUT_SHORT = "The model service ended its answer before the model had finished."


def sse(event: Mapping[str, Any]) -> bytes:
    return f"event: {event['type']}\ndata: {json.dumps(event, ensure_ascii=False)}\n\n".encode()


def _number(value: object) -> int:
    return value if type(value) is int and value > 0 else 0


def usage_fields(usage: object) -> dict[str, Any] | None:
    """A chat completion's usage in the Responses API's names; ``None`` when the service reported none.

    Cached input is part of the input in both. DeepSeek reports it as ``prompt_cache_hit_tokens``.
    """
    if not isinstance(usage, dict):
        return None
    sent, received = _number(usage.get("prompt_tokens")), _number(usage.get("completion_tokens"))
    if not sent and not received and not _number(usage.get("total_tokens")):
        return None
    prompt_details, completion_details = usage.get("prompt_tokens_details"), usage.get("completion_tokens_details")
    cached = _number(prompt_details.get("cached_tokens")) if isinstance(prompt_details, dict) else 0
    return {
        "input_tokens": sent,
        "input_tokens_details": {"cached_tokens": cached or _number(usage.get("prompt_cache_hit_tokens"))},
        "output_tokens": received,
        "output_tokens_details": {"reasoning_tokens": _number(completion_details.get("reasoning_tokens")) if isinstance(completion_details, dict) else 0},
        "total_tokens": _number(usage.get("total_tokens")) or sent + received,
    }


@dataclass(frozen=True, slots=True)
class ToolNames:
    """How the function names a chat completion calls map back to the tools the caller declared."""

    # The chat name of a namespace's member: its namespace and its own name.
    namespaced: Mapping[str, tuple[str, str]] = field(default_factory=dict)
    # Custom tools, offered to the model as functions that take the free-form input as ``content``.
    custom: frozenset[str] = frozenset()


def _custom_input(arguments: str) -> str:
    """The free-form input of a custom tool call the model made through the function that stands for the tool."""
    try:
        packed = json.loads(arguments)
    except ValueError:
        return arguments
    content = packed.get("content") if isinstance(packed, dict) else None
    return content if isinstance(content, str) else arguments


@dataclass(slots=True)
class _Part:
    """The reasoning or message item being written."""

    kind: str  # "reasoning", "text" or "refusal"
    index: int
    item_id: str
    text: str = ""


@dataclass(slots=True)
class _Call:
    index: int
    item_id: str
    call_id: str
    name: str
    namespace: str | None
    custom: bool
    arguments: str = ""
    closed: bool = False


class ResponseStream:
    """The state of one bridged answer: the items written so far and what the final event must say."""

    def __init__(self, request: Mapping[str, Any], names: ToolNames | None = None) -> None:
        # The caller's request with the tools the model was offered; the response object repeats it (see ``open_responses``).
        self._request = request
        self._names = names or ToolNames()
        self._id = f"resp_{uuid.uuid4().hex}"
        self._created_at = int(time.time())
        self._sequence = 0
        self._started = False
        # Set once the stream has said how the response ended; nothing follows it.
        self.result: dict[str, Any] | None = None
        # Output items by ``output_index``; ``None`` while an item is still being written.
        self._items: list[dict[str, Any] | None] = []
        self._part: _Part | None = None
        # Tool calls by the upstream's index, and the id each was announced with for services that send no index.
        self._calls: dict[int, _Call] = {}
        self._call_ids: dict[int, str] = {}
        self._finish_reason: str | None = None
        self._usage: dict[str, Any] | None = None
        # The service ended the stream itself, with ``[DONE]``.
        self.done = False

    # -- events -------------------------------------------------------------------------------------------------------

    def _event(self, kind: str, **fields: Any) -> dict[str, Any]:
        event = {"type": kind, "sequence_number": self._sequence, **fields}
        self._sequence += 1
        return event

    def _response(self, status: str, *, output: bool = True, error: dict[str, Any] | None = None, incomplete: dict[str, Any] | None = None) -> dict[str, Any]:
        response: dict[str, Any] = {
            "id": self._id,
            "object": "response",
            "created_at": self._created_at,
            "completed_at": int(time.time()) if status == "completed" else None,
            "status": status,
            "incomplete_details": incomplete,
            # The caller asked for its own name for the model.
            "model": self._request.get("model"),
            "output": [copy.deepcopy(item) for item in self._items if item is not None] if output else [],
            "error": error,
            "usage": self._usage if output else None,
            # Nothing is kept here: the next request has to bring the conversation with it.
            "store": False,
        }
        open_responses.complete(response, self._request)
        return response

    def start(self) -> Iterator[dict[str, Any]]:
        if self._started:
            return
        self._started = True
        yield self._event("response.created", response=self._response("in_progress", output=False))
        yield self._event("response.in_progress", response=self._response("in_progress", output=False))

    def _open(self, kind: str) -> Iterator[dict[str, Any]]:
        """Begin the item for ``kind`` of text unless it is the one being written."""
        if self._part is not None and self._part.kind == kind:
            return
        yield from self._close_part("completed")
        index = len(self._items)
        self._items.append(None)
        if kind == "reasoning":
            part = self._part = _Part(kind, index, f"rs_{uuid.uuid4().hex}")
            yield self._event("response.output_item.added", output_index=index, item={"id": part.item_id, "type": "reasoning", "summary": []})
            yield self._event("response.reasoning_summary_part.added", item_id=part.item_id, output_index=index, summary_index=0, part={"type": "summary_text", "text": ""})
            return
        part = self._part = _Part(kind, index, f"msg_{uuid.uuid4().hex}")
        yield self._event("response.output_item.added", output_index=index, item={"id": part.item_id, "type": "message", "status": "in_progress", "role": "assistant", "content": []})
        yield self._event("response.content_part.added", item_id=part.item_id, output_index=index, content_index=0, part=self._content(part, ""))

    @staticmethod
    def _content(part: _Part, text: str) -> dict[str, Any]:
        if part.kind == "refusal":
            return {"type": "refusal", "refusal": text}
        return {"type": "output_text", "text": text, "annotations": [], "logprobs": []}

    def _close_part(self, status: str) -> Iterator[dict[str, Any]]:
        part, self._part = self._part, None
        if part is None:
            return
        where: dict[str, Any] = {"item_id": part.item_id, "output_index": part.index}
        if part.kind == "reasoning":
            summary = {"type": "summary_text", "text": part.text}
            item: dict[str, Any] = {"id": part.item_id, "type": "reasoning", "summary": [summary]}
            yield self._event("response.reasoning_summary_text.done", **where, summary_index=0, text=part.text)
            yield self._event("response.reasoning_summary_part.done", **where, summary_index=0, part=summary)
        else:
            content = self._content(part, part.text)
            item = {"id": part.item_id, "type": "message", "status": status, "role": "assistant", "content": [content]}
            if part.kind == "refusal":
                yield self._event("response.refusal.done", **where, content_index=0, refusal=part.text)
            else:
                yield self._event("response.output_text.done", **where, content_index=0, text=part.text, logprobs=[])
            yield self._event("response.content_part.done", **where, content_index=0, part=content)
        self._items[part.index] = item
        yield self._event("response.output_item.done", output_index=part.index, item=item)

    def _write(self, kind: str, text: str) -> Iterator[dict[str, Any]]:
        yield from self._open(kind)
        part = self._part
        assert part is not None
        part.text += text
        where: dict[str, Any] = {"item_id": part.item_id, "output_index": part.index}
        if kind == "reasoning":
            yield self._event("response.reasoning_summary_text.delta", **where, summary_index=0, delta=text)
        elif kind == "refusal":
            yield self._event("response.refusal.delta", **where, content_index=0, delta=text)
        else:
            yield self._event("response.output_text.delta", **where, content_index=0, delta=text, logprobs=[])

    # -- tool calls ---------------------------------------------------------------------------------------------------

    def _call_item(self, call: _Call, status: str) -> dict[str, Any]:
        if call.custom:
            return {"id": call.item_id, "type": "custom_tool_call", "status": status, "call_id": call.call_id, "name": call.name, "input": _custom_input(call.arguments) if call.closed else ""}
        item = {"id": call.item_id, "type": "function_call", "status": status, "call_id": call.call_id, "name": call.name, "arguments": call.arguments if call.closed else ""}
        return item if call.namespace is None else {**item, "namespace": call.namespace}

    def _call_key(self, index: Any, identifier: Any) -> int:
        """Which tool call a fragment belongs to.

        The upstream's ``index`` says so. Services that leave it out start a
        call with its id and send the rest of its arguments bare, so a new id
        is a new call and a fragment without one continues the latest.
        """
        if type(index) is int:
            return index
        latest = max(self._calls, default=-1)
        if isinstance(identifier, str) and identifier:
            return next((key for key, known in self._call_ids.items() if known == identifier), latest + 1)
        return max(latest, 0)

    def _tool_call(self, fragment: dict[str, Any]) -> Iterator[dict[str, Any]]:
        raw_function, raw_id = fragment.get("function"), fragment.get("id")
        function: dict[str, Any] = raw_function if isinstance(raw_function, dict) else {}
        name, arguments = function.get("name"), function.get("arguments")
        key = self._call_key(fragment.get("index"), raw_id)
        call = self._calls.get(key)
        if call is None:
            if not isinstance(name, str) or not name:
                return
            # The text before a call is complete once the model turns to its tools.
            yield from self._close_part("completed")
            custom = name in self._names.custom
            namespace, own_name = self._names.namespaced.get(name, (None, name))
            call_id = raw_id if isinstance(raw_id, str) and raw_id else f"call_{uuid.uuid4().hex[:24]}"
            call = self._calls[key] = _Call(len(self._items), f"{'ctc' if custom else 'fc'}_{uuid.uuid4().hex}", call_id, own_name, namespace, custom)
            self._call_ids[key] = call_id
            self._items.append(None)
            yield self._event("response.output_item.added", output_index=call.index, item=self._call_item(call, "in_progress"))
        if isinstance(arguments, str) and arguments and not call.closed:
            call.arguments += arguments
            if not call.custom:
                yield self._event("response.function_call_arguments.delta", item_id=call.item_id, output_index=call.index, delta=arguments)

    def _close_calls(self, status: str) -> Iterator[dict[str, Any]]:
        for call in sorted(self._calls.values(), key=lambda known: known.index):
            if call.closed:
                continue
            call.closed = True
            where: dict[str, Any] = {"item_id": call.item_id, "output_index": call.index}
            if call.custom:
                # The input arrives packed in the JSON arguments of the function that stands for the tool, so it is told whole.
                written = _custom_input(call.arguments)
                if written:
                    yield self._event("response.custom_tool_call_input.delta", **where, delta=written)
                yield self._event("response.custom_tool_call_input.done", **where, input=written)
            else:
                if not call.arguments:
                    # Some services send nothing for a call without arguments; a client parses what it gets as JSON.
                    call.arguments = "{}"
                    yield self._event("response.function_call_arguments.delta", **where, delta=call.arguments)
                yield self._event("response.function_call_arguments.done", **where, arguments=call.arguments)
            item = self._items[call.index] = self._call_item(call, status)
            yield self._event("response.output_item.done", output_index=call.index, item=item)

    # -- the chat completion ------------------------------------------------------------------------------------------

    def feed(self, chunk: Mapping[str, Any]) -> Iterator[dict[str, Any]]:
        """The events one chat-completion chunk stands for."""
        yield from self.start()
        if self.result is not None:
            return
        usage = usage_fields(chunk.get("usage"))
        if usage is not None:
            self._usage = usage
        choices = chunk.get("choices")
        choice: dict[str, Any] = choices[0] if isinstance(choices, list) and choices and isinstance(choices[0], dict) else {}
        raw_delta = choice.get("delta")
        delta: dict[str, Any] = raw_delta if isinstance(raw_delta, dict) else {}

        reasoning = delta.get("reasoning_content") or delta.get("reasoning")
        if isinstance(reasoning, str) and reasoning:
            yield from self._write("reasoning", reasoning)
        text = delta.get("content")
        if isinstance(text, str) and text:
            yield from self._write("text", text)
        refusal = delta.get("refusal")
        if isinstance(refusal, str) and refusal:
            yield from self._write("refusal", refusal)
        calls = delta.get("tool_calls")
        for fragment in calls if isinstance(calls, list) else []:
            if isinstance(fragment, dict):
                yield from self._tool_call(fragment)

        finish = choice.get("finish_reason")
        if finish is not None and self._finish_reason is None:
            self._finish_reason = str(finish)
            # What was being written when the service cut the answer off is not complete.
            status = "incomplete" if self._finish_reason in _INCOMPLETE else "completed"
            yield from self._close_part(status)
            yield from self._close_calls(status)

    def finish(self) -> Iterator[dict[str, Any]]:
        """The end of the answer, once the upstream has nothing more to say (its usage comes after its finish reason)."""
        yield from self.start()
        if self.result is not None:
            return
        if self._finish_reason is None and not self.done:
            yield from self.fail(CUT_SHORT)
            return
        reason = _INCOMPLETE.get(self._finish_reason or "")
        status = "incomplete" if reason else "completed"
        yield from self._close_part(status)
        yield from self._close_calls(status)
        self.result = self._response(status, incomplete={"reason": reason} if reason else None)
        yield self._event(f"response.{status}", response=self.result)

    def fail(self, message: str) -> Iterator[dict[str, Any]]:
        """End a response whose stream broke. What was finished of it stays in its output."""
        yield from self.start()
        if self.result is not None:
            return
        self._part = None
        self.result = self._response("failed", error={"code": "server_error", "message": message})
        yield self._event("response.failed", response=self.result)


def _text_of(content: object) -> str:
    """A complete message's text; some services write it as parts."""
    if isinstance(content, str):
        return content
    return "".join(part["text"] for part in content if isinstance(part, dict) and isinstance(part.get("text"), str)) if isinstance(content, list) else ""


def response_object(completion: object, request: Mapping[str, Any], names: ToolNames | None = None) -> dict[str, Any]:
    """A complete chat completion as a response object. Raises ``ValueError`` when it is not a chat completion."""
    choices = completion.get("choices") if isinstance(completion, dict) else None
    choice = choices[0] if isinstance(choices, list) and choices else None
    message = choice.get("message") if isinstance(choice, dict) else None
    if not isinstance(completion, dict) or not isinstance(choice, dict) or not isinstance(message, dict):
        raise ValueError("the upstream response is not a chat completion")
    calls = message.get("tool_calls")
    delta = {
        "reasoning_content": message.get("reasoning_content") or message.get("reasoning"),
        "content": _text_of(message.get("content")),
        "refusal": message.get("refusal"),
        # Every call of a complete message is whole: its place in the list tells the calls apart.
        "tool_calls": [{**call, "index": index} for index, call in enumerate(calls) if isinstance(call, dict)] if isinstance(calls, list) else None,
    }
    state = ResponseStream(request, names)
    events = [*state.feed({"choices": [{"delta": delta, "finish_reason": choice.get("finish_reason") or "stop"}], "usage": completion.get("usage")}), *state.finish()]
    assert events and state.result is not None
    return state.result
