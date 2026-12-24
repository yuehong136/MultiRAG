"""Live check of the model gateway against a real OpenAI-protocol model service.

Not collected by pytest. The script creates a scratch database, registers the
model named by the environment, names it in the catalog, issues a key, and calls it with
the OpenAI SDK through the gateway. The scratch database, which briefly holds
the upstream credential, is dropped at the end. No credential is printed.

    PYTHONPATH=. MODEL_GATEWAY_LIVE_API_KEY=... MODEL_GATEWAY_LIVE_CHAT_MODEL=<model> \
        uv run python tests/manual/model_gateway_live.py

MODEL_GATEWAY_LIVE_IMAGE_MODEL registers a model as ``image_generation`` and
asks it for one small, low-quality image, complete and streamed, through
``/v1/images/generations``; each call is a real image at the provider's price.
The image is then edited twice through ``/v1/images/edits``, as OpenAI's SDK
sends an edit: once with a mask for a whole answer, once together with a second
image for a stream. That is four images in all.
It can stand in for the chat model, to check images alone. So can the speech
models: MODEL_GATEWAY_LIVE_SPEECH_MODEL transcribes a recording through
``/v1/audio/transcriptions``, complete, streamed and as plain text, and
MODEL_GATEWAY_LIVE_REALTIME_MODEL transcribes it live over ``/v1/realtime``,
through the server the data plane runs on; the recording is sent at the speed it
was spoken. MODEL_GATEWAY_LIVE_AUDIO names the recording, a 24 kHz mono 16-bit
WAV file, and MODEL_GATEWAY_LIVE_AUDIO_SAYS a word that is spoken in it.
MODEL_GATEWAY_LIVE_VOICE_MODEL has a text read aloud through ``/v1/audio/speech``,
as a file and as events, in the voice MODEL_GATEWAY_LIVE_VOICE (default
``marin``); with a model for recordings set as well, that one has to hear the
same words in it. With
MODEL_GATEWAY_LIVE_FACTORY=VolcEngine the model is a Seedream of Volcengine Ark,
which has no stream: it is asked for one image, for an edit of an image given
inline, and for the first image split into layers (up to three images). Its
price is in LiteLLM's current cost map only, not in the one bundled with the
pinned ``litellm``: MODEL_GATEWAY_LIVE_PRICE_MAP names a copy of the current map
to price the calls with, and every image call then has to be logged with a cost.

Optional: MODEL_GATEWAY_LIVE_FACTORY (default ``OpenAI``),
MODEL_GATEWAY_LIVE_BASE_URL (default: the provider's own default),
MODEL_GATEWAY_LIVE_EMBEDDING_MODEL, MODEL_GATEWAY_LIVE_VISION_MODEL and
MODEL_GATEWAY_LIVE_RERANK_MODEL. The vision model is registered as
``image2text`` only and is asked about a picture; the rerank model has to put
the matching document first. MODEL_GATEWAY_LIVE_ANTHROPIC_MODEL, with
MODEL_GATEWAY_LIVE_ANTHROPIC_BASE_URL, registers a model of an
Anthropic-protocol service under the ``Anthropic`` provider with the same key
and calls it with the Anthropic SDK, complete and streamed.
MODEL_GATEWAY_LIVE_RESPONSES=1 also calls the chat model through the Responses
API, complete and streamed; the provider's service has to offer it.
MODEL_GATEWAY_LIVE_MESSAGES=1 also calls the chat model with the Anthropic SDK.
Those requests are translated to chat completions and back by LiteLLM's
adapter, so run this after changing the pinned LiteLLM: a plain and a streamed
answer, a tool call with its result (complete and streamed), the three
``thinking`` settings, token counting, and a picture when a vision model is set.
"""

import asyncio
import base64
import json
import os
import struct
import sys
import tempfile
import time
import wave
import zlib
from pathlib import Path
from typing import Any
from uuid import uuid4

import anthropic
import openai
from sqlalchemy.engine import Engine
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from api.model_gateway import pricing
from api.model_gateway.app import create_app
from api.model_gateway.store import SqlGatewayStore
from common.app_config import ModelGatewayConfig
from tests.support.database import scratch_database
from tests.support.model_gateway import MANAGEMENT_PREFIX, QUIET, anthropic_sdk, data_plane, logs, management, register_model, sdk
from tests.support.provider_instances import tenant
from tests.support.served import served

