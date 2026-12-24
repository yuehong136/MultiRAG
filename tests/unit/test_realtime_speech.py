"""A text on its way through a speaking session, and its sound on the way into a file."""

import array
import base64
import io
import itertools
import json
import re
import struct
import time
from typing import Any

import av
import pytest

from common.realtime_speech import Reading, SpeechRefused, has_words, pieces, speaks_in_session, status_of
from common.speech_audio import CONTENT_TYPES, SoundEncoder
from tests.support.spoken import tone


def _event(kind: str, **said: Any) -> str:
    return json.dumps({"type": kind, **said})


def _done(status: str = "completed", **said: Any) -> str:
    return _event("response.done", response={"id": "resp_1", "status": status, "usage": {"input_tokens": 9, "output_token_details": {"audio_tokens": 4}}, **said})


@pytest.mark.parametrize(
    ("name", "speaks"),
    [
        ("gpt-realtime-2.1-mini", True),
        ("gpt-realtime-2.1", True),
        ("gpt-realtime-1.5", True),
        ("gpt-realtime-3", True),
        ("gpt-realtime-2.1-mini-2027-03-01", True),
        ("gpt-realtime-translate", False),
        ("gpt-realtime-whisper", False),
        ("gpt-4o-mini-tts", False),
        ("gpt-live-1.2", False),
        ("my-gpt-realtime-2.1", False),
    ],
)
def test_models_that_speak_in_a_session_are_known_by_their_name(name: str, speaks: bool):
    assert speaks_in_session(name) is speaks


@pytest.mark.parametrize(
    ("text", "found"),
    [
        ("Short.", ["Short."]),
        # After a sentence, in whichever script; a stop inside a number or an address ends none.
        ("One sentence is here. Another is there.", ["One sentence is here. ", "Another is there."]),
        ("第一句话说完了，请看。第二句话在这里，也说完了。第三句。", ["第一句话说完了，请看。", "第二句话在这里，也说完了。第三句。"]),
        ("It costs 3.50 at example.com and more", ["It costs 3.50 at ", "example.com and more"]),
        ("a" * 45, ["a" * 20, "a" * 20, "a" * 5]),
        # Of a line drawn in between, what would be a piece of its own is not sent.
        ("Words come first. " + "-" * 25 + " And last.", ["Words come first. ", "----- And last."]),
    ],
)
def test_a_long_text_is_cut_where_a_reader_would_breathe(text: str, found: list[str]):
    limit = 22 if text.startswith("One") else 20
    assert pieces(text, limit) == found
    assert all(len(piece) <= limit for piece in found)


def test_no_word_is_lost_or_said_twice_when_a_text_is_cut():
    text = "Dr. Smith (no. 5) said: “Go!” Then 他说：“好的。”然后走了；\n\n- item one\n- item two, three\n" * 30
    for limit in (10, 37, 100, 1000):
        cut = pieces(text, limit)
        assert all(len(piece) <= limit for piece in cut)
        assert [letter for letter in "".join(cut) if letter.isalnum()] == [letter for letter in text if letter.isalnum()]


@pytest.mark.parametrize(("text", "there"), [("。。。", False), (" \n", False), ("🎉!", False), ("5", True), ("é", True), ("好", True)])
def test_a_text_without_a_letter_or_a_number_has_nothing_to_read(text: str, there: bool):
    assert has_words(text) is there


def test_no_number_is_cut_in_two():
    # One line of figures: nothing in it ends a sentence.
    text = ", ".join(f"North {index % 9 + 1},{index * 7919 % 1000:03},{index * 104729 % 1000:03} at {index % 24}:{index % 60:02}" for index in range(400))

    found = pieces(text)

    assert len(found) > 8 and "".join(found) == text
    assert not [(before[-9:], after[:9]) for before, after in itertools.pairwise(found) if re.search(r"\d[,:]?$", before) and re.match(r"[,:]?\d", after)]


