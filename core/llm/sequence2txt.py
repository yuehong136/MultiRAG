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
import base64
import io
import json
import os
import re
import threading
from abc import ABC
from typing import Any

import requests
from openai import NotFoundError, OpenAI, omit
from openai.lib.azure import AzureOpenAI

from common import model_http
from common.token_utils import num_tokens_from_string
from common.url_utils import append_path_segment, ensure_api_version
from core.llm import greenpt_endpoint
from core.llm.dashscope_transport import native_http_api_url


class Base(ABC):
    def __init__(self, key, model_name, **kwargs):
        """
        Abstract base class constructor.
        Parameters are not stored; initialization is left to subclasses.
        """
        pass

    def transcription(self, audio_path, **kwargs):
        with open(audio_path, "rb") as audio_file:
            transcription = self.client.audio.transcriptions.create(model=self.model_name, file=audio_file)
        return transcription.text.strip(), num_tokens_from_string(transcription.text.strip())

    def audio2base64(self, audio):
        if isinstance(audio, bytes):
            return base64.b64encode(audio).decode("utf-8")
        if isinstance(audio, io.BytesIO):
            return base64.b64encode(audio.getvalue()).decode("utf-8")
        raise TypeError("The input audio file should be in binary format.")


class GreenPTSeq2txt(Base):
    """Send the recording as a raw body. The listen API does not use multipart."""

    _FACTORY_NAME = "GreenPT"

    def __init__(self, key: str, model_name: str = "green-s", base_url: str | None = None, **kwargs: Any) -> None:
        if not key.strip() or not model_name.strip():
            raise ValueError("GreenPT speech requires an API key and a model")
        self.api_key = key.strip()
        self.model_name = model_name
        self.base_url = greenpt_endpoint(base_url)

    def transcription(self, audio_path: str | os.PathLike[str], **kwargs: Any) -> tuple[str, int]:
        params = {"model": self.model_name}
        for name, value in kwargs.items():
            if name == "language" and isinstance(value, str) and re.fullmatch("[A-Za-z]{2,8}(-[A-Za-z0-9]{1,8}){0,3}", value):
                params[name] = value
            elif name in {"detect_language", "punctuate", "smart_format", "diarize", "utterances", "paragraphs"} and isinstance(value, bool):
                params[name] = str(value).lower()
            else:
                raise ValueError("Unsupported GreenPT transcription option")
        suffix = os.path.splitext(audio_path)[1].lower()
        content_type = {
            ".wav": "audio/wav",
            ".mp3": "audio/mpeg",
            ".m4a": "audio/mp4",
            ".opus": "audio/opus",
            ".flac": "audio/flac",
            ".ogg": "audio/ogg",
            ".webm": "audio/webm",
            ".aac": "audio/aac",
            ".wma": "audio/wma",
        }.get(suffix, "application/octet-stream")
        try:
            with open(audio_path, "rb") as audio:
                if os.fstat(audio.fileno()).st_size == 0:
                    raise ValueError("A non-empty recording is required")
                with model_http.post(
                    append_path_segment(self.base_url, "listen"),
                    data=audio,
                    params=params,
                    headers={"Authorization": "Token " + self.api_key, "Content-Type": content_type},
                    timeout=120,
                    allow_redirects=False,
                ) as response:
                    if response.status_code != 200:
                        raise ValueError("GreenPT transcription request failed")
                    try:
                        transcript = response.json()["results"]["channels"][0]["alternatives"][0]["transcript"]
                    except (IndexError, KeyError, TypeError, ValueError, RecursionError):
                        raise ValueError("Invalid GreenPT transcription response") from None
        except (OSError, requests.RequestException):
            raise ValueError("GreenPT transcription request failed") from None
        if not isinstance(transcript, str) or not (text := transcript.strip()):
            raise ValueError("Invalid GreenPT transcription response")
        return text, num_tokens_from_string(text)


class RecordingsNotServed(ValueError):
    """The service has the model but does not transcribe recordings with it."""


