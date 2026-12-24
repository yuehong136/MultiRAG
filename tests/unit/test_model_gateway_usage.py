"""Usage extraction from upstream bodies and SSE streams."""

import functools
import json
from decimal import Decimal
from typing import Any

import pytest

from api.model_gateway.usage import (
    GENERATED_IMAGES,
    IMAGE_SIZES,
    INPUT_IMAGES,
    UNAVAILABLE,
    ImageUsageTap,
    SSEUsageTap,
    TranscriptionUsageTap,
    image_usage_from_payload,
    transcription_usage_from_payload,
    transcriptions_together,
    usage_from_payload,
)

_DELTA = b'data: {"id":"c1","choices":[{"index":0,"delta":{"content":"hi"}}],"usage":null}\n\n'
_USAGE_ONLY = b'data: {"id":"c1","choices":[],"usage":{"prompt_tokens":3,"completion_tokens":2,"total_tokens":5}}\n\n'
_DONE = b"data: [DONE]\n\n"
_STREAM = _DELTA + _USAGE_ONLY + _DONE


def _run(tap: SSEUsageTap, chunks: list[bytes]) -> bytes:
    return b"".join(tap.feed(chunk) for chunk in chunks) + tap.flush()


def test_reported_usage_is_read_with_its_details():
    usage = usage_from_payload({"usage": {"prompt_tokens": 7, "completion_tokens": 0, "total_tokens": 7, "prompt_tokens_details": {"cached_tokens": 4}}})

    assert (usage.prompt_tokens, usage.completion_tokens, usage.total_tokens) == (7, 0, 7)
    assert usage.details == {"prompt_tokens_details": {"cached_tokens": 4}}
    assert usage.source == "reported"


def test_embedding_usage_leaves_completion_unknown():
    usage = usage_from_payload({"usage": {"prompt_tokens": 9, "total_tokens": 9}})

    assert usage.completion_tokens is None
    assert usage.source == "reported"


@pytest.mark.parametrize("payload", [{}, {"usage": None}, {"usage": "5"}, {"usage": {}}, {"usage": {"prompt_tokens": True, "total_tokens": -1}}, [], None])
def test_missing_or_malformed_usage_is_unavailable_not_zero(payload):
    usage = usage_from_payload(payload)

    assert usage is UNAVAILABLE
    assert usage.total_tokens is None


def test_usage_only_chunk_is_hidden_when_the_gateway_asked_for_it():
    tap = SSEUsageTap(hide_usage_only_chunk=True)

    assert _run(tap, [_STREAM]) == _DELTA + _DONE
    assert tap.usage.total_tokens == 5


def test_usage_only_chunk_is_forwarded_when_the_caller_asked_for_it():
    tap = SSEUsageTap(hide_usage_only_chunk=False)

    assert _run(tap, [_STREAM]) == _STREAM
    assert tap.usage.total_tokens == 5


@pytest.mark.parametrize("size", [1, 7, 64])
def test_events_split_across_chunks_give_the_same_bytes(size):
    tap = SSEUsageTap(hide_usage_only_chunk=True)
    chunks = [_STREAM[index : index + size] for index in range(0, len(_STREAM), size)]

    assert _run(tap, chunks) == _DELTA + _DONE
    assert tap.usage.prompt_tokens == 3


def test_crlf_delimited_events_are_recognised():
    stream = _STREAM.replace(b"\n", b"\r\n")
    tap = SSEUsageTap(hide_usage_only_chunk=True)

    assert _run(tap, [stream]) == (_DELTA + _DONE).replace(b"\n", b"\r\n")
    assert tap.usage.completion_tokens == 2


def test_chunk_with_choices_and_usage_is_never_hidden():
    final = b'data: {"choices":[{"index":0,"delta":{},"finish_reason":"stop"}],"usage":{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2}}\n\n'
    tap = SSEUsageTap(hide_usage_only_chunk=True)

    assert _run(tap, [final + _DONE]) == final + _DONE
    assert tap.usage.total_tokens == 2


def test_stream_without_usage_stays_unavailable():
    tap = SSEUsageTap(hide_usage_only_chunk=True)

    assert _run(tap, [_DELTA + _DONE]) == _DELTA + _DONE
    assert tap.usage is UNAVAILABLE


def test_unterminated_tail_is_flushed():
    tail = b'data: {"choices":[],"usage":{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2}}'
    tap = SSEUsageTap(hide_usage_only_chunk=False)

    assert tap.feed(_DELTA + tail) == _DELTA
    assert tap.flush() == tail
    assert tap.usage.total_tokens == 2


