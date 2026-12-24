"""Token usage read from upstream responses without re-serialising them."""

import json
import math
import re
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from api.model_gateway.hosted_images import HostedImages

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
    # The image tokens an image model read and made, which it prices apart from text; part of ``prompt_tokens`` and of
    # ``completion_tokens``.
    input_image_tokens: int | None = None
    output_image_tokens: int | None = None
    # What a model priced by the image is charged for: the images it was given, the images it made, and the pixels
    # of each made image whose size the answer says.
    input_images: int | None = None
    generated_images: int | None = None
    image_pixels: tuple[int, ...] = ()
    # The audio tokens a transcription read, which are priced apart from the text of its prompt; part of ``prompt_tokens``.
    input_audio_tokens: int | None = None
    # The audio a transcription was charged for, when its service counts time and not tokens.
    audio_seconds: Decimal | None = None
    # The audio tokens of a text read aloud, which are priced apart from text; part of ``completion_tokens``.
    output_audio_tokens: int | None = None
    # The length of the text a speech model was given, which is what most services charge for.
    characters: int | None = None
    # A hosted tool's price is additional to the base model's price.
    hosted_image_cost: Decimal | None = None
    layer_decomposition: bool = False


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
    except (ValueError, UnicodeDecodeError, RecursionError):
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
            forwarded += self._spill()
        return bytes(forwarded)

    def _spill(self) -> bytes:
        chunk = bytes(self._buffer)
        self._buffer.clear()
        return chunk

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


def responses_usage_from_payload(payload: Any, images: HostedImages | None = None) -> Usage:
    """The usage of an OpenAI Responses answer: ``input_tokens`` and ``output_tokens``, cached input counted inside the input.

    A service that has the web search tool runs it for the model; each search is a ``web_search_call`` item of the answer.
    """
    payload = payload if isinstance(payload, dict) else {}
    image = (images or HostedImages()).report(payload)
    usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
    prompt, completion, total = _count(usage.get("input_tokens")), _count(usage.get("output_tokens")), _count(usage.get("total_tokens"))
    reported = any(value is not None for value in (prompt, completion, total))
    if not reported and not image:
        return UNAVAILABLE
    details: dict[str, Any] = {name: value for name, value in usage.items() if name.endswith("_details") and isinstance(value, dict)}
    cached = _count(details.get("input_tokens_details", {}).get("cached_tokens"))
    output = payload.get("output")
    searches = sum(1 for item in output if isinstance(item, dict) and item.get("type") == "web_search_call") if isinstance(output, list) else 0
    if searches:
        details[WEB_SEARCHES], details[WEB_SEARCHES_BY] = searches, BY_SERVICE
    if image:
        details["image_generation"] = image
        details["generated_images"] = image["generated_images"]
    return Usage(
        prompt_tokens=prompt,
        completion_tokens=completion,
        total_tokens=total,
        details=details or None,
        source="reported" if reported else "unavailable",
        cache_read_tokens=cached,
        generated_images=image["generated_images"] if image else None,
        hosted_image_cost=Decimal(image["cost_usd"]) if image and image["cost_usd"] is not None else None,
    )


# The events that end a Responses stream; each carries the final response object.
_RESPONSES_FINAL = frozenset({"response.completed", "response.incomplete", "response.failed"})