class GPTSeq2txt(Base):
    _FACTORY_NAME = "OpenAI"

    def __init__(self, key: str | None, model_name: str = "whisper-1", base_url: str | None = "https://api.openai.com/v1", **kwargs: Any) -> None:
        if not base_url:
            base_url = "https://api.openai.com/v1"
        self.client = OpenAI(http_client=model_http.sdk_client(self._FACTORY_NAME), api_key=key, base_url=ensure_api_version(base_url))
        self.model_name = model_name

    def transcription(self, audio_path: Any, **kwargs: Any) -> tuple[str, int]:
        try:
            return super().transcription(audio_path, **kwargs)
        except NotFoundError as error:
            # OpenAI answers a model that takes live audio only, like gpt-live-transcribe, with "Invalid URL" and no
            # code; a model it does not have, with "model_not_found". Pushing the recording into a live session is no
            # way out: of 177 seconds sent at once it heard 34 and reported no error (2026-12-24).
            if self._FACTORY_NAME != "OpenAI" or error.code == "model_not_found":
                raise
            raise RecordingsNotServed(
                f"The model {self.model_name} takes no recordings at this service; it may transcribe live audio only. Choose a model for recordings, such as gpt-transcribe."
            ) from error

    def check_live(self, seconds: float = 25.0) -> bool:
        """Open a live session under the model's name and send no audio, which costs nothing."""
        late = threading.Event()
        with self.client.realtime.connect(extra_query={"intent": "transcription"}, websocket_connection_options={"open_timeout": seconds, "close_timeout": 2.0}) as connection:

            def give_up() -> None:
                late.set()
                connection.close()

            # The SDK reads without a limit: a service that is there and never answers would be waited for without end.
            timer = threading.Timer(seconds, give_up)
            timer.start()
            try:
                connection.session.update(session={"type": "transcription", "audio": {"input": {"transcription": {"model": self.model_name}}}})
                for event in connection:
                    if event.type == "error":
                        raise ValueError(event.error.message)
                    if event.type == "session.updated":
                        return True
            finally:
                timer.cancel()
        if late.is_set():
            raise TimeoutError("The service did not answer the session.")
        return False


class OpenAICompatibleSeq2txt(GPTSeq2txt):
    _FACTORY_NAME = "OpenAI-API-Compatible"

    def __init__(self, key: str | None, model_name: str, base_url: str | None = None, **kwargs: Any) -> None:
        from core.llm.model_meta import access_token, endpoint

        if not base_url:
            raise ValueError("An explicit transcription endpoint is required")
        self.base_url = ensure_api_version(base_url)
        if self._FACTORY_NAME == "OpenAI-API-Compatible":
            endpoint(base_url)
            key = access_token(key or "")
        self.model_name = model_name.strip()
        if not self.model_name:
            raise ValueError(f"{self._FACTORY_NAME} model is required")
        token = (key or "").strip()
        self._anonymous = not token
        # The SDK requires a key when constructing the client. Explicitly omit
        # the header on anonymous requests, including when OPENAI_API_KEY is set.
        self.client = OpenAI(
            api_key=token or self._FACTORY_NAME.lower(),
            base_url=self.base_url,
            http_client=model_http.sdk_client(self._FACTORY_NAME),
        )

    def transcription(self, audio_path: Any, **kwargs: Any) -> tuple[str, int]:
        params = kwargs.pop("params", {})
        if not isinstance(params, dict):
            raise ValueError(f"Invalid {self._FACTORY_NAME} parameters")
        fields: dict[str, str] = {}
        for name, value in {**params, **kwargs}.items():
            if not isinstance(name, str) or not name or len(name) > 128 or not name.isprintable() or '"' in name or "\\" in name:
                raise ValueError(f"Invalid {self._FACTORY_NAME} field")
            if name.lower() in {"model", "file", "text", "input", "stream", "audio", "api_key", "authorization", "base_url", "url", "region"}:
                raise ValueError(f"Reserved {self._FACTORY_NAME} field")
            if not isinstance(value, str | bool | int | float):
                raise ValueError(f"Invalid {self._FACTORY_NAME} value")
            fields[name] = value if isinstance(value, str) else json.dumps(value, allow_nan=False)
        if len(json.dumps(fields).encode()) > 65536:
            raise ValueError(f"{self._FACTORY_NAME} parameters are too large")
        with open(audio_path, "rb") as recording:
            if not 0 < os.fstat(recording.fileno()).st_size <= 20 * 1024 * 1024:
                raise ValueError(f"Invalid {self._FACTORY_NAME} recording size")
            result = self.client.audio.transcriptions.create(
                model=self.model_name,
                file=recording,
                extra_body=fields,
                extra_headers={"Authorization": omit} if self._anonymous else None,
            )
        if not isinstance(getattr(result, "text", None), str) or getattr(result, "error", None) or getattr(result, "code", 0) not in {None, 0}:
            raise ValueError(f"Invalid {self._FACTORY_NAME} transcript")
        text = result.text.strip()
        return text, num_tokens_from_string(text)