def test_malformed_event_is_forwarded_untouched():
    broken = b'data: {"usage": {not json\n\n'
    tap = SSEUsageTap(hide_usage_only_chunk=True)

    assert _run(tap, [broken + _DONE]) == broken + _DONE
    assert tap.usage is UNAVAILABLE


def test_oversized_event_without_delimiter_does_not_accumulate():
    blob = b"x" * ((1 << 20) + 1)
    tap = SSEUsageTap(hide_usage_only_chunk=True)

    assert tap.feed(blob) == blob
    assert tap.flush() == b""


def test_forwarded_events_remain_valid_json_lines():
    tap = SSEUsageTap(hide_usage_only_chunk=True)

    forwarded = _run(tap, [_STREAM])

    events = [line[6:] for line in forwarded.split(b"\n\n") if line]
    assert json.loads(events[0])["choices"][0]["delta"]["content"] == "hi"
    assert events[1] == b"[DONE]"


def test_tap_reports_when_the_terminating_event_has_passed():
    tap = SSEUsageTap(hide_usage_only_chunk=True)

    tap.feed(_DELTA + _USAGE_ONLY)
    assert tap.finished is False

    tap.feed(_DONE)
    assert tap.finished is True


def test_done_inside_content_is_not_the_terminator():
    quoted = b'data: {"choices":[{"index":0,"delta":{"content":"data: [DONE]"}}],"usage":null}\n\n'
    tap = SSEUsageTap(hide_usage_only_chunk=True)

    assert tap.feed(quoted) == quoted
    assert tap.finished is False


# OpenAI's Images API usage, and the events of its streamed answers.
_IMAGE_USAGE = {
    "input_tokens": 12,
    "input_tokens_details": {"text_tokens": 12, "image_tokens": 0},
    "output_tokens": 272,
    "output_tokens_details": {"image_tokens": 272, "text_tokens": 0},
    "total_tokens": 284,
}
_PARTIAL_IMAGE = b'event: image_generation.partial_image\ndata: {"type":"image_generation.partial_image","partial_image_index":0,"b64_json":"' + b"A" * 4096 + b'"}\n\n'


def _completed_image(usage: dict, *, image_bytes: int = 3 << 20, usage_first: bool = False) -> bytes:
    """A finished image as OpenAI streams it: megabytes of base64 with the usage before or after it."""
    said = b'"size":"1024x1024","quality":"low","output_format":"png","usage":' + json.dumps(usage).encode()
    image = b'"b64_json":"' + b"A" * image_bytes + b'"'
    fields = said + b"," + image if usage_first else image + b"," + said
    return b'event: image_generation.completed\ndata: {"type":"image_generation.completed",' + fields + b"}\n\n"


def test_openai_image_usage_keeps_the_text_and_image_split():
    usage = image_usage_from_payload({"created": 1, "data": [{"b64_json": "aGk="}], "size": "1024x1024", "quality": "low", "output_format": "png", "usage": _IMAGE_USAGE})

    assert (usage.prompt_tokens, usage.completion_tokens, usage.total_tokens, usage.source) == (12, 272, 284, "reported")
    assert (usage.input_image_tokens, usage.output_image_tokens) == (0, 272)
    assert usage.details == {
        "input_tokens_details": {"text_tokens": 12, "image_tokens": 0},
        "output_tokens_details": {"image_tokens": 272, "text_tokens": 0},
        GENERATED_IMAGES: 1,
        "size": "1024x1024",
        "quality": "low",
        "output_format": "png",
    }


def test_volcengine_image_usage_counts_the_images_itself_and_its_output_is_image_output():
    # Ark reports no input tokens and does not split its output; ``data`` may hold fewer images than were billed.
    usage = image_usage_from_payload(
        {"model": "doubao-seedream", "data": [{"url": "https://ark.test/a.png", "size": "2048x2048"}], "usage": {"generated_images": 2, "output_tokens": 32768, "total_tokens": 32768}}
    )

    assert (usage.prompt_tokens, usage.completion_tokens, usage.total_tokens, usage.source) == (None, 32768, 32768, "reported")
    assert usage.output_image_tokens == 32768
    assert usage.details == {GENERATED_IMAGES: 2, IMAGE_SIZES: ["2048x2048"]}
    # What a price per image goes by: the images billed, and the pixels of each whose size is said.
    assert (usage.input_images, usage.generated_images, usage.image_pixels) == (None, 2, (2048 * 2048,))