def _with_payload(event: bytes, payload: dict[str, Any]) -> bytes:
    """``event`` carrying ``payload`` as its data; its other fields (``event:``, ``id:``) stay as they came."""
    kept = [line for line in event.splitlines() if line and not line.startswith(b"data:")]
    return b"\n".join([*kept, b"data: " + json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")]) + b"\n\n"


class _LargeEvent:
    """Keep a bounded shadow of a large SSE event, eliding long JSON strings.

    Replacing the whole string (including any split escape) avoids assuming where
    result, tool_usage or even type appear in the object. The caller gets the wire
    bytes unchanged. A stream of unbounded non-string metadata is not parsed.
    """

    _special = re.compile(rb'["\\\r\n]')

    def __init__(self) -> None:
        self.summary = bytearray()
        self._start: int | None = None
        self._escaped = False
        self._large = False

    def add(self, data: bytes) -> None:
        pos = 0
        for match in self._special.finditer(data):
            if len(self.summary) > _MAX_EVENT_BYTES:
                return
            end = match.start()
            if end > pos:
                self._append(data[pos:end])
                self._escaped = False
            char = match[0]
            if char == b'"' and not self._escaped:
                self.summary += char
                self._start = len(self.summary) if self._start is None else None
                self._large = False
            else:
                self._append(char)
            self._escaped = char == b"\\" and not self._escaped
            pos = end + 1
        if pos < len(data):
            self._append(data[pos:])
            self._escaped = False

    def _append(self, data: bytes) -> None:
        if self._large or len(self.summary) > _MAX_EVENT_BYTES:
            return
        if self._start is not None and len(self.summary) + len(data) - self._start > 4096:
            self.summary[self._start :] = b"..."
            self._large = True
        else:
            self.summary.extend(data[: _MAX_EVENT_BYTES + 1])


class ResponsesUsageTap(SSEUsageTap):
    """Pass a Responses event stream through while reading its usage, which is on the event that ends it.

    There is no ``[DONE]`` sentinel: the stream ends with ``response.completed``,
    ``response.incomplete`` or ``response.failed``.

    ``complete`` fills in the response object that the events about the response as a whole carry (see
    ``open_responses``). An event it adds nothing to, and every other event, goes on byte for byte.
    """

    def __init__(self, complete: Callable[[dict[str, Any]], bool] | None = None, images: HostedImages | None = None) -> None:
        super().__init__(hide_usage_only_chunk=False)
        self._complete = complete
        self._images = images or HostedImages()
        self._large: _LargeEvent | None = None

    def _spill(self) -> bytes:
        # Keep enough trailing bytes to recognise a split CRLF CRLF.
        chunk = bytes(self._buffer[:-3])
        del self._buffer[:-3]
        if self._large is None:
            self._large = _LargeEvent()
        self._large.add(chunk)
        return chunk

    def _forward(self, event: bytes) -> bytes:
        if self._large is not None or len(event) > _MAX_EVENT_BYTES:
            large = self._large or _LargeEvent()
            self._large = None
            large.add(event)
            if len(large.summary) <= _MAX_EVENT_BYTES:
                self._observe(bytes(large.summary), complete=False)
            return event
        return self._observe(event, complete=True)

    def _observe(self, event: bytes, *, complete: bool) -> bytes:
        if b"response." not in event:
            return event
        payload = _event_payload(event)
        if not isinstance(payload, dict):
            return event
        response = payload.get("response")
        if payload.get("type") == "response.output_item.done" and not self.finished:
            self._images.see(payload.get("item"), payload.get("output_index"))
            # A disconnect may leave this as the only evidence of image output.
            self.usage = responses_usage_from_payload({}, self._images)
        if payload.get("type") in _RESPONSES_FINAL and not self.finished:
            # The stream is over with this event, whatever it carries.
            self.finished = True
            self.usage = responses_usage_from_payload(response, self._images)
        if complete and self._complete is not None and isinstance(response, dict) and self._complete(response):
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


# Under this name in a call's usage details: the images an image generation call returned. It is the name of the
# count in Volcengine Ark's usage; OpenAI's answer lists its images without counting them.
GENERATED_IMAGES = "generated_images"
# Next to it, as Ark names them: the images a call was given to work from, and the size of each image it made.
INPUT_IMAGES = "input_images"
IMAGE_SIZES = "image_sizes"
# What an answer says its images are; kept next to the count.
_IMAGE_FACTS = ("size", "quality", "output_format")
_OUTPUT_KINDS = ("text_tokens", "image_tokens")
_SIZE = re.compile(r"([1-9]\d{0,5})x([1-9]\d{0,5})")


def image_usage_from_payload(payload: Any, *, images: int | None = None) -> Usage:
    """The usage of an image generation answer, or of the event that completes a streamed one.

    OpenAI reports ``input_tokens`` and ``output_tokens``, each split into text and image tokens; Volcengine Ark
    reports ``generated_images`` and ``input_images`` with ``output_tokens``, and says the size of each image next
    to the image. The images are counted from the usage when it counts them, else they are ``images`` when the
    caller counted, else the length of ``data``. An answer with images and no token counts keeps the image count
    and stays ``unavailable``: its tokens are unknown, not zero.
    """
    if not isinstance(payload, dict):
        return UNAVAILABLE
    reported = payload.get("usage")
    usage: dict[str, Any] = reported if isinstance(reported, dict) else {}
    data = payload.get("data")
    count = _count(usage.get(GENERATED_IMAGES))
    if count is None:
        count = images if images is not None else len(data) if isinstance(data, list) else None
    details: dict[str, Any] = {name: value for name, value in usage.items() if name.endswith("_details") and isinstance(value, dict)}
    if count:
        details[GENERATED_IMAGES] = count
    given = _count(usage.get(INPUT_IMAGES))
    if given:
        details[INPUT_IMAGES] = given
    sizes = [item["size"] for item in data if isinstance(item, dict) and isinstance(item.get("size"), str) and _SIZE.fullmatch(item["size"])] if isinstance(data, list) else []
    if sizes:
        details[IMAGE_SIZES] = sizes
    pixels = tuple(int(width) * int(height) for width, height in (size.split("x") for size in sizes))
    # Like LiteLLM, apply the layer price to the entire stack only on evidence of a split.
    layers = isinstance(data, list) and any(isinstance(item, dict) and type(item.get("z_index")) is int and item["z_index"] > 0 for item in data)
    details.update({name: payload[name] for name in _IMAGE_FACTS if isinstance(payload.get(name), str)})
    prompt, completion, total = _count(usage.get("input_tokens")), _count(usage.get("output_tokens")), _count(usage.get("total_tokens"))
    if prompt is None and completion is None and total is None:
        return Usage(details=details, input_images=given, generated_images=count, image_pixels=pixels, layer_decomposition=layers) if details else UNAVAILABLE
    made = details.get("output_tokens_details", {})
    # As LiteLLM prices it: output the service does not split into kinds is image output when images came back.
    output_image = _count(made.get("image_tokens")) if any(kind in made for kind in _OUTPUT_KINDS) else completion if count else None
    return Usage(
        prompt_tokens=prompt,
        completion_tokens=completion,
        total_tokens=total,
        details=details or None,
        source="reported",
        input_image_tokens=_count(details.get("input_tokens_details", {}).get("image_tokens")),
        output_image_tokens=output_image,
        input_images=given,
        generated_images=count,
        image_pixels=pixels,
        layer_decomposition=layers,
    )


_SUMMED = (int, float, Decimal)


def _added(first: Any, second: Any) -> Any:
    """Two usages' values as one: counts add up, objects are added key by key, anything else is the later one."""
    if isinstance(first, dict) and isinstance(second, dict):
        return {name: _added(first.get(name), second.get(name)) for name in {**first, **second}}
    if type(first) in _SUMMED and type(second) in _SUMMED:
        return first + second
    return first if second is None else second


# Under this name in a call's usage details: how much audio a transcription was charged for.
AUDIO_SECONDS = "audio_seconds"
# Next to it, what the request says of its recording: the size of the file.
AUDIO_BYTES = "audio_bytes"


def _seconds(value: Any) -> Decimal | None:
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value) or value < 0:
        return None
    return Decimal(str(value))


def as_number(seconds: Decimal) -> int | float:
    """Seconds as JSON writes them: ``8``, not ``8.0``."""
    return int(seconds) if seconds == seconds.to_integral_value() else float(seconds)


def transcription_usage_from_payload(payload: Any) -> Usage:
    """The usage of a transcription: of a whole answer, of the event that ends a streamed one, or of a turn of a live session.

    OpenAI counts either tokens (``{"type": "tokens", "input_tokens", ...}``, the audio among them in
    ``input_token_details``) or time (``{"type": "duration", "seconds"}``). Services that report no usage may still say
    how long the recording was, as ``duration`` in a ``verbose_json`` answer; vLLM counts tokens under the names of a
    chat completion.
    """
    if not isinstance(payload, dict):
        return UNAVAILABLE
    reported = payload.get("usage")
    usage: dict[str, Any] = reported if isinstance(reported, dict) else {}
    seconds = _seconds(usage.get("seconds"))
    if seconds is None:
        seconds = _seconds(payload.get("duration"))
    prompt, completion, total = _count(usage.get("input_tokens")), _count(usage.get("output_tokens")), _count(usage.get("total_tokens"))
    if prompt is None and completion is None:
        prompt, completion = _count(usage.get("prompt_tokens")), _count(usage.get("completion_tokens"))
    if seconds is None and prompt is None and completion is None and total is None:
        return UNAVAILABLE
    details: dict[str, Any] = {name: value for name, value in usage.items() if name.endswith("_details") and isinstance(value, dict)}
    if seconds is not None:
        details[AUDIO_SECONDS] = as_number(seconds)
    return Usage(
        prompt_tokens=prompt,
        completion_tokens=completion,
        total_tokens=total,
        details=details or None,
        source="reported",
        input_audio_tokens=_count(details.get("input_token_details", {}).get("audio_tokens")),
        audio_seconds=seconds,
    )


def transcriptions_together(first: Usage, second: Usage) -> Usage:
    """The usage of two turns of one live session."""
    if first is UNAVAILABLE:
        return second
    if second is UNAVAILABLE:
        return first
    return Usage(
        prompt_tokens=_added(first.prompt_tokens, second.prompt_tokens),
        completion_tokens=_added(first.completion_tokens, second.completion_tokens),
        total_tokens=_added(first.total_tokens, second.total_tokens),
        details=_added(first.details, second.details),
        source="reported",
        input_audio_tokens=_added(first.input_audio_tokens, second.input_audio_tokens),
        audio_seconds=_added(first.audio_seconds, second.audio_seconds),
    )


# Under these names in a call's usage details: the length of the text that was to be read aloud, and that what was
# spoken is not that text, which only a model that speaks in a session says (see ``speech``).
INPUT_CHARACTERS = "input_characters"
VERBATIM = "verbatim"


def speech_usage(reported: Any, *, characters: int | None = None, facts: dict[str, Any] | None = None) -> Usage:
    """The usage of a text read aloud, from the ``usage`` object of its service.

    OpenAI counts tokens as ``input_tokens`` and ``output_tokens``: on ``speech.audio.done`` without saying what they
    are, which is sound, and in a session split into text and audio. Sound that comes without events comes without
    usage; what is known then is how much text there was. ``facts`` go into the details as they are.
    """
    usage: dict[str, Any] = reported if isinstance(reported, dict) else {}
    details: dict[str, Any] = {name: value for name, value in usage.items() if name.endswith("_details") and isinstance(value, dict)}
    details.update(facts or {})
    prompt, completion, total = _count(usage.get("input_tokens")), _count(usage.get("output_tokens")), _count(usage.get("total_tokens"))
    if prompt is None and completion is None:
        prompt, completion = _count(usage.get("prompt_tokens")), _count(usage.get("completion_tokens"))
    if prompt is None and completion is None and total is None:
        return Usage(details=details or None, characters=characters)
    spoken = _count(details.get("output_token_details", {}).get("audio_tokens"))
    return Usage(
        prompt_tokens=prompt,
        completion_tokens=completion,
        total_tokens=total,
        details=details or None,
        source="reported",
        cache_read_tokens=_count(details.get("input_token_details", {}).get("cached_tokens")),
        output_audio_tokens=spoken if spoken is not None else completion,
        characters=characters,
    )


class SpeechUsageTap(SSEUsageTap):
    """Pass speech through untouched while reading its usage, which only a stream of events carries.

    The events are OpenAI's: ``speech.audio.delta`` with a piece of sound, ``speech.audio.done`` with the usage, and
    ``[DONE]``. Without ``events`` the answer is the sound itself and every chunk goes on as it came.
    """

    def __init__(self, characters: int | None, *, events: bool) -> None:
        super().__init__(hide_usage_only_chunk=False)
        self._characters, self._events = characters, events
        self.usage = Usage(characters=characters)

    def feed(self, chunk: bytes) -> bytes:
        return super().feed(chunk) if self._events else chunk

    def _keep(self, event: bytes) -> bool:
        if _DONE_EVENT.search(event):
            self.finished = True
        elif _USAGE_OBJECT.search(event):
            payload = _event_payload(event)
            usage = speech_usage(payload.get("usage") if isinstance(payload, dict) else None, characters=self._characters)
            if usage.source == "reported":
                self.usage = usage
        return True


class TranscriptionUsageTap(SSEUsageTap):
    """Pass a transcription's event stream through untouched while reading its usage.

    OpenAI puts the usage on ``transcript.text.done`` and ends the stream with ``[DONE]``, which its documentation of
    this endpoint does not mention. The stream is over with ``[DONE]`` or when the service closes it, not with the
    event that carries the usage.
    """

    def __init__(self) -> None:
        super().__init__(hide_usage_only_chunk=False)

    def _keep(self, event: bytes) -> bool:
        if _DONE_EVENT.search(event):
            self.finished = True
        elif _USAGE_OBJECT.search(event):
            usage = transcription_usage_from_payload(_event_payload(event))
            if usage.source == "reported":
                self.usage = usage
        return True


# How much of an image event's start and end is kept to read: its type, and its usage after the image.
_IMAGE_EVENT_EDGE = 8192
_IMAGE_FACT = {name: re.compile(rb'"' + name.encode() + rb'"\s*:\s*"([^"\\]{1,64})"') for name in _IMAGE_FACTS}


class ImageUsageTap(SSEUsageTap):
    """Pass an image generation event stream through as it comes while reading its usage.

    The events are OpenAI's: ``image_generation.partial_image`` for a preview and ``image_generation.completed``
    for a finished image, which carries the usage (``image_edit.*`` on edits). There is no ``[DONE]`` sentinel;
    the stream ends when the service closes it.

    An event holds a whole image, megabytes of it, so nothing is held back until the event ends: every chunk goes
    on at once, and only the start and the end of the event are kept to read its type and its usage.
    """

    def __init__(self) -> None:
        super().__init__(hide_usage_only_chunk=False)
        self._head = bytearray()
        self._tail = bytearray()
        # Line ends that may be the first half of the separator the next chunk completes.
        self._open_end = bytearray()

    def feed(self, chunk: bytes) -> bytes:
        data = bytes(self._open_end) + chunk
        self._open_end.clear()
        start = 0
        while True:
            found = [(index, index + len(separator)) for separator in _EVENT_SEPARATORS if (index := data.find(separator, start)) >= 0]
            if not found:
                break
            end, following = min(found)
            self._take(data[start:end])
            self._read_event()
            start = following
        rest = data[start:]
        held = min(len(rest) - len(rest.rstrip(b"\r\n")), 3)
        self._take(rest[: len(rest) - held])
        self._open_end += rest[len(rest) - held :]
        return chunk

    def flush(self) -> bytes:
        self._take(bytes(self._open_end))
        self._open_end.clear()
        self._read_event()
        return b""

    def _take(self, piece: bytes) -> None:
        room = _IMAGE_EVENT_EDGE - len(self._head)
        if room > 0:
            self._head += piece[:room]
        self._tail += piece
        if len(self._tail) > 2 * _IMAGE_EVENT_EDGE:
            del self._tail[:-_IMAGE_EVENT_EDGE]

    def _read_event(self) -> None:
        head, tail = bytes(self._head), bytes(self._tail[-_IMAGE_EVENT_EDGE:])
        self._head.clear()
        self._tail.clear()
        if b".completed" not in head and b".completed" not in tail:
            return
        payload: dict[str, Any] = {}
        for edge in (tail, head):
            found = _USAGE_OBJECT.search(edge)
            if found is None:
                continue
            try:
                payload["usage"], _ = json.JSONDecoder().raw_decode(edge[found.end() - 1 :].decode("utf-8", "replace"))
            except ValueError:
                continue
            break
        for name, pattern in _IMAGE_FACT.items():
            said = pattern.search(tail) or pattern.search(head)
            if said is not None:
                payload[name] = said.group(1).decode("utf-8", "replace")
        # One finished image per event, unless the usage counts them itself.
        usage = image_usage_from_payload(payload, images=1)
        if self.usage is UNAVAILABLE:
            self.usage = usage
            return
        earlier = self.usage
        self.usage = Usage(
            prompt_tokens=_added(earlier.prompt_tokens, usage.prompt_tokens),
            completion_tokens=_added(earlier.completion_tokens, usage.completion_tokens),
            total_tokens=_added(earlier.total_tokens, usage.total_tokens),
            details=_added(earlier.details, usage.details),
            source="reported" if "reported" in (earlier.source, usage.source) else "unavailable",
            input_image_tokens=_added(earlier.input_image_tokens, usage.input_image_tokens),
            output_image_tokens=_added(earlier.output_image_tokens, usage.output_image_tokens),
            input_images=_added(earlier.input_images, usage.input_images),
            generated_images=_added(earlier.generated_images, usage.generated_images),
            image_pixels=earlier.image_pixels + usage.image_pixels,
            layer_decomposition=earlier.layer_decomposition or usage.layer_decomposition,
        )
