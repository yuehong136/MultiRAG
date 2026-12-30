#
#  Copyright 2024 The InfiniFlow Authors. All Rights Reserved.
#
#  Licensed under the Apache License, Version 2.0 (the "License");
#  you may not use this file except in compliance with the License.
#  You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
#  Unless required by applicable law or agreed to in writing, software
#  distributed under the License is distributed on an "AS IS" BASIS,
#  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#  See the License for the specific language governing permissions and
#  limitations under the License.
#

import _thread as thread
import base64
import hashlib
import hmac
import json
import os
import queue
import re
import ssl
import time
from abc import ABC
from collections.abc import Iterator
from datetime import datetime
from time import mktime
from typing import Annotated, Any, Literal
from urllib.parse import quote, urlencode, urlsplit, urlunsplit
from wsgiref.handlers import format_date_time

import httpx
import ormsgpack
import requests
import websocket
from pydantic import BaseModel, conint
from websockets.exceptions import InvalidStatus
from websockets.sync.client import connect

from common import model_http
from common.realtime_speech import BEST_VOICE, Reading, SpeechRefused, has_words, speaks_in_session
from common.speech_audio import SoundEncoder
from common.token_utils import num_tokens_from_string
from common.url_utils import append_path_segment, ensure_api_version
from core.llm.dashscope_transport import native_http_api_url, native_websocket_api_url


class ServeReferenceAudio(BaseModel):
    audio: bytes
    text: str


class ServeTTSRequest(BaseModel):
    text: str
    chunk_length: Annotated[int, conint(ge=100, le=300, strict=True)] = 200
    # Audio format
    format: Literal["wav", "pcm", "mp3"] = "mp3"
    mp3_bitrate: Literal[64, 128, 192] = 128
    # References audios for in-context learning
    references: list[ServeReferenceAudio] = []
    # Reference id
    # For example, if you want use https://fish.audio/m/7f92f8afb8ec43bf81429cc1c9199cb1/
    # Just pass 7f92f8afb8ec43bf81429cc1c9199cb1
    reference_id: str | None = None
    # Normalize text for en & zh, this increase stability for numbers
    normalize: bool = True
    # Balance mode will reduce latency to 300ms, but may decrease stability
    latency: Literal["normal", "balanced"] = "normal"


class Base(ABC):
    # Whether a call may be given a text of any length, and is better off with all of it. The others are asked clause by clause.
    reads_whole_text = False

    def __init__(self, key, model_name, base_url, **kwargs):
        """
        Abstract base class constructor.
        Parameters are not stored; subclasses should handle their own initialization.
        """
        pass

    def tts(self, audio):
        pass

    def normalize_text(self, text):
        return re.sub(r"(\*\*|##\d+\$\$|#)", "", text)


class HTTPBasedTTS(Base):
    """
    Base class for HTTP-based TTS services.
    Provides common HTTP request handling and response processing.
    """

    def __init__(self, key: str | None, model_name: str, base_url: str | None, **kwargs: Any) -> None:
        self.model_name = model_name
        self.base_url = ensure_api_version(base_url)
        self.api_key = key
        self.headers = {"Content-Type": "application/json"}
        if key and key != "x":
            self.headers["Authorization"] = f"Bearer {self.api_key}"

    def _build_payload(self, text, voice, **kwargs):
        """
        Build payload for TTS request.
        Subclasses should override this method if they need custom payload structure.
        """
        return {"model": self.model_name, "voice": voice, "input": text}

    def _send_request(self, endpoint: str, payload: dict[str, Any], stream: bool = True) -> requests.Response:
        """
        Send HTTP request to TTS service.
        """
        url = append_path_segment(self.base_url, endpoint)
        provider = getattr(self, "_FACTORY_NAME", "")
        response = model_http.post(url, allow_private=model_http.local_driver(provider), provider=provider, base_url=self.base_url, headers=self.headers, json=payload, stream=stream, timeout=60)

        if response.status_code != 200:
            try:
                raise Exception(f"**Error**: {response.status_code}, {response.text}")
            finally:
                response.close()

        return response

    def _process_response(self, response: requests.Response) -> Iterator[bytes]:
        """
        Process streaming response from TTS service.
        """
        try:
            for chunk in response.iter_content():
                if chunk:
                    yield chunk
        finally:
            response.close()

    def tts(self, text, voice="alloy"):
        """
        Generate speech from text.
        """
        text = self.normalize_text(text)
        payload = self._build_payload(text, voice)
        response = self._send_request("/audio/speech", payload)
        return self._process_response(response)