def _ark_answer(*images: dict, given: int | None = None) -> dict:
    """An answer of Seedream 5.5 as the live service gives it: each image with its facts, the counts in the usage."""
    usage = {"generated_images": len(images), "output_tokens": 4096 * len(images), "total_tokens": 4096 * len(images)}
    if given is not None:
        usage["input_images"] = given
    return {"model": "doubao-seedream-5-5-261028", "created": 1, "data": [{"b64_json": "aGk=", **image} for image in images], "usage": usage}


def test_volcengine_image_usage_says_the_images_given_and_the_size_of_each_image_made():
    made = image_usage_from_payload(_ark_answer({"size": "1024x1024", "background": "opaque"}, given=0))
    edited = image_usage_from_payload(_ark_answer({"size": "2048x1152", "background": "opaque"}, given=2))
    layers = image_usage_from_payload(
        _ark_answer(
            {"size": "2048x2048", "z_index": 0, "background": "opaque"},
            {"size": "612x408", "z_index": 1, "background": "transparent", "bounding_box": {"absolute": [10, 20, 622, 428]}},
            {"size": "300x280", "z_index": 2, "background": "transparent"},
            given=1,
        )
    )

    # An image given is recorded when there is one; a generation was given none.
    assert made.details == {GENERATED_IMAGES: 1, IMAGE_SIZES: ["1024x1024"]}
    assert (made.input_images, made.generated_images, made.image_pixels) == (0, 1, (1048576,))
    assert edited.details == {GENERATED_IMAGES: 1, INPUT_IMAGES: 2, IMAGE_SIZES: ["2048x1152"]}
    assert (edited.input_images, edited.generated_images, edited.image_pixels) == (2, 1, (2359296,))
    # A split into layers answers with the base image and every layer, each of its own size.
    assert layers.details == {GENERATED_IMAGES: 3, INPUT_IMAGES: 1, IMAGE_SIZES: ["2048x2048", "612x408", "300x280"]}
    assert (layers.input_images, layers.generated_images, layers.image_pixels) == (1, 3, (4194304, 249696, 84000))
    assert (layers.completion_tokens, layers.output_image_tokens, layers.source) == (12288, 12288, "reported")
    assert layers.layer_decomposition and not made.layer_decomposition and not edited.layer_decomposition
    for invalid in (0, True, -1, 0.5, "1"):
        assert not image_usage_from_payload(_ark_answer({"z_index": invalid})).layer_decomposition


@pytest.mark.parametrize("size", ["auto", "2K", "1024", "0x1024", "1024x", "1024x1024x3", "-1x5", 1024, None, ["1024x1024"]])
def test_only_a_size_in_pixels_is_read_as_one(size):
    usage = image_usage_from_payload(_ark_answer({"size": size}))

    assert usage.details == {GENERATED_IMAGES: 1}
    assert usage.image_pixels == ()


def test_the_images_of_a_stream_are_counted_together_for_a_price_per_image():
    stream = _completed_image(_IMAGE_USAGE, image_bytes=10) + _completed_image(_IMAGE_USAGE, image_bytes=10)
    tap = ImageUsageTap()
    _run(tap, [stream])

    # OpenAI says the size of a streamed image beside the image, not in ``data``: the count is what a price per image has.
    assert (tap.usage.input_images, tap.usage.generated_images, tap.usage.image_pixels) == (None, 2, ())


def test_images_without_token_counts_are_counted_and_their_tokens_stay_unknown():
    usage = image_usage_from_payload({"created": 1, "data": [{"url": "https://images.test/1.png"}, {"url": "https://images.test/2.png"}]})

    assert (usage.prompt_tokens, usage.completion_tokens, usage.total_tokens, usage.source) == (None, None, None, "unavailable")
    assert usage.details == {GENERATED_IMAGES: 2}
    assert image_usage_from_payload({"error": {"code": "moderation_blocked"}}) is UNAVAILABLE
    assert image_usage_from_payload([]) is UNAVAILABLE


@pytest.mark.parametrize("usage_first", [False, True])
@pytest.mark.parametrize("size", [1, 7, 4096, 65536, 1 << 22])
def test_streamed_image_goes_on_at_once_and_its_usage_is_read_around_the_image(size, usage_first):
    stream = _PARTIAL_IMAGE + _completed_image(_IMAGE_USAGE, image_bytes=200_000, usage_first=usage_first)
    tap = ImageUsageTap()

    forwarded = [tap.feed(stream[index : index + size]) for index in range(0, len(stream), size)]

    # Nothing is held back: an event is a whole image, far more than the chat tap would keep.
    assert forwarded == [stream[index : index + size] for index in range(0, len(stream), size)]
    assert tap.flush() == b""
    assert (tap.usage.prompt_tokens, tap.usage.completion_tokens, tap.usage.output_image_tokens) == (12, 272, 272)
    assert tap.usage.details[GENERATED_IMAGES] == 1
    assert tap.usage.details["size"] == "1024x1024"