class MistralSeq2txt(OpenAICompatibleSeq2txt):
    _FACTORY_NAME = "Mistral"

    def __init__(self, key: str, model_name: str, base_url: str | None = None, **kwargs: Any) -> None:
        from core.llm.mistral_auth import mistral_credentials

        if "realtime" in model_name.lower():
            raise ValueError("A Mistral file transcription model is required")
        token, _ = mistral_credentials(key)
        super().__init__(token, model_name, base_url or "https://api.mistral.ai/v1", **kwargs)
        self.client.timeout = 60
        self.client.max_retries = 0

    def transcription(self, audio_path: Any, **kwargs: Any) -> tuple[str, int]:
        from openai import APIError

        params = kwargs.pop("params", {})
        if not isinstance(params, dict):
            raise ValueError("Invalid Mistral parameters")
        fields = {**params, **kwargs}
        if "file_base64" in fields:
            raise ValueError("Reserved Mistral field")
        timestamps = fields.get("timestamp_granularities")
        if isinstance(timestamps, list) and all(item in ("segment", "word") for item in timestamps):
            fields["timestamp_granularities"] = json.dumps(timestamps, separators=(",", ":"))
        try:
            return super().transcription(audio_path, params=fields)
        except APIError:
            raise ValueError("Mistral transcription failed") from None


class FunASRSeq2txt(OpenAICompatibleSeq2txt):
    _FACTORY_NAME = "FunASR"

    def __init__(self, key: str | None, model_name: str = "sensevoice", base_url: str | None = None, **kwargs: Any) -> None:
        super().__init__(key, model_name, base_url or "http://localhost:8000/v1", **kwargs)


class NewAPISeq2txt(GPTSeq2txt):
    _FACTORY_NAME = "New API"

    def __init__(self, key: str, model_name: str = "whisper-1", base_url: str = "", **kwargs: Any) -> None:
        from core.llm import new_api

        self.model_name = new_api.wire_name(model_name)
        self.client = new_api.sync_client(key, base_url)


class FuturMixSeq2txt(GPTSeq2txt):
    _FACTORY_NAME = "FuturMix"

    def __init__(self, key: str, model_name: str = "whisper-1", base_url: str | None = None, **kwargs: Any) -> None:
        super().__init__(key, model_name, base_url=base_url or "https://futurmix.ai/v1", **kwargs)


class StepFunSeq2txt(GPTSeq2txt):
    _FACTORY_NAME = "StepFun"

    def __init__(self, key, model_name="step-asr", lang="Chinese", base_url="https://api.stepfun.com/v1", **kwargs):
        if not base_url:
            base_url = "https://api.stepfun.com/v1"
        super().__init__(key, model_name=model_name, base_url=base_url, **kwargs)