@pytest.mark.parametrize("mark", [".", "!", "…"])
def test_a_text_that_is_nothing_but_marks_is_not_searched_over_and_over(mark: str):
    began = time.perf_counter()

    assert pieces("a" + mark * 99_999) == ["a" + mark * 999]

    # It takes a hundredth of a second; with a search that starts anew at every mark it was three.
    assert time.perf_counter() - began < 1.0


def test_a_text_goes_to_the_model_as_something_to_repeat_and_not_as_something_said_to_it():
    reading = Reading('What is "2 + 2"?', model="gpt-realtime-2.1-mini", voice="marin")

    opening, ask = json.loads(reading.opening()), json.loads(reading.ask() or "")
    assert opening["type"] == "session.update" and opening["session"]["output_modalities"] == ["audio"]
    assert opening["session"]["reasoning"] == {"effort": "minimal"}
    # Outside the conversation, so that the next piece does not answer to this one.
    assert (ask["type"], ask["response"]["conversation"]) == ("response.create", "none")
    assert json.loads(ask["response"]["input"][0]["content"][0]["text"]) == {"response_text": 'What is "2 + 2"?', "require_repeat_verbatim": True}
    assert "reasoning" not in json.loads(Reading("x", model="gpt-realtime-1.5").opening())["session"]


def test_a_reading_tells_when_it_is_done_what_it_cost_and_whether_it_was_the_text():
    reading = Reading("Hello, World! " * 100, model="gpt-realtime-2.1")
    said = [json.loads(json.loads(reading.ask() or "")["response"]["input"][0]["content"][0]["text"])["response_text"]]
    assert reading.speaking and not reading.verbatim and reading.usage is None

    assert reading.hear(_event("response.created", response={"id": "resp_1"})) == b""
    assert reading.hear(_event("response.output_audio.delta", delta=base64.b64encode(bytes(48_000)).decode())) == bytes(48_000)
    reading.hear(_event("response.output_audio_transcript.done", transcript=said[0]))
    reading.hear(_done())
    assert not reading.speaking and reading.seconds == 1.0 and not reading.verbatim

    said.append(json.loads(json.loads(reading.ask() or "")["response"]["input"][0]["content"][0]["text"])["response_text"])
    # Case, punctuation and the width of a letter are not heard.
    reading.hear(_event("response.output_audio_transcript.done", transcript=said[1].upper().replace("!", " ").replace("H", "Ｈ")))
    reading.hear(_done())
    assert reading.ask() is None and reading.verbatim
    assert reading.usage == {"input_tokens": 18, "output_token_details": {"audio_tokens": 8}} and reading.accounted


@pytest.mark.parametrize("ending", [None, _done(usage=None)], ids=["broken off", "without a count"])
def test_a_piece_without_a_word_about_its_cost_leaves_the_sum_open(ending: str | None):
    reading = Reading("Hello, World! " * 100, model="gpt-realtime-2.1")
    reading.ask()
    assert not reading.accounted
    reading.hear(_done())
    assert reading.accounted

    reading.ask()
    if ending is not None:
        reading.hear(ending)

    assert reading.usage == {"input_tokens": 9, "output_token_details": {"audio_tokens": 4}} and not reading.accounted