def test_streamed_image_of_several_megabytes_is_read_without_being_kept():
    stream = _completed_image(_IMAGE_USAGE)
    tap = ImageUsageTap()

    assert _run(tap, [stream[index : index + 65536] for index in range(0, len(stream), 65536)]) == stream
    assert tap.usage.total_tokens == 284
    assert len(tap._head) + len(tap._tail) == 0


def test_each_finished_image_of_a_stream_adds_to_the_usage():
    stream = _completed_image(_IMAGE_USAGE, image_bytes=10) + _completed_image(_IMAGE_USAGE, image_bytes=10).rstrip(b"\n")
    tap = ImageUsageTap()

    assert _run(tap, [stream]) == stream
    assert (tap.usage.prompt_tokens, tap.usage.completion_tokens, tap.usage.total_tokens, tap.usage.output_image_tokens) == (24, 544, 568, 544)
    assert tap.usage.details[GENERATED_IMAGES] == 2
    assert tap.usage.details["output_tokens_details"] == {"image_tokens": 544, "text_tokens": 0}


def test_image_stream_without_a_finished_image_has_no_usage():
    tap = ImageUsageTap()

    assert _run(tap, [_PARTIAL_IMAGE, b'event: error\ndata: {"type":"error","error":{"code":"moderation_blocked"}}\n\n']).startswith(_PARTIAL_IMAGE)
    assert tap.usage is UNAVAILABLE


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        # gpt-transcribe counts time, the models before it count tokens.
        ({"text": "hi", "usage": {"type": "duration", "seconds": 8}}, (None, None, None, None, Decimal(8), {"audio_seconds": 8})),
        (
            {"text": "hi", "usage": {"type": "tokens", "input_tokens": 14, "input_token_details": {"text_tokens": 4, "audio_tokens": 10}, "output_tokens": 5, "total_tokens": 19}},
            (14, 5, 19, 10, None, {"input_token_details": {"text_tokens": 4, "audio_tokens": 10}}),
        ),
        # A service without usage that says how long the recording was, as whisper's verbose answer does.
        ({"text": "hi", "duration": 7.08, "segments": []}, (None, None, None, None, Decimal("7.08"), {"audio_seconds": 7.08})),
        # vLLM.
        ({"text": "hi", "usage": {"prompt_tokens": 30, "completion_tokens": 5, "total_tokens": 35}}, (30, 5, 35, None, None, None)),
    ],
)
def test_the_usage_of_a_transcription_is_read_in_tokens_or_in_time(answer: dict[str, Any], expected: tuple[Any, ...]):
    usage = transcription_usage_from_payload(answer)

    assert (usage.prompt_tokens, usage.completion_tokens, usage.total_tokens, usage.input_audio_tokens, usage.audio_seconds, usage.details) == expected
    assert usage.source == "reported"


@pytest.mark.parametrize(
    "answer", [None, "hi", {"text": "hi"}, {"usage": None}, {"usage": {"type": "duration", "seconds": True}}, {"usage": {"seconds": -1}}, {"duration": float("nan")}, {"duration": "7.08"}]
)
def test_a_transcription_that_reports_nothing_usable_has_no_usage(answer: Any):
    assert transcription_usage_from_payload(answer) is UNAVAILABLE


def test_the_turns_of_a_live_session_add_up_exactly():
    turns = [transcription_usage_from_payload({"usage": {"type": "duration", "seconds": seconds}}) for seconds in (0.1, 0.2, 3)]
    together = functools.reduce(transcriptions_together, turns, UNAVAILABLE)

    assert (together.audio_seconds, together.details, together.source) == (Decimal("3.3"), {"audio_seconds": 3.3}, "reported")
    assert transcriptions_together(UNAVAILABLE, UNAVAILABLE) is UNAVAILABLE


@pytest.mark.parametrize("size", [1, 7, 4096])
def test_the_usage_of_a_streamed_transcription_is_read_from_its_last_event(size: int):
    stream = (
        b'data: {"type":"transcript.text.delta","delta":"\\"usage\\": 1"}\r\n\r\ndata: {"type":"transcript.text.done","text":"hi","usage":{"type":"duration","seconds":8}}\r\n\r\ndata: [DONE]\r\n\r\n'
    )
    tap = TranscriptionUsageTap()

    assert _run(tap, [stream[index : index + size] for index in range(0, len(stream), size)]) == stream
    assert (tap.usage.audio_seconds, tap.finished) == (Decimal(8), True)