_PROMPT = [{"role": "user", "content": "Reply with the single word: pong"}]
# The cheapest image the current OpenAI image models make.
_IMAGE = {"prompt": "A plain red circle on a white background.", "size": "1024x1024", "quality": "low"}
# Seedream's lowest price step. Ark answers with a link that expires unless it is asked for the image itself.
_ARK_IMAGE = {"prompt": _IMAGE["prompt"], "size": "1K", "response_format": "b64_json"}
_IMAGE_FORMATS = {b"\x89PNG": "png", b"\xff\xd8\xff": "jpeg", b"RIFF": "webp"}


def _png(side: int, row: bytes, colour_type: int) -> bytes:
    """A square PNG whose rows are all ``row``; PNG's colour type 2 is RGB, 6 is RGB with alpha."""

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    header = struct.pack(">IIBBBBB", side, side, 8, colour_type, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress((b"\x00" + row) * side)) + chunk(b"IEND", b"")


def _red_square(side: int = 64) -> str:
    """A solid red PNG as a data URL; providers refuse images of only a few pixels."""
    return "data:image/png;base64," + base64.b64encode(_png(side, b"\xff\x00\x00" * side, 2)).decode()


def _image_format(b64_json: str | None) -> str | None:
    """What kind of image the base64 text holds; ``None`` when it is not one."""
    data = base64.b64decode(b64_json or "")
    return next((name for magic, name in _IMAGE_FORMATS.items() if data.startswith(magic)), None)


def _ark_images(client: openai.OpenAI) -> list[str]:
    """An image asked of Seedream, an edit of an image given inline and a split into layers, with Ark's own fields in the body."""
    failures: list[str] = []
    made_first = ""
    for step, prompt, extra in (
        ("image", _ARK_IMAGE["prompt"], {"watermark": False}),
        ("image edit", "Make the square blue.", {"watermark": False, "image": [_red_square(256)]}),
        # A split works from the image alone; the SDK still sends the prompt it requires, empty.
        ("layer split", "", {"layer_decomposition": True, "layer_decomposition_options": {"max_images": 3}}),
    ):
        if step == "layer split":
            extra = {**extra, "image": [f"data:image/png;base64,{made_first}"]}
        made = client.images.generate(model="live-image", extra_body=extra, **{**_ARK_IMAGE, "prompt": prompt})  # type: ignore[call-overload]
        answer = made.to_dict()
        images = answer.get("data") or [{}]
        first = images[0]
        kind = _image_format(first.get("b64_json"))
        made_first = made_first or first.get("b64_json") or ""
        print(
            f"{step}: format={kind!r} sizes={[image.get('size') for image in images]} z_index={[image.get('z_index') for image in images]} background={first.get('background')!r} usage={answer.get('usage')}"
        )
        if kind is None:
            failures.append(f"the image model did not answer the {step} request with an image")
    return failures


def _images(client: openai.OpenAI) -> list[str]:
    """One image asked for as a whole answer and one as a stream; what went wrong, if anything."""
    failures: list[str] = []
    made = client.images.generate(model="live-image", **_IMAGE)  # type: ignore[call-overload]
    first = made.data[0] if made.data else None
    kind = _image_format(first.b64_json if first else None)
    print(
        f"image: format={kind!r} base64_chars={len((first.b64_json if first else None) or '')} size={made.size!r} quality={made.quality!r} usage={made.usage.model_dump(exclude_none=True) if made.usage else None}"
    )
    if kind is None:
        failures.append("the image model did not answer with an image")
    events = list(client.images.generate(model="live-image", stream=True, partial_images=1, **_IMAGE))  # type: ignore[call-overload]
    kinds = [event.type for event in events]
    last = events[-1] if events else None
    usage = getattr(last, "usage", None)
    print(f"image stream: events={kinds} format={_image_format(getattr(last, 'b64_json', None))!r} usage={usage.model_dump(exclude_none=True) if usage else None}")
    if not kinds or kinds[-1] != "image_generation.completed" or _image_format(getattr(last, "b64_json", None)) is None:
        failures.append("the image stream did not end with a finished image")
    if kind is not None and first is not None:
        failures.extend(_image_edits(client, base64.b64decode(first.b64_json or "")))
    return failures