@pytest.mark.parametrize(
    ("message", "status", "code"),
    [
        (_event("error", error={"type": "invalid_request_error", "code": "invalid_value", "message": "no such voice"}), 400, "invalid_value"),
        (_event("error", error={"type": "rate_limit_error", "code": None, "message": "slow down"}), 429, None),
        (_event("error"), 502, None),
        (_done("failed", status_details={"type": "failed", "error": {"type": "server_error", "code": "server_is_overloaded"}}), 503, "server_is_overloaded"),
        # What Azure's deployments of the same models say when they are full.
        (_done("failed", status_details={"type": "failed", "error": {"type": "invalid_request_error", "code": "inference_rate_limit_exceeded"}}), 429, "inference_rate_limit_exceeded"),
        (_done("failed", status_details={"type": "failed", "error": {"type": None, "code": None}}), 502, None),
        (_done("incomplete", status_details={"type": "incomplete", "reason": "content_filter"}), 400, "content_filter"),
        (_done("incomplete", status_details={"type": "incomplete", "reason": "max_output_tokens"}), 502, "max_output_tokens"),
        (_done("cancelled"), 502, "cancelled"),
    ],
)
def test_what_keeps_a_text_from_being_read_is_an_error_with_a_status(message: str, status: int, code: str | None):
    reading = Reading("Hello", model="gpt-realtime-2.1")
    reading.ask()
    with pytest.raises(SpeechRefused) as refused:
        reading.hear(message)
    assert (refused.value.status_code, refused.value.code) == (status, code)


def test_a_reading_is_broken_off_by_the_id_of_its_response_and_nothing_after_that_is_an_error():
    reading = Reading("Hello " * 400, model="gpt-realtime-2.1")
    assert reading.stop() is None
    reading = Reading("Hello " * 400, model="gpt-realtime-2.1")
    reading.ask()
    reading.hear(_event("response.created", response={"id": "resp_7"}))

    assert json.loads(reading.stop() or "") == {"type": "response.cancel", "response_id": "resp_7"}
    reading.hear(_event("error", error={"code": "response_cancel_not_active"}))
    reading.hear(_done("cancelled"))
    assert reading.ask() is None and reading.stop() is None and not reading.verbatim
    assert reading.usage is not None and reading.usage["input_tokens"] == 9


def test_an_error_of_a_session_has_the_status_it_has_elsewhere():
    assert [status_of({"code": code}) for code in ("invalid_api_key", "model_not_found", "insufficient_quota", "server_error", "anything")] == [401, 404, 429, 502, 400]


@pytest.mark.parametrize("response_format", list(CONTENT_TYPES))
def test_sound_given_in_uneven_pieces_becomes_one_file(response_format: str):
    sound, encoder, made = tone(1.5), SoundEncoder(response_format), b""
    for start in range(0, len(sound), 7_777):
        made += encoder.feed(sound[start : start + 7_777])
    begun = len(made)
    made += encoder.finish()
    encoder.close()

    # Most of a file is there before its end is.
    assert begun > len(made) / 2
    if response_format in ("wav", "pcm"):
        assert made[-len(sound) :] == sound
        if response_format == "wav":
            # As OpenAI writes it: a length nobody knows yet.
            assert (made[:4], made[8:16], struct.unpack("<I", made[4:8])) == (b"RIFF", b"WAVEfmt ", (0xFFFFFFFF,)) and len(made) == len(sound) + 44
        return
    with av.open(io.BytesIO(made)) as opened:
        stream = opened.streams.audio[0]
        frames = list(opened.decode(stream))
        rate = stream.codec_context.sample_rate
    assert sum(frame.samples for frame in frames) / rate == pytest.approx(1.5, abs=0.1)
    assert max(abs(float(frame.to_ndarray().max())) for frame in frames) > 0


def test_two_mp3_files_end_to_end_play_as_one():
    """The platform asks for some texts clause by clause and sends the files on as one answer."""
    files = b""
    for _ in range(2):
        encoder = SoundEncoder("mp3")
        files += encoder.feed(tone(1.0)) + encoder.finish()
    with av.open(io.BytesIO(files)) as opened:
        assert sum(frame.samples for frame in opened.decode(audio=0)) / 24_000 == pytest.approx(2.0, abs=0.15)


@pytest.mark.parametrize("response_format", ["mp3", "opus", "flac"])
def test_a_file_that_is_given_up_ends_quietly(response_format: str):
    encoder = SoundEncoder(response_format)
    encoder.feed(tone(0.5))
    encoder.close()
    encoder.close()
    assert encoder.feed(array.array("h", [1, 2]).tobytes()) is not None and encoder.finish() is not None