class QWenSeq2txt(Base):
    _FACTORY_NAME = "Tongyi-Qianwen"

    def __init__(self, key: str, model_name: str = "qwen3-asr-flash", **kwargs: Any) -> None:
        self.api_key = key
        self._dashscope_http_api_url = native_http_api_url(kwargs.get("base_url"))
        self.model_name = model_name

    def transcription(self, audio_path: str) -> tuple[str, int]:
        if self.model_name.startswith("fun-asr-flash"):
            from core.llm.fun_asr_flash import transcribe

            return transcribe(self.api_key, self._dashscope_http_api_url, self.model_name, audio_path)

        import dashscope

        if audio_path.startswith("http"):
            audio_input = audio_path
        else:
            audio_input = f"file://{audio_path}"

        messages = [{"role": "system", "content": [{"text": ""}]}, {"role": "user", "content": [{"audio": audio_input}]}]

        resp = dashscope.MultiModalConversation.call(
            model=self.model_name, api_key=self.api_key, base_address=self._dashscope_http_api_url, messages=messages, result_format="message", asr_options={"enable_lid": True, "enable_itn": False}
        )

        try:
            text = resp["output"]["choices"][0]["message"].content[0]["text"]
        except Exception as e:
            text = "**ERROR**: " + str(e)
        return text, num_tokens_from_string(text)

    def stream_transcription(self, audio_path: str) -> Any:
        if self.model_name.startswith("fun-asr-flash"):
            from core.llm.fun_asr_flash import stream_transcription

            yield from stream_transcription(self.api_key, self._dashscope_http_api_url, self.model_name, audio_path)
            return

        import dashscope

        if audio_path.startswith("http"):
            audio_input = audio_path
        else:
            audio_input = f"file://{audio_path}"

        messages = [{"role": "system", "content": [{"text": ""}]}, {"role": "user", "content": [{"audio": audio_input}]}]

        stream = dashscope.MultiModalConversation.call(
            model=self.model_name,
            api_key=self.api_key,
            base_address=self._dashscope_http_api_url,
            messages=messages,
            result_format="message",
            stream=True,
            asr_options={"enable_lid": True, "enable_itn": False},
        )

        full = ""
        for chunk in stream:
            try:
                piece = chunk["output"]["choices"][0]["message"].content[0]["text"]
                full = piece
                yield {"event": "delta", "text": piece}
            except Exception as e:
                yield {"event": "error", "text": str(e)}

        yield {"event": "final", "text": full}


class AzureSeq2txt(Base):
    _FACTORY_NAME = "Azure-OpenAI"

    def __init__(self, key, model_name, lang="Chinese", **kwargs):
        self.client = AzureOpenAI(http_client=model_http.sdk_client(self._FACTORY_NAME), api_key=key, azure_endpoint=kwargs["base_url"], api_version="2024-02-01")
        self.model_name = model_name
        self.lang = lang


class XinferenceSeq2txt(Base):
    _FACTORY_NAME = "Xinference"

    def __init__(self, key: str | None, model_name: str = "whisper-small", **kwargs: Any) -> None:
        self.base_url = ensure_api_version(kwargs.get("base_url"))
        self.model_name = model_name
        self.key = key

    def transcription(self, audio: Any, language: str = "zh", prompt: str | None = None, response_format: str = "json", temperature: float | None = None) -> tuple[str, int]:
        if isinstance(audio, str):
            with open(audio, "rb") as audio_file:
                audio_data = audio_file.read()
            audio_file_name = audio.split("/")[-1]
        else:
            audio_data = audio
            audio_file_name = "audio.wav"

        payload: dict[str, Any] = {"model": self.model_name, "language": language, "prompt": prompt, "response_format": response_format}
        if temperature is not None:
            payload["temperature"] = temperature

        files = {"file": (audio_file_name, audio_data, "audio/wav")}

        try:
            response = model_http.post(append_path_segment(self.base_url, "audio/transcriptions"), allow_private=True, files=files, data=payload, timeout=60)
            response.raise_for_status()
            result = response.json()

            if "text" in result:
                transcription_text = result["text"].strip()
                return transcription_text, num_tokens_from_string(transcription_text)
            else:
                return "**ERROR**: Failed to retrieve transcription.", 0

        except requests.exceptions.RequestException as e:
            return f"**ERROR**: {e!s}", 0