def _image_edits(client: openai.OpenAI, made: bytes) -> list[str]:
    """Two edits of the image just made, as files of a form: with a mask for a whole answer, with a second image for a stream."""
    failures: list[str] = []
    side = int(str(_IMAGE["size"]).partition("x")[0])
    # A mask is as large as the image and transparent where the image may change: here, its left half.
    mask = _png(side, b"\x00\x00\x00\x00" * (side // 2) + b"\x00\x00\x00\xff" * (side - side // 2), 6)
    circle = ("circle.png", made, "image/png")
    edited = client.images.edit(model="live-image", image=circle, mask=("mask.png", mask, "image/png"), prompt="Make the left half of the circle blue.", size=_IMAGE["size"], quality="low")  # type: ignore[call-overload]
    first = edited.data[0] if edited.data else None
    kind = _image_format(first.b64_json if first else None)
    print(f"image edit: format={kind!r} size={edited.size!r} quality={edited.quality!r} usage={edited.usage.model_dump(exclude_none=True) if edited.usage else None}")
    if kind is None:
        failures.append("the image model did not answer the edit with an image")
    square = ("square.png", _png(256, b"\xff\x00\x00" * 256, 2), "image/png")
    events = list(
        client.images.edit(model="live-image", image=[circle, square], prompt="Put the red square next to the circle.", size=_IMAGE["size"], quality="low", stream=True, partial_images=1)  # type: ignore[call-overload]
    )
    kinds = [event.type for event in events]
    last = events[-1] if events else None
    usage = getattr(last, "usage", None)
    print(f"image edit stream: events={kinds} format={_image_format(getattr(last, 'b64_json', None))!r} usage={usage.model_dump(exclude_none=True) if usage else None}")
    if not kinds or kinds[-1] != "image_edit.completed" or _image_format(getattr(last, "b64_json", None)) is None:
        failures.append("the image edit stream did not end with a finished image")
    return failures


_ROOM_TOOL = {
    "name": "lookup_code",
    "description": "Returns the access code of a room.",
    "input_schema": {"type": "object", "properties": {"room": {"type": "string", "description": "The name of the room."}}, "required": ["room"]},
}
_ROOM_QUESTION = {"role": "user", "content": "What is the access code of the room 'atlas'? Look it up with the tool and answer with the code."}
_ROOM_CODE = "7319"


def _translated_messages(claude: anthropic.Anthropic, vision_model: str) -> list[str]:
    """The chat model through ``/v1/messages``: each request becomes a chat completion and each answer a message."""
    failures: list[str] = []

    def text_of(message: Any) -> str:
        return "".join(block.text for block in message.content if block.type == "text")

    reply = claude.messages.create(model="live-chat", max_tokens=64, messages=_PROMPT)  # type: ignore[arg-type]
    print(f"translated: content={text_of(reply)[:60]!r} stop={reply.stop_reason!r} usage={reply.usage.model_dump(exclude_none=True)}")
    if "pong" not in text_of(reply).lower() or not reply.id.startswith("msg_"):
        failures.append("the translated answer is not the model's answer")

    with claude.messages.stream(model="live-chat", max_tokens=64, messages=_PROMPT) as events:  # type: ignore[arg-type]
        streamed = "".join(events.text_stream)
        final = events.get_final_message()
    print(f"translated stream: content={streamed[:60]!r} stop={final.stop_reason!r} usage={final.usage.model_dump(exclude_none=True)}")
    if "pong" not in streamed.lower() or final.usage.output_tokens <= 0:
        failures.append("the translated stream did not carry the answer and its usage")

    asked = claude.messages.create(model="live-chat", max_tokens=512, tools=[_ROOM_TOOL], messages=[_ROOM_QUESTION])  # type: ignore[list-item]
    calls = [block for block in asked.content if block.type == "tool_use"]
    print(f"translated tool call: stop={asked.stop_reason!r} calls={[(call.name, call.input) for call in calls]}")
    if asked.stop_reason != "tool_use" or not calls or calls[0].input != {"room": "atlas"}:
        failures.append("the model's tool call did not arrive as a tool_use block")
    else:
        history = [
            _ROOM_QUESTION,
            {"role": "assistant", "content": asked.content},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": calls[0].id, "content": f"The access code is {_ROOM_CODE}."}]},
        ]
        answered = claude.messages.create(model="live-chat", max_tokens=512, tools=[_ROOM_TOOL], messages=history)  # type: ignore[arg-type,list-item]
        print(f"translated tool result: stop={answered.stop_reason!r} answer_has_code={_ROOM_CODE in text_of(answered)}")
        if _ROOM_CODE not in text_of(answered):
            failures.append("the tool result did not reach the model")

    with claude.messages.stream(model="live-chat", max_tokens=512, tools=[_ROOM_TOOL], messages=[_ROOM_QUESTION]) as events:  # type: ignore[list-item]
        final = events.get_final_message()
    calls = [block for block in final.content if block.type == "tool_use"]
    print(f"translated tool call stream: stop={final.stop_reason!r} calls={[(call.name, call.input) for call in calls]}")
    if final.stop_reason != "tool_use" or not calls or calls[0].input != {"room": "atlas"}:
        failures.append("the streamed tool call did not arrive with its arguments")

    riddle = [{"role": "user", "content": "Which is larger, 9.11 or 9.9? Answer with the number only."}]
    for label, thinking in (("enabled", {"type": "enabled", "budget_tokens": 2048}), ("adaptive", {"type": "adaptive"}), ("disabled", {"type": "disabled"})):
        try:
            thought = claude.messages.create(model="live-chat", max_tokens=4096, thinking=thinking, messages=riddle)  # type: ignore[arg-type,call-overload]
        except anthropic.APIStatusError as error:
            print(f"translated thinking {label}: HTTP {error.status_code} {error.message[:160]}")
            failures.append(f"the upstream refused the request translated from thinking={label}")
            continue
        kinds = [block.type for block in thought.content]
        print(f"translated thinking {label}: blocks={kinds} answer={text_of(thought).strip()[:40]!r} usage={thought.usage.model_dump(exclude_none=True)}")
        if "9.9" not in text_of(thought):
            failures.append(f"no answer came back with thinking={label}")

    counted = claude.messages.count_tokens(model="live-chat", messages=[_ROOM_QUESTION], tools=[_ROOM_TOOL])  # type: ignore[list-item]
    print(f"translated count_tokens: input_tokens={counted.input_tokens}")
    if counted.input_tokens <= 0:
        failures.append("count_tokens did not count")

    if vision_model:
        picture = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": _red_square().split(",", 1)[1]}}
        question = [{"role": "user", "content": [picture, {"type": "text", "text": "What colour is this image? Answer with one word."}]}]
        seen = claude.messages.create(model="live-vision", max_tokens=64, messages=question)  # type: ignore[arg-type]
        print(f"translated image: content={text_of(seen)[:40]!r} usage={seen.usage.model_dump(exclude_none=True)}")
        if "red" not in text_of(seen).lower() and "红" not in text_of(seen):
            failures.append("the model did not describe the picture sent as an image block")
    return failures


def _recording(client: openai.OpenAI, path: Path, says: str) -> list[str]:
    """One recording, asked for as a whole answer, as a stream and as plain text."""
    failures: list[str] = []
    whole = client.audio.transcriptions.create(model="live-speech", file=path)
    print(f"transcription: text={whole.text!r} usage={whole.usage.model_dump(exclude_none=True) if whole.usage else None}")
    text, last = "", None
    for event in client.audio.transcriptions.create(model="live-speech", file=path, stream=True):
        if event.type == "transcript.text.delta":
            text += event.delta
        last = event
    print(f"transcription stream: text={text!r} last={last.type if last else None!r}")
    plain = client.audio.transcriptions.create(model="live-speech", file=path, response_format="text")
    print(f"transcription as text: {plain!r}")
    for name, heard in (("whole", whole.text), ("streamed", text), ("plain", str(plain))):
        if says.lower() not in heard.lower():
            failures.append(f"the {name} transcription does not contain {says!r}")
    if last is None or last.type != "transcript.text.done":
        failures.append("the streamed transcription did not end with its text")
    return failures


async def _live(url: str, key: str, path: Path, says: str) -> list[str]:
    """The recording spoken into a live session, and what came back while it was."""
    with wave.open(str(path), "rb") as recording:
        rate, sound = recording.getframerate(), recording.readframes(recording.getnframes())
    client = openai.AsyncOpenAI(api_key=key, base_url=url)
    started, first, deltas, transcript = time.monotonic(), None, "", ""
    async with client.realtime.connect(extra_query={"intent": "transcription"}) as connection:
        await connection.session.update(
            session={"type": "transcription", "audio": {"input": {"format": {"type": "audio/pcm", "rate": 24000}, "transcription": {"model": "live-realtime"}, "turn_detection": None}}}
        )

        async def speak() -> None:
            piece = rate // 5 * 2
            for at in range(0, len(sound), piece):
                await connection.input_audio_buffer.append(audio=base64.b64encode(sound[at : at + piece]).decode())
                await asyncio.sleep(0.2)
            await connection.input_audio_buffer.commit()

        speaking = asyncio.create_task(speak())
        async with asyncio.timeout(60):
            async for event in connection:
                if event.type == "error":
                    return [f"the live session answered with an error: {event.error.code} {event.error.message}"]
                if event.type == "conversation.item.input_audio_transcription.delta":
                    first = first if first is not None else time.monotonic() - started
                    deltas += event.delta or ""
                if event.type == "conversation.item.input_audio_transcription.completed":
                    transcript = event.transcript
                    print(
                        f"live: first text after {first and round(first, 2)} s of {len(sound) / rate / 2:.2f} s, deltas={deltas!r} transcript={transcript!r} usage={event.usage.model_dump(exclude_none=True)}"
                    )
                    break
        await speaking
    return [f"the live transcription does not contain {says!r}" for heard in (deltas, transcript) if says.lower() not in heard.lower()]


def _words(text: str) -> str:
    return "".join(letter for letter in text.lower() if letter.isalnum())


def _voice(client: openai.OpenAI, voice: str, heard_back: bool) -> list[str]:
    """One text read aloud, asked for as a file and as events."""
    failures: list[str] = []
    text = "Your order has shipped. It will arrive on Tuesday afternoon."
    started, first, sound = time.monotonic(), None, b""
    with client.audio.speech.with_streaming_response.create(model="live-voice", voice=voice, input=text) as answer:
        for piece in answer.iter_bytes():
            first = first if first is not None else time.monotonic() - started
            sound += piece
    print(f"speech: type={answer.headers['content-type']!r} bytes={len(sound)} first sound after {first and round(first, 2)} s, complete after {time.monotonic() - started:.2f} s")
    if not sound:
        failures.append("the speech model made no sound")
    kinds, last = [], None
    with client.audio.speech.with_streaming_response.create(model="live-voice", voice=voice, input=text, stream_format="sse") as events:
        for line in events.iter_lines():
            if line.startswith("data: {"):
                last = json.loads(line.removeprefix("data: "))
                kinds.append(last["type"])
    print(f"speech events: {len(kinds)} last={last if last and 'audio' not in last else kinds[-1:]}")
    if not kinds or kinds[-1] != "speech.audio.done":
        failures.append("the speech events did not end with their usage")
    if heard_back:
        heard = client.audio.transcriptions.create(model="live-speech", file=("speech.mp3", sound, "audio/mpeg")).text
        print(f"heard back: {heard!r}")
        if _words(heard) != _words(text):
            failures.append("what was spoken is not the text")
    return failures


def _speech(engine: Engine, key: str, recordings: bool, live: bool, voice: bool) -> list[str]:
    """Speech through the server the data plane runs on: a live session needs a real socket."""
    path, says = Path(os.environ.get("MODEL_GATEWAY_LIVE_AUDIO", "")), os.environ.get("MODEL_GATEWAY_LIVE_AUDIO_SAYS", "")
    settings = ModelGatewayConfig(**{"enabled": True, **QUIET, "http_port": 0})
    store = SqlGatewayStore(async_sessionmaker(create_async_engine(engine.url, poolclass=NullPool), expire_on_commit=False))
    failures: list[str] = []
    with served(create_app(store=store, config=settings), settings) as port:
        url = f"http://127.0.0.1:{port}/v1"
        if recordings:
            failures.extend(_recording(openai.OpenAI(api_key=key, base_url=url, max_retries=0), path, says))
        if live:
            failures.extend(asyncio.run(_live(url, key, path, says)))
        if voice:
            failures.extend(_voice(openai.OpenAI(api_key=key, base_url=url, max_retries=0), os.environ.get("MODEL_GATEWAY_LIVE_VOICE", "marin"), recordings))
    return failures


def main() -> int:
    api_key = os.environ.get("MODEL_GATEWAY_LIVE_API_KEY", "")
    chat_model = os.environ.get("MODEL_GATEWAY_LIVE_CHAT_MODEL", "")
    image_model = os.environ.get("MODEL_GATEWAY_LIVE_IMAGE_MODEL", "")
    speech_model = os.environ.get("MODEL_GATEWAY_LIVE_SPEECH_MODEL", "")
    realtime_model = os.environ.get("MODEL_GATEWAY_LIVE_REALTIME_MODEL", "")
    voice_model = os.environ.get("MODEL_GATEWAY_LIVE_VOICE_MODEL", "")
    if not api_key or not (chat_model or image_model or speech_model or realtime_model or voice_model):
        print(
            "Set MODEL_GATEWAY_LIVE_API_KEY and MODEL_GATEWAY_LIVE_CHAT_MODEL (or MODEL_GATEWAY_LIVE_IMAGE_MODEL, MODEL_GATEWAY_LIVE_SPEECH_MODEL, MODEL_GATEWAY_LIVE_REALTIME_MODEL or MODEL_GATEWAY_LIVE_VOICE_MODEL).",
            file=sys.stderr,
        )
        return 2
    if (speech_model or realtime_model) and not os.path.isfile(os.environ.get("MODEL_GATEWAY_LIVE_AUDIO", "")):
        print("Set MODEL_GATEWAY_LIVE_AUDIO to a recording.", file=sys.stderr)
        return 2
    factory = os.environ.get("MODEL_GATEWAY_LIVE_FACTORY", "OpenAI")
    base_url = os.environ.get("MODEL_GATEWAY_LIVE_BASE_URL", "")
    embedding_model = os.environ.get("MODEL_GATEWAY_LIVE_EMBEDDING_MODEL", "")
    vision_model = os.environ.get("MODEL_GATEWAY_LIVE_VISION_MODEL", "")
    rerank_model = os.environ.get("MODEL_GATEWAY_LIVE_RERANK_MODEL", "")
    anthropic_model = os.environ.get("MODEL_GATEWAY_LIVE_ANTHROPIC_MODEL", "")
    owner = uuid4().hex
    failures: list[str] = []
    price_map = os.environ.get("MODEL_GATEWAY_LIVE_PRICE_MAP", "")
    if price_map:
        pricing.install_table(json.loads(Path(price_map).read_text(encoding="utf-8")))

    with tempfile.TemporaryDirectory() as evidence, scratch_database(Path(evidence)) as engine:
        with Session(engine) as db:
            db.add(tenant(owner))
            registered: dict[str, tuple[str, str]] = {}
            if chat_model:
                registered["live-chat"] = (register_model(db, owner, factory, chat_model, "chat", base_url, api_key), "chat")
            if image_model:
                registered["live-image"] = (register_model(db, owner, factory, image_model, "image_generation", base_url, api_key), "image_generation")
            if speech_model:
                registered["live-speech"] = (register_model(db, owner, factory, speech_model, "speech2text", base_url, api_key), "speech2text")
            if realtime_model:
                registered["live-realtime"] = (register_model(db, owner, factory, realtime_model, "speech2text", base_url, api_key, instance_name="live"), "speech2text")
            if voice_model:
                registered["live-voice"] = (register_model(db, owner, factory, voice_model, "tts", base_url, api_key, instance_name="voice"), "tts")
            if embedding_model:
                registered["live-embedding"] = (register_model(db, owner, factory, embedding_model, "embedding", base_url, api_key), "embedding")
            if vision_model:
                registered["live-vision"] = (register_model(db, owner, factory, vision_model, "image2text", base_url, api_key), "image2text")
            if rerank_model:
                registered["live-rerank"] = (register_model(db, owner, factory, rerank_model, "rerank", base_url, api_key), "rerank")
            if anthropic_model:
                anthropic_base = os.environ.get("MODEL_GATEWAY_LIVE_ANTHROPIC_BASE_URL", "")
                registered["live-anthropic"] = (register_model(db, owner, "Anthropic", anthropic_model, "chat", anthropic_base, api_key), "chat")
            db.commit()

        with management(engine, owner) as admin:
            # Registered models are in the catalog already; the alias only gives them a stable name here.
            for name, (model_id, _model_type) in registered.items():
                response = admin.patch(f"{MANAGEMENT_PREFIX}/catalog/models/{model_id}", json={"alias": name})
                if response.status_code != 200 or response.json()["data"]["state"] != "callable":
                    print(f"catalog {name}: HTTP {response.status_code} {response.json()}", file=sys.stderr)
                    return 1
            allowed = [model_id for model_id, _model_type in registered.values()]
            gateway_key = admin.post(f"{MANAGEMENT_PREFIX}/keys", json={"name": "live-check", "allowed_model_ids": allowed}).json()["data"]["key"]

        with data_plane(engine, None) as gateway:
            client = sdk(gateway, gateway_key)
            print("models:", [model.id for model in client.models.list().data])
            try:
                if chat_model:
                    completion = client.chat.completions.create(model="live-chat", messages=_PROMPT)
                    print(f"chat: model={completion.model!r} content={(completion.choices[0].message.content or '')[:80]!r} usage={completion.usage.model_dump() if completion.usage else None}")
                    chunks = list(client.chat.completions.create(model="live-chat", messages=_PROMPT, stream=True))
                    text = "".join(chunk.choices[0].delta.content or "" for chunk in chunks if chunk.choices)
                    usage_only = sum(1 for chunk in chunks if not chunk.choices)
                    print(f"stream: chunks={len(chunks)} content={text[:80]!r} usage_only_chunks_seen_by_caller={usage_only}")
                    if usage_only:
                        failures.append("the caller received a usage chunk it did not ask for")
                if image_model:
                    failures.extend(_ark_images(client) if factory == "VolcEngine" else _images(client))
                if embedding_model:
                    embedding = client.embeddings.create(model="live-embedding", input="model gateway live check")
                    print(f"embedding: model={embedding.model!r} dimensions={len(embedding.data[0].embedding)} usage={embedding.usage.model_dump()}")
                if vision_model:
                    question = [{"type": "text", "text": "What colour is this image? Answer with one word."}, {"type": "image_url", "image_url": {"url": _red_square()}}]
                    seen = client.chat.completions.create(model="live-vision", messages=[{"role": "user", "content": question}])  # type: ignore[list-item]
                    answer = seen.choices[0].message.content or ""
                    print(f"vision: model={seen.model!r} content={answer[:80]!r} usage={seen.usage.model_dump() if seen.usage else None}")
                    if "red" not in answer.lower() and "红" not in answer:
                        failures.append("the vision model did not describe the picture it was sent")
                if rerank_model:
                    documents = ["Bananas are yellow fruit.", "A gateway relays requests to model services.", "The sea is salty."]
                    ranked = gateway.post(
                        "/v1/rerank", headers={"authorization": f"Bearer {gateway_key}"}, json={"model": "live-rerank", "query": "What does a gateway do?", "documents": documents, "top_n": 3}
                    )
                    answer = ranked.json()
                    print(f"rerank: status={ranked.status_code} order={[item.get('index') for item in answer.get('results', [])]} usage={answer.get('usage')} meta={answer.get('meta')}")
                    if ranked.status_code != 200 or answer["results"][0]["index"] != 1:
                        failures.append(f"rerank did not put the matching document first: HTTP {ranked.status_code} {str(answer)[:200]}")
                if chat_model and os.environ.get("MODEL_GATEWAY_LIVE_RESPONSES") == "1":
                    answered = client.responses.create(model="live-chat", input="Reply with the single word: pong")
                    print(
                        f"responses: model={answered.model!r} status={answered.status!r} text={answered.output_text[:80]!r} usage={answered.usage.model_dump(exclude_none=True) if answered.usage else None}"
                    )
                    kinds = [event.type for event in client.responses.create(model="live-chat", input="Reply with the single word: pong", stream=True)]
                    print(f"responses stream: events={len(kinds)} first={kinds[0]!r} last={kinds[-1]!r}")
                    if "pong" not in answered.output_text.lower() or kinds[-1] != "response.completed":
                        failures.append("the Responses API did not answer as a chat completion would")
                if anthropic_model:
                    claude = anthropic_sdk(gateway, gateway_key)
                    reply = claude.messages.create(model="live-anthropic", max_tokens=64, messages=_PROMPT)  # type: ignore[arg-type]
                    print(f"messages: model={reply.model!r} content={[block.type for block in reply.content]} stop={reply.stop_reason!r} usage={reply.usage.model_dump(exclude_none=True)}")
                    with claude.messages.stream(model="live-anthropic", max_tokens=64, messages=_PROMPT) as events:  # type: ignore[arg-type]
                        streamed = "".join(events.text_stream)
                        final = events.get_final_message()
                    print(f"messages stream: content={streamed[:80]!r} usage={final.usage.model_dump(exclude_none=True)}")
                    if "pong" not in streamed.lower():
                        failures.append("the Anthropic-protocol stream did not carry the answer")
                if chat_model and os.environ.get("MODEL_GATEWAY_LIVE_MESSAGES") == "1":
                    failures.extend(_translated_messages(anthropic_sdk(gateway, gateway_key), vision_model))
            except anthropic.APIStatusError as error:
                failures.append(f"gateway returned HTTP {error.status_code} to the Anthropic SDK: {error.message}")
            except openai.APIStatusError as error:
                failures.append(f"gateway returned HTTP {error.status_code} code={error.code!r}: {error.message}")

        if speech_model or realtime_model or voice_model:
            try:
                failures.extend(_speech(engine, gateway_key, bool(speech_model), bool(realtime_model), bool(voice_model)))
            except openai.APIStatusError as error:
                failures.append(f"gateway returned HTTP {error.status_code} code={error.code!r}: {error.message}")

        rows = logs(engine)
        print(f"request logs: {len(rows)}")
        for row in rows:
            print(
                f"  {row.endpoint} stream={row.stream} status={row.status_code} error={row.error_type}/{row.error_code} upstream_model={row.upstream_model_name!r} "
                f"tokens={row.prompt_tokens}/{row.completion_tokens}/{row.total_tokens} usage_source={row.usage_source} first_token_ms={row.first_token_ms} duration_ms={row.duration_ms} "
                f"cost={row.cost}"
            )
            if row.endpoint in ("images.generations", "images.edits"):
                print(f"    usage_details={row.usage_details}")
                if not (row.usage_details or {}).get("generated_images"):
                    failures.append("an image call was logged without the number of images it made")
                if row.endpoint == "images.edits" and not (row.usage_details or {}).get("input_images"):
                    failures.append("an image edit was logged without the number of images it was given")
                if price_map and row.cost is None:
                    failures.append("an image call was logged without a cost although the price map lists the model")
            if row.endpoint in ("audio.transcriptions", "audio.speech", "realtime"):
                print(f"    usage_details={row.usage_details}")
            if row.status_code != 200 or row.error_type is not None:
                failures.append(f"{row.endpoint} was logged with status {row.status_code}")
            elif row.usage_source != "reported" and not (row.endpoint == "audio.speech" and not row.stream):
                # A service with the endpoint says nothing of its cost in the sound itself.
                failures.append(f"{row.endpoint} has no reported usage")
        if any(api_key in str(row.to_dict()) for row in rows):
            failures.append("the upstream credential appeared in a request log")

    for failure in failures:
        print("FAILED:", failure, file=sys.stderr)
    print("result:", "FAILED" if failures else "OK")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