class FishAudioTTS(Base):
    _FACTORY_NAME = "Fish Audio"

    def __init__(self, key: str, model_name: str, base_url: str = "https://api.fish.audio/v1/tts") -> None:
        from core.llm.model_meta import fish_access_token

        if not base_url:
            base_url = "https://api.fish.audio/v1/tts"
        token = fish_access_token(key)
        try:
            payload = json.loads(key)
        except ValueError:
            payload = {}
        configured_reference = payload.get("fish_audio_refid") if isinstance(payload, dict) else None
        if configured_reference is not None and (not isinstance(configured_reference, str) or configured_reference != configured_reference.strip()):
            raise ValueError("Invalid Fish Audio reference ID")
        configured_reference = configured_reference or None
        selected_reference = model_name if re.fullmatch(r"(?:[0-9a-fA-F]{24}|[0-9a-fA-F]{32})", model_name) else None
        if selected_reference and configured_reference and selected_reference != configured_reference:
            raise ValueError("Selected Fish Audio model conflicts with configured reference ID")
        self.headers = {
            "api-key": token,
            "content-type": "application/msgpack",
        }
        self.ref_id = selected_reference or configured_reference
        self.base_url = base_url

    def tts(self, text: str) -> Iterator[bytes | int]:
        from http import HTTPStatus

        text = self.normalize_text(text)
        request = ServeTTSRequest(text=text, reference_id=self.ref_id)

        with httpx.Client(transport=model_http.ModelTransport(), trust_env=False, follow_redirects=False) as client:
            try:
                with client.stream(
                    method="POST",
                    url=self.base_url,
                    content=ormsgpack.packb(request, option=ormsgpack.OPT_SERIALIZE_PYDANTIC),
                    headers=self.headers,
                    timeout=60,
                ) as response:
                    if response.status_code == HTTPStatus.OK:
                        yield from response.iter_bytes()
                    else:
                        response.raise_for_status()

                yield num_tokens_from_string(text)

            except httpx.HTTPStatusError as e:
                raise RuntimeError(f"**ERROR**: {e}")