class TencentCloudSeq2txt(Base):
    _FACTORY_NAME = "Tencent Cloud"

    def __init__(self, key: str, model_name: str = "16k_zh", base_url: str | None = "https://asr.tencentcloudapi.com") -> None:
        from tencentcloud.asr.v20190614 import asr_client
        from tencentcloud.common import credential

        credentials = json.loads(key)
        if not isinstance(credentials, dict):
            raise ValueError("Tencent Cloud requires a credential object")
        # The Web form supplies TencentCloud_*, earlier server registrations use tencent_cloud_*.
        prefix = "TencentCloud" if "TencentCloud_sid" in credentials or "TencentCloud_sk" in credentials else "tencent_cloud"
        sid = credentials.get(f"{prefix}_sid")
        sk = credentials.get(f"{prefix}_sk")
        if not isinstance(sid, str) or not sid.strip() or not isinstance(sk, str) or not sk.strip():
            raise ValueError("Tencent Cloud requires a secret ID and key")
        cred = credential.Credential(sid, sk)
        self.client = asr_client.AsrClient(cred, "")
        self.model_name = model_name

    def transcription(self, audio: str | os.PathLike[str] | bytes | io.BytesIO, max_retries: int = 60, retry_interval: float = 5.0) -> tuple[str, int]:
        import time

        from tencentcloud.asr.v20190614 import models
        from tencentcloud.common.exception.tencent_cloud_sdk_exception import (
            TencentCloudSDKException,
        )

        if isinstance(audio, str | os.PathLike):
            with open(audio, "rb") as recording:
                audio = recording.read()
        b64 = self.audio2base64(audio)
        try:
            req = models.CreateRecTaskRequest()
            params = {
                "EngineModelType": self.model_name,
                "ChannelNum": 1,
                "ResTextFormat": 0,
                "SourceType": 1,
                "Data": b64,
            }
            req.from_json_string(json.dumps(params))
            resp = self.client.CreateRecTask(req)

            # loop query
            req = models.DescribeTaskStatusRequest()
            params = {"TaskId": resp.Data.TaskId}
            req.from_json_string(json.dumps(params))
            retries = 0
            while retries < max_retries:
                resp = self.client.DescribeTaskStatus(req)
                if resp.Data.StatusStr == "success":
                    text = re.sub(r"\[\d+:\d+\.\d+,\d+:\d+\.\d+\]\s*", "", resp.Data.Result).strip()
                    return text, num_tokens_from_string(text)
                elif resp.Data.StatusStr == "failed":
                    return (
                        "**ERROR**: Failed to retrieve speech recognition results.",
                        0,
                    )
                else:
                    time.sleep(retry_interval)
                    retries += 1
            return "**ERROR**: Max retries exceeded. Task may still be processing.", 0

        except TencentCloudSDKException as e:
            return "**ERROR**: " + str(e), 0
        except Exception as e:
            return "**ERROR**: " + str(e), 0


class GPUStackSeq2txt(Base):
    _FACTORY_NAME = "GPUStack"

    def __init__(self, key: str | None, model_name: str, base_url: str | None) -> None:
        if not base_url:
            raise ValueError("url cannot be None")
        self.base_url = ensure_api_version(base_url)
        self.client = OpenAI(http_client=model_http.sdk_client(self._FACTORY_NAME), api_key=key, base_url=self.base_url)
        self.model_name = model_name
        self.key = key


class GiteeSeq2txt(Base):
    _FACTORY_NAME = "GiteeAI"

    def __init__(self, key: str | None, model_name: str = "whisper-1", base_url: str | None = "https://ai.gitee.com/v1/", **kwargs: Any) -> None:
        if not base_url:
            base_url = "https://ai.gitee.com/v1/"
        self.client = OpenAI(http_client=model_http.sdk_client(self._FACTORY_NAME), api_key=key, base_url=ensure_api_version(base_url))
        self.model_name = model_name


class DeepInfraSeq2txt(Base):
    _FACTORY_NAME = "DeepInfra"

    def __init__(self, key: str | None, model_name: str, base_url: str | None = "https://api.deepinfra.com/v1/openai", **kwargs: Any) -> None:
        if not base_url:
            base_url = "https://api.deepinfra.com/v1/openai"

        self.client = OpenAI(http_client=model_http.sdk_client(self._FACTORY_NAME), api_key=key, base_url=ensure_api_version(base_url))
        self.model_name = model_name


class CometAPISeq2txt(Base):
    _FACTORY_NAME = "CometAPI"

    def __init__(self, key: str | None, model_name: str = "whisper-1", base_url: str | None = "https://api.cometapi.com/v1", **kwargs: Any) -> None:
        if not base_url:
            base_url = "https://api.cometapi.com/v1"
        self.client = OpenAI(http_client=model_http.sdk_client(self._FACTORY_NAME), api_key=key, base_url=ensure_api_version(base_url))
        self.model_name = model_name


class DeerAPISeq2txt(Base):
    _FACTORY_NAME = "DeerAPI"

    def __init__(self, key: str | None, model_name: str = "whisper-1", base_url: str | None = "https://api.deerapi.com/v1", **kwargs: Any) -> None:
        if not base_url:
            base_url = "https://api.deerapi.com/v1"
        self.client = OpenAI(http_client=model_http.sdk_client(self._FACTORY_NAME), api_key=key, base_url=ensure_api_version(base_url))
        self.model_name = model_name


class ZhipuSeq2txt(Base):
    _FACTORY_NAME = "ZHIPU-AI"

    def __init__(self, key, model_name="glm-asr", base_url="https://open.bigmodel.cn/api/paas/v4", **kwargs):
        if not base_url:
            base_url = "https://open.bigmodel.cn/api/paas/v4"
        self.base_url = base_url
        self.api_key = key
        self.model_name = model_name
        self.gen_conf = kwargs.get("gen_conf", {})
        self.stream = kwargs.get("stream", False)

    def _convert_to_wav(self, input_path):
        """将音频文件转换为 wav 格式（如果需要）"""
        import tempfile

        ext = os.path.splitext(input_path)[1].lower()
        if ext in [".wav", ".mp3"]:
            return input_path
        fd, out_path = tempfile.mkstemp(suffix=".wav")
        os.close(fd)
        try:
            import ffmpeg
            import imageio_ffmpeg as ffmpeg_exe

            ffmpeg_path = ffmpeg_exe.get_ffmpeg_exe()
            (ffmpeg.input(input_path).output(out_path, ar=16000, ac=1).overwrite_output().run(cmd=ffmpeg_path, quiet=True))
            return out_path
        except Exception as e:
            raise RuntimeError(f"audio convert failed: {e}")

    def transcription(self, audio_path: str) -> tuple[str, int]:
        payload = {
            "model": self.model_name,
            "temperature": str(self.gen_conf.get("temperature", 0.75)) or "0.75",
            "stream": self.stream,
        }

        headers = {"Authorization": f"Bearer {self.api_key}"}
        converted = self._convert_to_wav(audio_path)

        with open(converted, "rb") as audio_file:
            files = {"file": audio_file}

            try:
                response = model_http.post(
                    url=f"{self.base_url}/audio/transcriptions",
                    data=payload,
                    files=files,
                    headers=headers,
                    timeout=60,
                )
                body = response.json()
                if response.status_code == 200:
                    full_content = body["text"]
                    return full_content, num_tokens_from_string(full_content)
                else:
                    error = body["error"]
                    return f"**ERROR**: code: {error['code']}, message: {error['message']}", 0
            except Exception as e:
                return "**ERROR**: " + str(e), 0


class RAGconSeq2txt(Base):
    """
    RAGcon Sequence2Text Provider - routes through LiteLLM proxy

    Speech-to-text models routed through LiteLLM.
    Default Base URL: https://connect.ragcon.com/v1
    """

    _FACTORY_NAME = "RAGcon"

    def __init__(self, key: str | None, model_name: str, base_url: str | None = None, lang: str = "English", **kwargs: Any) -> None:
        # Use provided base_url or fallback to default
        if not base_url:
            base_url = "https://connect.ragcon.com/v1"

        self.base_url = ensure_api_version(base_url)
        self.model_name = model_name
        self.key = key
        self.lang = lang

        self.client = OpenAI(http_client=model_http.sdk_client(self._FACTORY_NAME), api_key=key, base_url=self.base_url)

    def transcription(self, audio_path, **kwargs):
        """
        Transcribe audio file using RAGcon's OpenAI-compatible API.
        Uses Whisper's automatic language detection for German and English audio.

        Args:
            audio_path: Path to the audio file
            **kwargs: Additional parameters (currently unused but maintained for compatibility)

        Returns:
            tuple: (transcribed_text, token_count)
        """
        with open(audio_path, "rb") as audio_file:
            # Call RAGcon API - Whisper will auto-detect language
            transcription = self.client.audio.transcriptions.create(model=self.model_name, file=audio_file)

        # Return text and token count
        text = transcription.text.strip()
        return text, num_tokens_from_string(text)