class QwenTTS(Base):
    _FACTORY_NAME = "Tongyi-Qianwen"

    _NATIVE = re.compile(r"(?:qwen-tts|qwen3-tts-(?:instruct-)?flash)(?:-\d{4}-\d{2}-\d{2})?")

    def __init__(self, key: str, model_name: str, base_url: str = "") -> None:
        self.model_name = model_name
        self.api_key = key
        self._native_url = native_http_api_url(base_url) or "https://dashscope.aliyuncs.com/api/v1"
        self._dashscope_websocket_api_url = native_websocket_api_url(base_url)

    @staticmethod
    def _bounded(response: requests.Response, limit: int) -> bytes:
        if response.status_code != 200 or int(response.headers.get("content-length", "0")) > limit:
            raise ValueError("Unexpected DashScope response")
        data = bytearray()
        for part in response.iter_content(65536):
            if len(part) > limit - len(data):
                raise ValueError("DashScope response too large")
            data.extend(part)
        return bytes(data)

    @staticmethod
    def _playable_mp3(audio: bytes) -> bytes:
        """Validate the complete PCM WAV before yielding anything to the chat MP3 stream."""
        import io
        import wave

        import av

        from common.realtime_speech import SAMPLE_RATE

        if len(audio) < 44 or int.from_bytes(audio[4:8], "little") != len(audio) - 8:
            raise ValueError("Invalid Qwen speech WAV")
        encoder = SoundEncoder("mp3")
        try:
            with wave.open(io.BytesIO(audio), "rb") as wav:
                rate, channels = wav.getframerate(), wav.getnchannels()
                if not 8000 <= rate <= 48000 or channels not in {1, 2} or wav.getsampwidth() != 2 or not wav.getnframes():
                    raise ValueError("Unsupported Qwen speech WAV")
                samples = wav.readframes(wav.getnframes())
                if len(samples) != wav.getnframes() * channels * 2:
                    raise ValueError("Truncated Qwen speech WAV")
            if rate != SAMPLE_RATE or channels != 1:
                source = av.AudioFrame(format="s16", layout="mono" if channels == 1 else "stereo", samples=len(samples) // (channels * 2))
                source.sample_rate = rate
                source.planes[0].update(samples)
                converter = av.AudioResampler(format="s16", layout="mono", rate=SAMPLE_RATE)
                frames = converter.resample(source) + converter.resample(None)
                samples = b"".join(bytes(frame.planes[0])[: frame.samples * 2] for frame in frames)
            result = encoder.feed(samples) + encoder.finish()
            if not result:
                raise ValueError("Empty Qwen speech")
            return result
        except (wave.Error, EOFError, av.error.FFmpegError, ValueError):
            raise ValueError("Invalid Qwen speech WAV") from None
        finally:
            encoder.close()

    def _native_speech(self, text: str, voice: str, language_type: str | None) -> bytes:
        if not self.api_key.strip() or not text.strip():
            raise ValueError("Qwen speech requires credentials and text")
        options = {"text": text, "voice": voice}
        if language_type and language_type.strip():
            options["language_type"] = language_type.strip()
        try:
            with model_http.post(
                self._native_url + "/services/aigc/multimodal-generation/generation",
                json={"model": self.model_name, "input": options},
                headers={"Authorization": f"Bearer {self.api_key}"},
                timeout=60,
                stream=True,
            ) as response:
                result = json.loads(self._bounded(response, 1024 * 1024))
            if not isinstance(result, dict) or result.get("error") is not None or result.get("code"):
                raise ValueError
            location = result["output"]["audio"]["url"]
            if not isinstance(location, str) or not location.strip():
                raise ValueError
            # A fresh request must not forward the instance's key or cookies.
            with model_http.get(location, timeout=60, stream=True) as download:
                mime = download.headers.get("content-type", "").split(";")[0].strip().lower()
                if mime not in {"audio/wav", "audio/x-wav", "application/octet-stream"}:
                    raise ValueError
                audio = self._bounded(download, 20 * 1024 * 1024)
        except (requests.RequestException, ValueError, KeyError, TypeError):
            # Signed URLs, upstream response bodies and credentials are private.
            raise ValueError("Qwen speech request failed") from None
        return self._playable_mp3(audio)

    def tts(self, text: str, voice: str | None = None, *, language_type: str | None = None) -> Iterator[bytes | int]:
        text = self.normalize_text(text)
        if self._NATIVE.fullmatch(self.model_name):
            yield self._native_speech(text, (voice or "").strip() or "Cherry", language_type)
            yield num_tokens_from_string(text)
            return
        if not self.model_name.startswith("sambert-"):
            raise ValueError("Select a supported non-realtime Qwen speech or Sambert model")
        yield from self._sambert(text)

    def _sambert(self, text: str) -> Iterator[bytes | int]:
        from collections import deque

        from dashscope.api_entities.dashscope_response import SpeechSynthesisResponse
        from dashscope.audio.tts import ResultCallback, SpeechSynthesisResult, SpeechSynthesizer

        class Callback(ResultCallback):
            def __init__(self) -> None:
                self.dque = deque()

            def _run(self):
                while True:
                    if not self.dque:
                        time.sleep(0)
                        continue
                    val = self.dque.popleft()
                    if val:
                        yield val
                    else:
                        break

            def on_open(self):
                pass

            def on_complete(self):
                self.dque.append(None)

            def on_error(self, response: SpeechSynthesisResponse):
                raise RuntimeError(str(response))

            def on_close(self):
                pass

            def on_event(self, result: SpeechSynthesisResult):
                if result.get_audio_frame() is not None:
                    self.dque.append(result.get_audio_frame())

        callback = Callback()
        SpeechSynthesizer.call(model=self.model_name, api_key=self.api_key, base_address=self._dashscope_websocket_api_url, text=text, callback=callback, format="mp3")
        try:
            yield from callback._run()
            yield num_tokens_from_string(text)

        except Exception as e:
            raise RuntimeError(f"**ERROR**: {e}")


class OpenAITTS(HTTPBasedTTS):
    """OpenAI's ``/audio/speech``, and for its current models, which are not on it, a session of its Realtime API."""

    _FACTORY_NAME = "OpenAI"
    # How long the service may be silent, and how long its farewell is waited for.
    _SILENCE_SECONDS = 60.0
    _CLOSE_SECONDS = 0.5

    def __init__(self, key: str | None, model_name: str = "gpt-realtime-2.1-mini", base_url: str | None = "https://api.openai.com/v1") -> None:
        super().__init__(key, model_name, base_url or "https://api.openai.com/v1")
        # Services that resell OpenAI's models serve them on endpoints of their own.
        self.reads_whole_text = self._FACTORY_NAME == "OpenAI" and speaks_in_session(model_name)

    def tts(self, text: str, voice: str | None = None) -> Iterator[bytes | int]:
        if self.reads_whole_text:
            return self._read_in_session(self.normalize_text(text), voice or BEST_VOICE)
        return super().tts(text, voice or "alloy")

    def _read_in_session(self, text: str, voice: str) -> Iterator[bytes | int]:
        """MP3 as it is spoken, then the tokens it took."""
        if not has_words(text):
            return
        reading, encoder = Reading(text, model=self.model_name, voice=voice), SoundEncoder("mp3")
        root = urlsplit(self.base_url)
        url = urlunsplit(("ws" if root.scheme == "http" else "wss", root.netloc, f"{root.path}/realtime", f"model={quote(self.model_name, safe='')}", ""))
        headers = {name: value for name, value in self.headers.items() if name == "Authorization"}
        try:
            session = connect(url, additional_headers=headers, open_timeout=self._SILENCE_SECONDS, close_timeout=self._CLOSE_SECONDS, compression=None, max_size=16 << 20)
        except InvalidStatus as refused:
            status = refused.response.status_code
            raise SpeechRefused({"message": f"The speech service answered with status {status}."}, status) from None
        try:
            with session:
                # The service accepts the connection before it looks at the key; its first event is its answer to that.
                reading.hear(session.recv(self._SILENCE_SECONDS))
                session.send(reading.opening())
                while (ask := reading.ask()) is not None:
                    session.send(ask)
                    while reading.speaking:
                        sound = encoder.feed(reading.hear(session.recv(self._SILENCE_SECONDS)))
                        if sound:
                            yield sound
                if rest := encoder.finish():
                    yield rest
        finally:
            encoder.close()
        yield int((reading.usage or {}).get("total_tokens") or 0)


class MistralTTS(HTTPBasedTTS):
    """The file endpoint returns an audio_data envelope, not an audio stream."""

    _FACTORY_NAME = "Mistral"

    def __init__(self, key: str, model_name: str, base_url: str | None = None, **kwargs: Any) -> None:
        from core.llm.mistral_auth import mistral_credentials

        token, self.voice_id = mistral_credentials(key)
        super().__init__(token, model_name, base_url or "https://api.mistral.ai/v1", **kwargs)
        self.headers["Authorization"] = f"Bearer {token}"

    @staticmethod
    def _decode(data: bytes) -> bytes:
        import io

        import av

        try:
            result = json.loads(data)
            if not isinstance(result, dict) or result.get("error") or result.get("code") not in (None, 0):
                raise ValueError
            audio = base64.b64decode(result["audio_data"], validate=True)
            if not audio or len(audio) > 20 * 1024 * 1024:
                raise ValueError
            with av.open(io.BytesIO(audio), format="mp3") as container:
                if next(container.decode(audio=0), None) is None:
                    raise ValueError
            return audio
        except (av.error.FFmpegError, KeyError, TypeError, ValueError, IndexError, EOFError):
            raise ValueError("Invalid Mistral speech audio") from None

    def tts(self, text: str, voice: str | None = None) -> Iterator[bytes]:
        from core.llm.mistral_auth import valid_voice_id

        voice = voice if voice is not None else self.voice_id
        if not valid_voice_id(voice):
            raise ValueError("Mistral speech requires a voice ID")
        text = self.normalize_text(text)
        if not self.model_name.strip() or not text.strip():
            raise ValueError("Mistral speech requires a model and text")
        payload = {"model": self.model_name.strip(), "input": text, "voice_id": voice, "response_format": "mp3", "stream": False}
        try:
            with model_http.post(append_path_segment(self.base_url, "audio/speech"), headers=self.headers, json=payload, timeout=60, stream=True, allow_redirects=False) as response:
                if response.status_code != 200:
                    raise ValueError("Mistral speech request failed")
                data = bytearray()
                for part in response.iter_content(65536):
                    data.extend(part)
                    if len(data) > 28 * 1024 * 1024:
                        raise ValueError("Mistral speech response is too large")
            yield self._decode(bytes(data))
        except requests.RequestException:
            raise ValueError("Mistral speech request failed") from None


class OpenAICompatibleTTS(HTTPBasedTTS):
    _FACTORY_NAME = "OpenAI-API-Compatible"

    def __init__(self, key: str | None, model_name: str, base_url: str | None = None, **kwargs: Any) -> None:
        from core.llm.model_meta import access_token, endpoint

        if not base_url or not model_name.strip():
            raise ValueError("A speech endpoint and model are required")
        endpoint(base_url)
        token = access_token(key or "")
        super().__init__(token, model_name, base_url)
        if token:
            self.headers["Authorization"] = "Bearer " + token

    def _default_voice(self) -> str:
        name = self.model_name.lower()
        if "cosyvoice" in name:
            return self.model_name + ":anna"
        if any(part in name for part in ("fishaudio", "fish-speech", "chattts", "gpt-sovits", "bert-vits2")):
            return "alex"
        return "alloy"

    def tts(self, text: str, voice: str | None = None) -> Iterator[bytes]:
        if not text.strip() or (voice is not None and not voice.strip()):
            raise ValueError("A non-empty speech request is required")
        payload = {**self._build_payload(text, voice or self._default_voice()), "response_format": "mp3", "stream": False}
        with (
            httpx.Client(timeout=60, follow_redirects=False, trust_env=False, transport=model_http.ModelTransport(allow_private=model_http.local_driver(self._FACTORY_NAME))) as client,
            client.stream("POST", self.base_url + "/audio/speech", json=payload, headers=self.headers) as response,
        ):
            if response.status_code != 200 or not response.headers.get("content-type", "").lower().startswith(("audio/", "application/octet-stream")):
                raise ValueError("Invalid compatible speech response")
            audio = bytearray()
            for chunk in response.iter_bytes():
                if len(audio) + len(chunk) > 20 * 1024 * 1024:
                    raise ValueError("Compatible speech response too large")
                audio.extend(chunk)
        if not audio:
            raise ValueError("Empty compatible speech response")
        yield bytes(audio)


class NewAPITTS(OpenAITTS):
    _FACTORY_NAME = "New API"

    def __init__(self, key: str, model_name: str, base_url: str = "") -> None:
        from core.llm import new_api

        token, base = new_api.connection(key, base_url)
        super().__init__(token, new_api.wire_name(model_name), base)
        self.headers["Authorization"] = "Bearer " + token

    def tts(self, text: str, voice: str = "alloy") -> Iterator[bytes]:
        payload = self._build_payload(self.normalize_text(text), voice)
        with (
            httpx.Client(timeout=60, follow_redirects=False, trust_env=False, transport=model_http.ModelTransport(allow_private=model_http.local_driver(self._FACTORY_NAME))) as client,
            client.stream("POST", self.base_url + "/audio/speech", json=payload, headers=self.headers) as response,
        ):
            if response.status_code != 200 or not response.headers.get("content-type", "").startswith(("audio/", "application/octet-stream")):
                raise ValueError("Invalid New API speech response")
            yield from response.iter_bytes()


class FuturMixTTS(OpenAITTS):
    _FACTORY_NAME = "FuturMix"

    def __init__(self, key: str, model_name: str = "tts-1", base_url: str | None = None) -> None:
        super().__init__(key, model_name, (base_url or "https://futurmix.ai/v1").rstrip("/"))


class SparkTTS(Base):
    _FACTORY_NAME = "XunFei Spark"
    STATUS_FIRST_FRAME = 0
    STATUS_CONTINUE_FRAME = 1
    STATUS_LAST_FRAME = 2

    def __init__(self, key, model_name, base_url=""):
        key = json.loads(key)
        self.APPID = key.get("spark_app_id", "xxxxxxx")
        self.APISecret = key.get("spark_api_secret", "xxxxxxx")
        self.APIKey = key.get("spark_api_key", "xxxxxx")
        self.model_name = model_name
        self.CommonArgs = {"app_id": self.APPID}
        self.audio_queue = queue.Queue()

    # 用来存储音频数据

    # 生成url
    def create_url(self):
        url = "wss://tts-api.xfyun.cn/v2/tts"
        now = datetime.now()
        date = format_date_time(mktime(now.timetuple()))
        signature_origin = "host: " + "ws-api.xfyun.cn" + "\n"
        signature_origin += "date: " + date + "\n"
        signature_origin += "GET " + "/v2/tts " + "HTTP/1.1"
        signature_sha = hmac.new(self.APISecret.encode("utf-8"), signature_origin.encode("utf-8"), digestmod=hashlib.sha256).digest()
        signature_sha = base64.b64encode(signature_sha).decode(encoding="utf-8")
        authorization_origin = 'api_key="%s", algorithm="%s", headers="%s", signature="%s"' % (self.APIKey, "hmac-sha256", "host date request-line", signature_sha)
        authorization = base64.b64encode(authorization_origin.encode("utf-8")).decode(encoding="utf-8")
        v = {"authorization": authorization, "date": date, "host": "ws-api.xfyun.cn"}
        url = url + "?" + urlencode(v)
        return url

    def tts(self, text):
        BusinessArgs = {"aue": "lame", "sfl": 1, "auf": "audio/L16;rate=16000", "vcn": self.model_name, "tte": "utf8"}
        Data = {"status": 2, "text": base64.b64encode(text.encode("utf-8")).decode("utf-8")}
        CommonArgs = {"app_id": self.APPID}
        audio_queue = self.audio_queue
        model_name = self.model_name

        class Callback:
            def __init__(self):
                self.audio_queue = audio_queue

            def on_message(self, ws, message):
                message = json.loads(message)
                code = message["code"]
                sid = message["sid"]
                audio = message["data"]["audio"]
                audio = base64.b64decode(audio)
                status = message["data"]["status"]
                if status == 2:
                    ws.close()
                if code != 0:
                    errMsg = message["message"]
                    raise Exception(f"sid:{sid} call error:{errMsg} code:{code}")
                else:
                    self.audio_queue.put(audio)

            def on_error(self, ws, error):
                raise Exception(error)

            def on_close(self, ws, close_status_code, close_msg):
                self.audio_queue.put(None)  # None is terminator

            def on_open(self, ws):
                def run(*args):
                    d = {"common": CommonArgs, "business": BusinessArgs, "data": Data}
                    ws.send(json.dumps(d))

                thread.start_new_thread(run, ())

        wsUrl = self.create_url()
        websocket.enableTrace(False)
        a = Callback()
        ws = websocket.WebSocketApp(wsUrl, on_open=a.on_open, on_error=a.on_error, on_close=a.on_close, on_message=a.on_message)
        status_code = 0
        ws.run_forever(sslopt={"cert_reqs": ssl.CERT_NONE})
        while True:
            audio_chunk = self.audio_queue.get()
            if audio_chunk is None:
                if status_code == 0:
                    raise Exception(f"Fail to access model({model_name}) using the provided credentials. **ERROR**: Invalid APPID, API Secret, or API Key.")
                else:
                    break
            status_code = 1
            yield audio_chunk


class XinferenceTTS(HTTPBasedTTS):
    _FACTORY_NAME = "Xinference"

    def __init__(self, key, model_name, **kwargs):
        base_url = kwargs.get("base_url", None)
        super().__init__(key, model_name, base_url)
        # Override headers to remove Authorization
        self.headers = {"accept": "application/json", "Content-Type": "application/json"}

    def _process_response(self, response):
        # Use chunk_size=1024 for processing response
        for chunk in response.iter_content(chunk_size=1024):
            if chunk:
                yield chunk

    def tts(self, text, voice="中文女", stream=True):
        text = self.normalize_text(text)
        payload = self._build_payload(text, voice)
        response = self._send_request("/audio/speech", payload, stream=stream)
        return self._process_response(response)


class OllamaTTS(HTTPBasedTTS):
    def __init__(self, key, model_name="ollama-tts", base_url="https://api.ollama.ai/v1"):
        if not base_url:
            base_url = "https://api.ollama.ai/v1"
        super().__init__(key, model_name, base_url)

    def tts(self, text, voice="standard-voice"):
        text = self.normalize_text(text)
        payload = self._build_payload(text, voice)
        response = self._send_request("/audio/tts", payload)
        return self._process_response(response)


class GPUStackTTS(HTTPBasedTTS):
    _FACTORY_NAME = "GPUStack"

    def __init__(self, key, model_name, **kwargs):
        base_url = kwargs.get("base_url", None)
        super().__init__(key, model_name, base_url)
        # Add accept header
        self.headers["accept"] = "application/json"

    def _process_response(self, response):
        # Use chunk_size=1024 for processing response
        for chunk in response.iter_content(chunk_size=1024):
            if chunk:
                yield chunk

    def tts(self, text, voice="Chinese Female", stream=True):
        text = self.normalize_text(text)
        payload = self._build_payload(text, voice)
        response = self._send_request("/audio/speech", payload, stream=stream)
        return self._process_response(response)


class SILICONFLOWTTS(HTTPBasedTTS):
    _FACTORY_NAME = "SILICONFLOW"

    def __init__(self, key, model_name="FunAudioLLM/CosyVoice2-0.5B", base_url="https://api.siliconflow.cn/v1"):
        if not base_url:
            base_url = "https://api.siliconflow.cn/v1"
        super().__init__(key, model_name, base_url)

    def _build_payload(self, text: str, voice: str, **kwargs: Any) -> dict[str, Any]:
        # Custom payload structure for SILICONFLOW
        return {
            "model": self.model_name,
            "input": text,
            "voice": f"{self.model_name}:{voice}",
            "response_format": "mp3",
            "sample_rate": 32000,
            "stream": True,
            "speed": 1,
            "gain": 0,
        }

    def tts(self, text, voice="anna"):
        text = self.normalize_text(text)
        payload = self._build_payload(text, voice)
        response = self._send_request("/audio/speech", payload)
        return self._process_response(response)


class DeepInfraTTS(OpenAITTS):
    _FACTORY_NAME = "DeepInfra"

    def __init__(self, key, model_name, base_url="https://api.deepinfra.com/v1/openai", **kwargs):
        if not base_url:
            base_url = "https://api.deepinfra.com/v1/openai"
        super().__init__(key, model_name, base_url, **kwargs)


class CometAPITTS(OpenAITTS):
    _FACTORY_NAME = "CometAPI"

    def __init__(self, key, model_name, base_url="https://api.cometapi.com/v1", **kwargs):
        if not base_url:
            base_url = "https://api.cometapi.com/v1"
        super().__init__(key, model_name, base_url, **kwargs)


class DeerAPITTS(OpenAITTS):
    _FACTORY_NAME = "DeerAPI"

    def __init__(self, key, model_name, base_url="https://api.deerapi.com/v1", **kwargs):
        if not base_url:
            base_url = "https://api.deerapi.com/v1"
        super().__init__(key, model_name, base_url, **kwargs)


class StepFunTTS(OpenAITTS):
    _FACTORY_NAME = "StepFun"
    _SUPPORTED_RESPONSE_FORMATS = {"wav", "mp3", "flac", "opus", "pcm"}

    def __init__(self, key, model_name, base_url="https://api.stepfun.com/v1", **kwargs):
        if not base_url:
            base_url = "https://api.stepfun.com/v1"
        self.default_voice = os.environ.get("STEPFUN_TTS_VOICE") or "cixingnansheng"
        super().__init__(key, model_name, base_url, **kwargs)

    def tts(self, text: str, voice: str | None = None, response_format: Literal["wav", "mp3", "flac", "opus", "pcm"] = "mp3") -> Iterator[bytes | int]:
        text = self.normalize_text(text)
        if response_format not in self._SUPPORTED_RESPONSE_FORMATS:
            raise ValueError(f"Unsupported response_format={response_format!r}. Supported: {sorted(self._SUPPORTED_RESPONSE_FORMATS)}")

        payload = {
            "model": self.model_name,
            "voice": voice or self.default_voice,
            "input": text,
            "response_format": response_format,
        }

        with (
            httpx.Client(transport=model_http.ModelTransport(), trust_env=False, timeout=60, follow_redirects=False) as client,
            client.stream("POST", append_path_segment(self.base_url, "audio/speech"), headers=self.headers, json=payload) as response,
        ):
            if response.status_code != 200:
                raise RuntimeError(f"StepFun TTS request failed (HTTP {response.status_code})")
            for chunk in response.iter_bytes():
                if chunk:
                    yield chunk

        yield num_tokens_from_string(text)


class RAGconTTS(Base):
    """
    RAGcon TTS Provider - routes through LiteLLM proxy

    Text-to-speech models routed through LiteLLM.
    Default Base URL: https://connect.ragcon.ai/v1
    """

    _FACTORY_NAME = "RAGcon"

    def __init__(self, key: str | None, model_name: str, base_url: str | None = None, **kwargs: Any) -> None:
        if not base_url:
            base_url = "https://connect.ragcon.com/v1"

        self.base_url = ensure_api_version(base_url)
        self.api_key = key
        self.model_name = model_name
        self.headers = {"accept": "application/json", "Content-Type": "application/json", "Authorization": f"Bearer {self.api_key}"}

    def tts(self, text: str, voice: str = "English Female", stream: bool = True) -> Iterator[bytes | int]:
        """
        Uses LiteLLM's /v1/audio/speech endpoint
        """

        payload = {"model": self.model_name, "input": text, "voice": voice}

        response = model_http.post(append_path_segment(self.base_url, "audio/speech"), headers=self.headers, json=payload, stream=stream, timeout=60)

        try:
            if response.status_code != 200:
                raise Exception(f"**Error**: {response.status_code}, {response.text}")

            for chunk in response.iter_content(chunk_size=1024):
                if chunk:
                    yield chunk
        finally:
            response.close()
