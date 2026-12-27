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
import json
import logging
import os
import re
import tempfile
from abc import ABC
from collections.abc import AsyncIterator
from contextlib import aclosing, closing
from copy import deepcopy
from io import BytesIO
from pathlib import Path
from typing import Any

import requests
from openai import AsyncOpenAI, OpenAI
from openai.lib.azure import AsyncAzureOpenAI, AzureOpenAI

from common.aimlapi_utils import model_client_options
from common.misc_utils import thread_pool_exec
from common.token_utils import num_tokens_from_string, total_token_count_from_response
from common.url_utils import append_path_segment, ensure_api_version, strip_trailing_segment
from common.volc_auth import decode_volc_key
from core.llm import HUNYUAN_URLS, aimlapi_endpoint
from core.llm.azure_auth import resolve_azure_credentials
from core.llm.dashscope_transport import native_http_api_url
from core.llm.model_policies import apply_claude_sampling_policy
from core.llm.openrouter_auth import decode_openrouter_key
from core.llm.tool_decorator import resolve_tool_binding
from core.llm.vertex_auth import vertex_credentials, vertex_request_error
from core.nlp import is_english
from core.prompts.generator import vision_llm_describe_prompt


class Base(ABC):
    def __init__(self, **kwargs: Any) -> None:
        # Configure retry parameters
        self.max_retries = kwargs.get("max_retries", int(os.environ.get("LLM_MAX_RETRIES", 5)))
        self.base_delay = kwargs.get("retry_interval", float(os.environ.get("LLM_BASE_DELAY", 2.0)))
        self.max_rounds = kwargs.get("max_rounds", 5)
        self.is_tools = False
        self.tools = []
        self.toolcall_sessions = {}
        self.extra_body = None
        self._tool_chat_model: Any = None
        self._tool_chat_model_factory = kwargs.get("_tool_chat_model_factory")

    def bind_tools(self, toolcall_session: Any = None, tools: list[Any] | None = None) -> None:
        binding = resolve_tool_binding(toolcall_session, tools)
        if binding is None:
            return
        toolcall_session, tools = binding
        if not tools and self._tool_chat_model is None:
            self.is_tools = False
            return
        if self._tool_chat_model is None:
            if self._tool_chat_model_factory is None:
                raise ValueError("Native tools are not configured for this vision model")
            self._tool_chat_model = self._tool_chat_model_factory()
        self._tool_chat_model.bind_tools(toolcall_session, tools)
        self.is_tools = self._tool_chat_model.is_tools

    async def _tool_messages(self, history: list[dict[str, Any]], images: Any, video_bytes: bytes | None, filename: str) -> list[dict[str, Any]]:
        if video_bytes:
            frames = await thread_pool_exec(self._video_frames_to_image_bytes, video_bytes, filename)
            existing_images = images if isinstance(images, list) else [images] if images else []
            images = [*existing_images, *frames]
        # Use the common OpenAI image representation; Ollama's chat backend then
        # converts it to native image fields. Never mutate the caller's history.
        return Base._form_history(self, "", deepcopy(history), images)

    async def async_chat_with_tools(
        self, system: str, history: list[dict[str, Any]], gen_conf: dict[str, Any], images: Any = None, video_bytes: bytes | None = None, filename: str = "", **kwargs: Any
    ) -> tuple[str, int]:
        gen_conf = deepcopy(gen_conf) if gen_conf is not None else {}
        messages = await self._tool_messages(history, images, video_bytes, filename)
        return await self._tool_chat_model.async_chat_with_tools(system, messages, gen_conf)

    async def async_chat_streamly_with_tools(
        self, system: str, history: list[dict[str, Any]], gen_conf: dict[str, Any], images: Any = None, video_bytes: bytes | None = None, filename: str = "", **kwargs: Any
    ) -> AsyncIterator[str | int]:
        gen_conf = deepcopy(gen_conf) if gen_conf is not None else {}
        messages = await self._tool_messages(history, images, video_bytes, filename)
        async with aclosing(self._tool_chat_model.async_chat_streamly_with_tools(system, messages, gen_conf)) as stream:
            async for item in stream:
                yield item

    def describe(self, image):
        raise NotImplementedError("Please implement encode method!")

    def describe_with_prompt(self, image, prompt=None):
        raise NotImplementedError("Please implement encode method!")

    def _form_history(self, system, history, images=None):
        hist = []
        if system:
            hist.append({"role": "system", "content": system})
        for h in history:
            if images and h["role"] == "user":
                h["content"] = self._image_prompt(h["content"], images)
                images = []
            hist.append(h)
        return hist

    @staticmethod
    def _blob_to_data_url(blob, mime_type="image/png"):
        if isinstance(blob, str):
            blob = blob.strip()
            if blob.startswith("data:") or blob.startswith("http://") or blob.startswith("https://") or blob.startswith("file://"):
                return blob
            return f"data:{mime_type};base64,{blob}"
        if isinstance(blob, BytesIO):
            blob = blob.getvalue()
        if isinstance(blob, memoryview):
            blob = blob.tobytes()
        if isinstance(blob, bytearray):
            blob = bytes(blob)
        if isinstance(blob, bytes):
            b64 = base64.b64encode(blob).decode("utf-8")
            return f"data:{mime_type};base64,{b64}"
        return None

    def _normalize_image(self, image):
        if isinstance(image, dict):
            inline_data = image.get("inline_data")
            if isinstance(inline_data, dict):
                mime = inline_data.get("mime_type") or "image/png"
                data_url = self._blob_to_data_url(inline_data.get("data"), mime)
                if data_url:
                    return data_url

            image_url = image.get("image_url")
            if isinstance(image_url, dict):
                data_url = self._blob_to_data_url(image_url.get("url"), image.get("mime_type") or "image/png")
                if data_url:
                    return data_url
            if isinstance(image_url, str):
                data_url = self._blob_to_data_url(image_url, image.get("mime_type") or "image/png")
                if data_url:
                    return data_url

            if "url" in image:
                data_url = self._blob_to_data_url(image.get("url"), image.get("mime_type") or "image/png")
                if data_url:
                    return data_url

            mime = image.get("mime_type") or image.get("media_type") or "image/png"
            for key in ("blob", "data"):
                if key in image:
                    data_url = self._blob_to_data_url(image.get(key), mime)
                    if data_url:
                        return data_url

        if isinstance(image, (bytes, bytearray, memoryview, BytesIO)):
            return self.image2base64(image)
        if isinstance(image, str):
            return self._blob_to_data_url(image, "image/png")
        return self.image2base64(image)

    def _image_prompt(self, text, images):
        if not images:
            return text

        if isinstance(images, str) or "bytes" in type(images).__name__:
            images = [images]

        pmpt = [{"type": "text", "text": text}]
        for img in images:
            try:
                pmpt.append({"type": "image_url", "image_url": {"url": self._normalize_image(img)}})
            except Exception:
                logging.warning("[%s] Skip invalid image input in request payload.", self.__class__.__name__)
                continue
        return pmpt

    @staticmethod
    def _extract_text_from_content(content: Any) -> str:
        if isinstance(content, str):
            return content.strip()
        if isinstance(content, list):
            texts = []
            for block in content:
                if not isinstance(block, dict):
                    continue
                if block.get("type") in {"text", "input_text"} and block.get("text"):
                    texts.append(str(block["text"]))
                elif "text" in block and isinstance(block.get("text"), (str, int, float)):
                    texts.append(str(block["text"]))
            return "\n".join(texts).strip()
        return ""

    def _resolve_video_prompt(
        self,
        system: str | None,
        history: list[dict[str, Any]] | None,
        **kwargs: Any,
    ) -> str:
        prompt = kwargs.get("video_prompt") or kwargs.get("prompt")
        if isinstance(prompt, str) and prompt.strip():
            return prompt.strip()

        for message in reversed(history or []):
            if message.get("role") != "user":
                continue
            text = self._extract_text_from_content(message.get("content"))
            if text:
                return text

        if isinstance(system, str) and system.strip():
            return system.strip()

        return "Please summarize this video in proper sentences."

    @staticmethod
    def _video_frames_to_image_bytes(video_bytes: bytes, filename: str = "") -> list[bytes]:
        import cv2

        suffix = Path(filename).suffix or ".mp4"
        tmp_path: str | None = None
        capture: Any | None = None
        try:
            with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
                tmp.write(video_bytes)
                tmp_path = tmp.name

            capture = cv2.VideoCapture(tmp_path)
            frame_count = int(capture.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
            frames = []
            for frame_ratio in (0.1, 0.5, 0.9):
                if frame_count > 1:
                    frame_index = min(frame_count - 1, max(0, int(frame_count * frame_ratio)))
                    capture.set(cv2.CAP_PROP_POS_FRAMES, frame_index)
                ok, frame = capture.read()
                if not ok or frame is None:
                    raise RuntimeError("Failed to extract a frame from video.")
                ok, encoded = cv2.imencode(".jpg", frame)
                if not ok:
                    raise RuntimeError("Failed to encode video frame.")
                frames.append(encoded.tobytes())
                if frame_count == 1:
                    # Every requested position denotes the same decoded frame.
                    return frames * 3
            return frames
        finally:
            if capture is not None:
                capture.release()
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except Exception:
                    logging.warning("[%s] Failed to cleanup temp video file: %s", Base.__name__, tmp_path)

    async def _describe_video_frame(
        self,
        video_bytes: bytes,
        filename: str,
        prompt: str,
    ) -> tuple[str, int]:
        frames = await thread_pool_exec(self._video_frames_to_image_bytes, video_bytes, filename)
        video_prompt = f"The attached images are representative frames sampled from a video in chronological order. Summarize the visible video content based on these frames.\n\n{prompt}"
        response = await self.async_client.chat.completions.create(
            model=self.model_name,
            messages=self.vision_llm_prompt(frames, video_prompt),
            extra_body=self.extra_body,
        )
        if not response.choices:
            raise ValueError("LLM returned empty response")
        return response.choices[0].message.content.strip(), total_token_count_from_response(response)

    def _chat_extra_body(self, gen_conf: dict[str, Any] | None) -> dict[str, Any] | None:
        return self.extra_body

    async def async_chat(
        self,
        system: str | None,
        history: list[dict[str, Any]],
        gen_conf: dict[str, Any],
        images: Any = None,
        video_bytes: bytes | None = None,
        filename: str = "",
        **kwargs: Any,
    ) -> tuple[str, int]:
        try:
            if video_bytes:
                prompt = self._resolve_video_prompt(system, history, **kwargs)
                return await self._describe_video_frame(video_bytes, filename, prompt)

            response = await self.async_client.chat.completions.create(
                model=self.model_name,
                messages=self._form_history(system, history, images),
                extra_body=self._chat_extra_body(gen_conf),
            )
            return response.choices[0].message.content.strip(), response.usage.total_tokens
        except Exception as e:
            return "**ERROR**: " + str(e), 0

    async def async_chat_streamly(self, system: str | None, history: list[dict[str, Any]], gen_conf: dict[str, Any], images: Any = None, **kwargs: Any) -> AsyncIterator[str | int]:
        ans = ""
        tk_count = 0
        try:
            response = await self.async_client.chat.completions.create(
                model=self.model_name,
                messages=self._form_history(system, history, images),
                stream=True,
                extra_body=self._chat_extra_body(gen_conf),
            )
            async with response:
                async for resp in response:
                    if not resp.choices:
                        continue
                    choice = resp.choices[0]
                    finish_reason = getattr(choice, "finish_reason", "")
                    token_count = total_token_count_from_response(resp)
                    if token_count:
                        tk_count = token_count
                    delta = getattr(choice.delta, "content", "") or ""
                    if not delta:
                        continue
                    ans = delta
                    if finish_reason == "length":
                        ans += "...\nFor the content length reason, it stopped, continue?" if is_english([ans]) else "······\n由于长度的原因，回答被截断了，要继续吗？"
                    yield ans
        except Exception as e:
            yield ans + "\n**ERROR**: " + str(e)

        yield tk_count

    @staticmethod
    def image2base64_rawvalue(self, image):
        # Return a base64 string without data URL header
        if isinstance(image, bytes):
            b64 = base64.b64encode(image).decode("utf-8")
            return b64
        if isinstance(image, BytesIO):
            data = image.getvalue()
            b64 = base64.b64encode(data).decode("utf-8")
            return b64
        with BytesIO() as buffered:
            try:
                image.save(buffered, format="JPEG")
            except Exception:
                # reset buffer before saving PNG
                buffered.seek(0)
                buffered.truncate()
                image.save(buffered, format="PNG")
            data = buffered.getvalue()
            b64 = base64.b64encode(data).decode("utf-8")
        return b64

    @staticmethod
    def image2base64(image):
        # Return a data URL with the correct MIME to avoid provider mismatches
        if isinstance(image, bytes):
            # Best-effort magic number sniffing
            mime = "image/png"
            if len(image) >= 2 and image[0] == 0xFF and image[1] == 0xD8:
                mime = "image/jpeg"
            b64 = base64.b64encode(image).decode("utf-8")
            return f"data:{mime};base64,{b64}"
        if isinstance(image, BytesIO):
            data = image.getvalue()
            mime = "image/png"
            if len(data) >= 2 and data[0] == 0xFF and data[1] == 0xD8:
                mime = "image/jpeg"
            b64 = base64.b64encode(data).decode("utf-8")
            return f"data:{mime};base64,{b64}"
        with BytesIO() as buffered:
            fmt = "jpeg"
            try:
                image.save(buffered, format="JPEG")
            except Exception:
                # reset buffer before saving PNG
                buffered.seek(0)
                buffered.truncate()
                image.save(buffered, format="PNG")
                fmt = "png"
            data = buffered.getvalue()
            b64 = base64.b64encode(data).decode("utf-8")
            mime = f"image/{fmt}"
        return f"data:{mime};base64,{b64}"

    def prompt(self, b64):
        return [
            {
                "role": "user",
                "content": self._image_prompt(
                    "请用中文详细描述一下图中的内容，比如时间，地点，人物，事情，人物心情等，如果有数据请提取出数据。"
                    if self.lang.lower() == "chinese"
                    else "Please describe the content of this picture, like where, when, who, what happen. If it has number data, please extract them out.",
                    b64,
                ),
            }
        ]

    def vision_llm_prompt(self, b64, prompt=None):
        return [{"role": "user", "content": self._image_prompt(prompt if prompt else vision_llm_describe_prompt(), b64)}]


class BedrockCV(Base):
    _FACTORY_NAME = "Bedrock"

    def __init__(self, key: str, model_name: str, lang: str = "Chinese", **kwargs: Any) -> None:
        self.model_name = model_name if model_name.startswith("bedrock/") else f"bedrock/{model_name}"
        self.lang = lang
        self._parse_credentials(key)
        super().__init__(**kwargs)

    def _parse_credentials(self, key: str) -> None:
        try:
            credentials = json.loads(key)
        except (ValueError, TypeError) as exc:
            raise ValueError("Bedrock key must be a JSON object with auth_mode, bedrock_region and AWS credential fields") from exc
        if not isinstance(credentials, dict):
            raise ValueError("Bedrock key must be a JSON object with auth_mode, bedrock_region and AWS credential fields")
        self.auth_mode = credentials.get("auth_mode") or ""
        self.aws_region = credentials.get("bedrock_region") or "us-east-1"
        self.aws_ak = credentials.get("bedrock_ak") or ""
        self.aws_sk = credentials.get("bedrock_sk") or ""
        self.aws_role_arn = credentials.get("aws_role_arn") or ""
        if self.auth_mode == "access_key_secret" and (not self.aws_ak or not self.aws_sk):
            raise ValueError("Bedrock access_key_secret requires bedrock_ak and bedrock_sk")
        if self.auth_mode == "iam_role" and not self.aws_role_arn:
            raise ValueError("Bedrock iam_role requires aws_role_arn")
        if self.auth_mode not in {"", "default", "assume_role", "access_key_secret", "iam_role"}:
            raise ValueError("Unsupported Bedrock auth_mode")

    def _get_aws_creds(self) -> dict[str, str]:
        if self.auth_mode == "access_key_secret":
            return {"aws_region_name": self.aws_region, "aws_access_key_id": self.aws_ak, "aws_secret_access_key": self.aws_sk}
        if self.auth_mode == "iam_role":
            import boto3

            with closing(boto3.client("sts", region_name=self.aws_region)) as client:
                response = client.assume_role(RoleArn=self.aws_role_arn, RoleSessionName="BedrockCVSession")
            credentials = response["Credentials"]
            return {
                "aws_region_name": self.aws_region,
                "aws_access_key_id": credentials["AccessKeyId"],
                "aws_secret_access_key": credentials["SecretAccessKey"],
                "aws_session_token": credentials["SessionToken"],
            }
        return {"aws_region_name": self.aws_region}

    def describe_with_prompt(self, image: Any, prompt: str | None = None) -> tuple[str, int]:
        import litellm

        response = litellm.completion(model=self.model_name, messages=self.vision_llm_prompt(self._normalize_image(image), prompt), timeout=60, **self._get_aws_creds())
        if not response.choices or not isinstance(response.choices[0].message.content, str) or not response.choices[0].message.content.strip():
            raise ValueError("Bedrock vision returned an empty response")
        return response.choices[0].message.content.strip(), total_token_count_from_response(response)

    def describe(self, image: Any) -> tuple[str, int]:
        return self.describe_with_prompt(image)


class GptV4(Base):
    _FACTORY_NAME = "OpenAI"

    def __init__(self, key: str | None, model_name: str = "gpt-4-vision-preview", lang: str = "Chinese", base_url: str | None = "https://api.openai.com/v1", **kwargs: Any) -> None:
        if not base_url:
            base_url = "https://api.openai.com/v1"
        self.api_key = key
        base_url = ensure_api_version(base_url)
        attributed = getattr(self, "_FACTORY_NAME", None) == "aimlapi.com"
        options = model_client_options(base_url) if attributed and base_url else {}
        async_options = model_client_options(base_url, asynchronous=True) if attributed and base_url else {}
        self.client = OpenAI(api_key=key, base_url=base_url, **options)
        self.async_client = AsyncOpenAI(api_key=key, base_url=base_url, **async_options)
        self.model_name = model_name
        self.lang = lang
        super().__init__(**kwargs)

    def describe(self, image: Any) -> tuple[str, int]:
        b64 = self.image2base64(image)
        res = self.client.chat.completions.create(model=self.model_name, messages=self.prompt(b64), extra_body=self.extra_body)
        if not res.choices:
            raise ValueError("LLM returned empty response")
        return res.choices[0].message.content.strip(), total_token_count_from_response(res)

    def describe_with_prompt(self, image: Any, prompt: str | None = None) -> tuple[str, int]:
        b64 = self.image2base64(image)
        res = self.client.chat.completions.create(
            model=self.model_name,
            messages=self.vision_llm_prompt(b64, prompt),
            extra_body=self.extra_body,
        )
        if not res.choices:
            raise ValueError("LLM returned empty response")
        return res.choices[0].message.content.strip(), total_token_count_from_response(res)


class MistralCV(GptV4):
    _FACTORY_NAME = "Mistral"

    def __init__(self, key: str, model_name: str = "pixtral-12b-2409", lang: str = "Chinese", base_url: str | None = None, **kwargs: Any) -> None:
        if model_name.lower().startswith("mistral-ocr-"):
            raise ValueError("Select Mistral OCR for document recognition")
        from core.llm.mistral_auth import mistral_credentials

        token, _ = mistral_credentials(key)
        super().__init__(token, model_name, lang=lang, base_url=ensure_api_version(base_url) or "https://api.mistral.ai/v1", **kwargs)


class AIMLAPICV(GptV4):
    _FACTORY_NAME = "aimlapi.com"

    def __init__(self, key: str, model_name: str, lang: str = "Chinese", base_url: str | None = None, **kwargs: Any) -> None:
        super().__init__(key, model_name, lang=lang, base_url=aimlapi_endpoint(base_url), **kwargs)


class FuturMixCV(GptV4):
    _FACTORY_NAME = "FuturMix"

    def __init__(self, key: str, model_name: str, lang: str = "Chinese", base_url: str | None = None, **kwargs: Any) -> None:
        super().__init__(key, model_name, lang=lang, base_url=base_url or "https://futurmix.ai/v1", **kwargs)


class AzureGptV4(GptV4):
    _FACTORY_NAME = "Azure-OpenAI"

    def __init__(self, key: str | dict[str, Any], model_name: str, lang: str = "Chinese", **kwargs: Any) -> None:
        api_key, api_version = resolve_azure_credentials(key)
        self.client = AzureOpenAI(api_key=api_key, azure_endpoint=kwargs["base_url"], api_version=api_version)
        self.async_client = AsyncAzureOpenAI(api_key=api_key, azure_endpoint=kwargs["base_url"], api_version=api_version)
        self.model_name = model_name
        self.lang = lang
        Base.__init__(self, **kwargs)


class xAICV(GptV4):
    _FACTORY_NAME = "xAI"

    def __init__(self, key, model_name="grok-3", lang="Chinese", base_url=None, **kwargs):
        if not base_url:
            base_url = "https://api.x.ai/v1"
        super().__init__(key, model_name, lang=lang, base_url=base_url, **kwargs)


class HuaweiCloudCV(GptV4):
    _FACTORY_NAME = "HuaweiCloud"

    def __init__(self, key: str, model_name: str, lang: str = "Chinese", base_url: str | None = None, **kwargs: Any) -> None:
        from core.llm.chat import huawei_chat_settings

        token, name, endpoint = huawei_chat_settings(key, model_name, base_url)
        super().__init__(token, name, lang=lang, base_url=endpoint, **kwargs)


class QWenCV(GptV4):
    _FACTORY_NAME = "Tongyi-Qianwen"

    def __init__(self, key: str, model_name: str = "qwen-vl-chat-v1", lang: str = "Chinese", base_url: str | None = None, **kwargs: Any) -> None:
        if not base_url:
            base_url = "https://dashscope.aliyuncs.com/compatible-mode/v1"
        super().__init__(key, model_name, lang=lang, base_url=base_url, **kwargs)
        if "qwen3" in self.model_name.lower():
            self.extra_body = {"enable_thinking": False}

    def _chat_extra_body(self, gen_conf: dict[str, Any] | None) -> dict[str, Any] | None:
        if not self.extra_body or "enable_thinking" not in self.extra_body:
            return self.extra_body
        from core.llm.chat import thinking_type_from_config

        return {**self.extra_body, "enable_thinking": thinking_type_from_config(gen_conf or {}) == "enabled"}

    async def async_chat(
        self, system: str | None, history: list[dict[str, Any]], gen_conf: dict[str, Any], images: Any = None, video_bytes: bytes | None = None, filename: str = "", **kwargs: Any
    ) -> tuple[str, int]:
        gen_conf = deepcopy(gen_conf) if gen_conf is not None else {}
        if video_bytes:
            try:
                summary, summary_num_tokens = self._process_video(
                    video_bytes,
                    filename,
                    self._resolve_video_prompt(system, history, **kwargs),
                )
                return summary, summary_num_tokens
            except Exception as e:
                return "**ERROR**: " + str(e), 0

        return await super().async_chat(system, history, gen_conf, images=images, **kwargs)

    def _process_video(self, video_bytes: bytes, filename: str, prompt: str) -> tuple[str, int]:
        from dashscope import MultiModalConversation

        video_suffix = Path(filename).suffix or ".mp4"
        tmp_path = None
        with tempfile.NamedTemporaryFile(delete=False, suffix=video_suffix) as tmp:
            tmp.write(video_bytes)
            tmp_path = tmp.name

        video_path = f"file://{tmp_path}"
        messages = [
            {
                "role": "user",
                "content": [
                    {
                        "video": video_path,
                        "fps": 2,
                    },
                    {
                        "text": prompt,
                    },
                ],
            }
        ]

        def call_api() -> tuple[str, int]:
            response = MultiModalConversation.call(
                api_key=self.api_key,
                model=self.model_name,
                messages=messages,
                base_address=native_http_api_url(str(self.client.base_url)),
                **(self.extra_body or {}),
            )
            if response.get("message"):
                raise Exception(response["message"])
            summary = response["output"]["choices"][0]["message"].content[0]["text"]
            return summary, num_tokens_from_string(summary)

        try:
            return call_api()
        finally:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except Exception:
                    logging.warning("[QWenCV] Failed to cleanup temp video file: %s", tmp_path)


class HunyuanCV(GptV4):
    _FACTORY_NAME = "Tencent Hunyuan"

    def __init__(self, key: str, model_name: str, lang: str = "Chinese", base_url: str | None = None, **kwargs: Any) -> None:
        super().__init__(key, model_name, lang=lang, base_url=base_url or HUNYUAN_URLS["default"], **kwargs)


class BaiduYiyanCV(GptV4):
    _FACTORY_NAME = "BaiduYiyan"

    def __init__(self, key, model_name, lang="Chinese", base_url=None, **kwargs):
        if not base_url:
            base_url = "https://qianfan.baidubce.com/v2"
        super().__init__(key, model_name, lang=lang, base_url=base_url, **kwargs)


class Zhipu4V(GptV4):
    _FACTORY_NAME = "ZHIPU-AI"

    def __init__(self, key, model_name="glm-4v", lang="Chinese", **kwargs):
        self.client = OpenAI(api_key=key, base_url="https://open.bigmodel.cn/api/paas/v4/")
        self.async_client = AsyncOpenAI(api_key=key, base_url="https://open.bigmodel.cn/api/paas/v4/")
        self.model_name = model_name
        self.lang = lang
        Base.__init__(self, **kwargs)

    def _clean_conf(self, gen_conf):
        if "max_tokens" in gen_conf:
            del gen_conf["max_tokens"]
        gen_conf = self._clean_conf_plealty(gen_conf)
        return gen_conf

    def _clean_conf_plealty(self, gen_conf):
        if "presence_penalty" in gen_conf:
            del gen_conf["presence_penalty"]
        if "frequency_penalty" in gen_conf:
            del gen_conf["frequency_penalty"]
        return gen_conf

    def _request(self, msg: list[dict[str, Any]], stream: bool, gen_conf: dict[str, Any] | None = None) -> dict[str, Any]:
        gen_conf = deepcopy(gen_conf) if gen_conf is not None else {}
        response = requests.post(
            self.base_url,
            json={"model": self.model_name, "messages": msg, "stream": stream, **gen_conf},
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
            },
            timeout=60,
        )
        return response.json()

    async def async_chat(
        self,
        system: str | None,
        history: list[dict[str, Any]],
        gen_conf: dict[str, Any],
        images: Any = None,
        video_bytes: bytes | None = None,
        filename: str = "",
        **kwargs: Any,
    ) -> tuple[str, int]:
        gen_conf = deepcopy(gen_conf) if gen_conf is not None else {}
        if video_bytes:
            prompt = self._resolve_video_prompt(system, history, **kwargs)
            content, token_count = await self._describe_video_frame(video_bytes, filename, prompt)
            cleaned = re.sub(r"<\|(begin_of_box|end_of_box)\|>", "", content).strip()
            return cleaned, token_count

        if system and history and history[0].get("role") != "system":
            history.insert(0, {"role": "system", "content": system})

        gen_conf = self._clean_conf(gen_conf)

        logging.info("Vision request messages=%d", len(history))
        response = await self.async_client.chat.completions.create(model=self.model_name, messages=self._form_history(system, history, images), stream=False, **gen_conf)
        content = response.choices[0].message.content.strip()

        cleaned = re.sub(r"<\|(begin_of_box|end_of_box)\|>", "", content).strip()
        return cleaned, total_token_count_from_response(response)

    async def async_chat_streamly(self, system: str | None, history: list[dict[str, Any]], gen_conf: dict[str, Any], images: Any = None, **kwargs: Any) -> AsyncIterator[str | int]:
        gen_conf = deepcopy(gen_conf) if gen_conf is not None else {}
        from core.llm.chat import LENGTH_NOTIFICATION_CN, LENGTH_NOTIFICATION_EN
        from core.nlp import is_chinese

        if system and history and history[0].get("role") != "system":
            history.insert(0, {"role": "system", "content": system})
        gen_conf = self._clean_conf(gen_conf)
        ans = ""
        tk_count = 0
        try:
            logging.info("Vision request messages=%d", len(history))
            response = await self.async_client.chat.completions.create(model=self.model_name, messages=self._form_history(system, history, images), stream=True, **gen_conf)
            async with response:
                async for resp in response:
                    if not resp.choices:
                        continue
                    choice = resp.choices[0]
                    finish_reason = getattr(choice, "finish_reason", "")
                    token_count = total_token_count_from_response(resp)
                    if token_count:
                        tk_count = token_count
                    delta = getattr(choice.delta, "content", "") or ""
                    if not delta:
                        continue
                    ans = delta
                    if finish_reason == "length":
                        if is_chinese(ans):
                            ans += LENGTH_NOTIFICATION_CN
                        else:
                            ans += LENGTH_NOTIFICATION_EN
                    yield ans
        except Exception as e:
            yield ans + "\n**ERROR**: " + str(e)

        yield tk_count

    def describe(self, image):
        return self.describe_with_prompt(image)

    def describe_with_prompt(self, image: Any, prompt: str | None = None) -> tuple[str, int]:
        b64 = self.image2base64(image)
        if prompt is None:
            prompt = "Describe this image."

        # Chat messages
        messages = [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": b64}}, {"type": "text", "text": prompt}]}]

        resp = self.client.chat.completions.create(model=self.model_name, messages=messages, stream=False)

        if not resp.choices:
            raise ValueError("LLM returned empty response")
        content = resp.choices[0].message.content.strip()
        cleaned = re.sub(r"<\|(begin_of_box|end_of_box)\|>", "", content).strip()

        return cleaned, num_tokens_from_string(cleaned)


class StepFunCV(GptV4):
    _FACTORY_NAME = "StepFun"

    def __init__(self, key: str | None, model_name: str = "step-1v-8k", lang: str = "Chinese", base_url: str | None = "https://api.stepfun.com/v1", **kwargs: Any) -> None:
        if not base_url:
            base_url = "https://api.stepfun.com/v1"
        base_url = ensure_api_version(base_url)
        self.client = OpenAI(api_key=key, base_url=base_url)
        self.async_client = AsyncOpenAI(api_key=key, base_url=base_url)
        self.model_name = model_name
        self.lang = lang
        Base.__init__(self, **kwargs)


class VolcEngineCV(GptV4):
    _FACTORY_NAME = "VolcEngine"

    def __init__(self, key: str, model_name: str, lang: str = "Chinese", base_url: str | None = "https://ark.cn-beijing.volces.com/api/v3", **kwargs: Any) -> None:
        if not base_url:
            base_url = "https://ark.cn-beijing.volces.com/api/v3"
        ark_api_key, model_name, _payload = decode_volc_key(key, model_name)
        base_url = ensure_api_version(base_url)
        self.client = OpenAI(api_key=ark_api_key, base_url=base_url)
        self.async_client = AsyncOpenAI(api_key=ark_api_key, base_url=base_url)
        self.model_name = model_name
        self.lang = lang
        Base.__init__(self, **kwargs)


class LmStudioCV(GptV4):
    _FACTORY_NAME = "LM-Studio"

    def __init__(self, key, model_name, lang="Chinese", base_url="", **kwargs):
        if not base_url:
            raise ValueError("Local llm url cannot be None")
        base_url = ensure_api_version(base_url)
        self.client = OpenAI(api_key="lm-studio", base_url=base_url)
        self.async_client = AsyncOpenAI(api_key="lm-studio", base_url=base_url)
        self.model_name = model_name
        self.lang = lang
        Base.__init__(self, **kwargs)


class OpenAI_APICV(GptV4):
    _FACTORY_NAME = ["VLLM", "OpenAI-API-Compatible"]

    def __init__(self, key, model_name, lang="Chinese", base_url="", **kwargs):
        if not base_url:
            raise ValueError("url cannot be None")
        base_url = ensure_api_version(base_url)
        self.client = OpenAI(api_key=key, base_url=base_url)
        self.async_client = AsyncOpenAI(api_key=key, base_url=base_url)
        self.model_name = model_name.split("___")[0]
        self.lang = lang
        Base.__init__(self, **kwargs)


class NewAPICv(GptV4):
    _FACTORY_NAME = "New API"

    def __init__(self, key: str, model_name: str, lang: str = "Chinese", base_url: str = "", **kwargs: Any) -> None:
        from core.llm import new_api

        Base.__init__(self, **kwargs)
        self.model_name = new_api.wire_name(model_name)
        self.lang = lang
        self.client = new_api.sync_client(key, base_url)
        self.async_client = new_api.async_client(key, base_url)


class TogetherAICV(GptV4):
    _FACTORY_NAME = "TogetherAI"

    def __init__(self, key, model_name, lang="Chinese", base_url="https://api.together.xyz/v1", **kwargs):
        if not base_url:
            base_url = "https://api.together.xyz/v1"
        super().__init__(key, model_name, lang, base_url, **kwargs)


class YiCV(GptV4):
    _FACTORY_NAME = "01.AI"

    def __init__(self, key, model_name, lang="Chinese", base_url="https://api.lingyiwanwu.com/v1", **kwargs):
        if not base_url:
            base_url = "https://api.lingyiwanwu.com/v1"
        super().__init__(key, model_name, lang, base_url, **kwargs)


class SILICONFLOWCV(GptV4):
    _FACTORY_NAME = "SILICONFLOW"

    def __init__(self, key, model_name, lang="Chinese", base_url="https://api.siliconflow.cn/v1", **kwargs):
        if not base_url:
            base_url = "https://api.siliconflow.cn/v1"
        super().__init__(key, model_name, lang, base_url, **kwargs)


class OpenRouterCV(GptV4):
    _FACTORY_NAME = "OpenRouter"

    def __init__(self, key: str, model_name: str, lang: str = "Chinese", base_url: str = "https://openrouter.ai/api/v1", **kwargs: Any) -> None:
        if not base_url:
            base_url = "https://openrouter.ai/api/v1"
        credential = decode_openrouter_key(key)
        api_key = credential["api_key"]
        base_url = ensure_api_version(base_url)
        self.client = OpenAI(api_key=api_key, base_url=base_url)
        self.async_client = AsyncOpenAI(api_key=api_key, base_url=base_url)
        self.model_name = model_name
        self.lang = lang
        Base.__init__(self, **kwargs)
        provider_order = credential["provider_order"]
        self.extra_body = {}
        if provider_order:

            def _to_order_list(x: str | list[str]) -> list[str]:
                if x is None:
                    return []
                if isinstance(x, str):
                    return [s.strip() for s in x.split(",") if s.strip()]
                if isinstance(x, (list, tuple)):
                    return [str(s).strip() for s in x if str(s).strip()]
                return []

            provider_cfg = {}
            provider_order = _to_order_list(provider_order)
            provider_cfg["order"] = provider_order
            provider_cfg["allow_fallbacks"] = False
            self.extra_body["provider"] = provider_cfg


class LocalAICV(GptV4):
    _FACTORY_NAME = "LocalAI"

    def __init__(self, key, model_name, base_url, lang="Chinese", **kwargs):
        if not base_url:
            raise ValueError("Local cv model url cannot be None")
        base_url = ensure_api_version(base_url)
        self.client = OpenAI(api_key="empty", base_url=base_url)
        self.async_client = AsyncOpenAI(api_key="empty", base_url=base_url)
        self.model_name = model_name.split("___")[0]
        self.lang = lang
        Base.__init__(self, **kwargs)


class XinferenceCV(GptV4):
    _FACTORY_NAME = "Xinference"

    def __init__(self, key, model_name="", lang="Chinese", base_url="", **kwargs):
        base_url = ensure_api_version(base_url)
        self.client = OpenAI(api_key=key, base_url=base_url)
        self.async_client = AsyncOpenAI(api_key=key, base_url=base_url)
        self.model_name = model_name
        self.lang = lang
        Base.__init__(self, **kwargs)


class GPUStackCV(GptV4):
    _FACTORY_NAME = "GPUStack"

    def __init__(self, key, model_name, lang="Chinese", base_url="", **kwargs):
        if not base_url:
            raise ValueError("Local llm url cannot be None")
        base_url = ensure_api_version(base_url)
        self.client = OpenAI(api_key=key, base_url=base_url)
        self.async_client = AsyncOpenAI(api_key=key, base_url=base_url)
        self.model_name = model_name
        self.lang = lang
        Base.__init__(self, **kwargs)


class LocalCV(Base):
    _FACTORY_NAME = "Local"

    def __init__(self, key, model_name="glm-4v", lang="Chinese", **kwargs):
        pass

    def describe(self, image):
        return "", 0


class OllamaCV(Base):
    _FACTORY_NAME = "Ollama"

    def __init__(self, key, model_name, lang="Chinese", **kwargs):
        from ollama import Client

        self.client = Client(host=kwargs["base_url"])
        self.model_name = model_name
        self.lang = lang
        self.keep_alive = kwargs.get("ollama_keep_alive", int(os.environ.get("OLLAMA_KEEP_ALIVE", -1)))
        Base.__init__(self, **kwargs)

    def _clean_img(self, img):
        if not isinstance(img, str):
            return img

        # remove the header like "data/*;base64,"
        if img.startswith("data:") and ";base64," in img:
            img = img.split(";base64,")[1]
        return img

    def _clean_img(self, img):
        if not isinstance(img, str):
            return img

        # remove the header like "data/*;base64,"
        if img.startswith("data:") and ";base64," in img:
            img = img.split(";base64,")[1]
        return img

    def _clean_conf(self, gen_conf):
        options = {}
        if "temperature" in gen_conf:
            options["temperature"] = gen_conf["temperature"]
        if "top_p" in gen_conf:
            options["top_k"] = gen_conf["top_p"]
        if "presence_penalty" in gen_conf:
            options["presence_penalty"] = gen_conf["presence_penalty"]
        if "frequency_penalty" in gen_conf:
            options["frequency_penalty"] = gen_conf["frequency_penalty"]
        return options

    def _form_history(self, system, history, images=None):
        hist = deepcopy(history)
        if system and hist[0]["role"] == "user":
            hist.insert(0, {"role": "system", "content": system})
        if not images:
            return hist
        temp_images = []
        for img in images:
            temp_images.append(self._clean_img(img))
        for his in hist:
            if his["role"] == "user":
                his["images"] = temp_images
                break
        return hist

    def describe(self, image):
        prompt = self.prompt("")
        try:
            response = self.client.generate(
                model=self.model_name,
                prompt=prompt[0]["content"],
                images=[image],
            )
            ans = response["response"].strip()
            return ans, 128
        except Exception as e:
            return "**ERROR**: " + str(e), 0

    def describe_with_prompt(self, image, prompt=None):
        vision_prompt = self.vision_llm_prompt("", prompt) if prompt else self.vision_llm_prompt("")
        try:
            response = self.client.generate(
                model=self.model_name,
                prompt=vision_prompt[0]["content"],
                images=[image],
            )
            ans = response["response"].strip()
            return ans, 128
        except Exception as e:
            return "**ERROR**: " + str(e), 0

    async def async_chat(self, system: str | None, history: list[dict[str, Any]], gen_conf: dict[str, Any], images: Any = None, **kwargs: Any) -> tuple[str, int]:
        gen_conf = deepcopy(gen_conf) if gen_conf is not None else {}
        try:
            response = await thread_pool_exec(
                self.client.chat, model=self.model_name, messages=self._form_history(system, history, images), options=self._clean_conf(gen_conf), keep_alive=self.keep_alive
            )

            ans = response["message"]["content"].strip()
            return ans, response["eval_count"] + response.get("prompt_eval_count", 0)
        except Exception as e:
            return "**ERROR**: " + str(e), 0

    async def async_chat_streamly(self, system: str | None, history: list[dict[str, Any]], gen_conf: dict[str, Any], images: Any = None, **kwargs: Any) -> AsyncIterator[str | int]:
        gen_conf = deepcopy(gen_conf) if gen_conf is not None else {}
        ans = ""
        try:
            response = await thread_pool_exec(
                self.client.chat, model=self.model_name, messages=self._form_history(system, history, images), stream=True, options=self._clean_conf(gen_conf), keep_alive=self.keep_alive
            )
            for resp in response:
                if resp["done"]:
                    yield resp.get("prompt_eval_count", 0) + resp.get("eval_count", 0)
                ans = resp["message"]["content"]
                yield ans
        except Exception as e:
            yield ans + "\n**ERROR**: " + str(e)
        yield 0


class GeminiCV(Base):
    _FACTORY_NAME = "Gemini"

    def __init__(self, key, model_name="gemini-1.0-pro-vision-latest", lang="Chinese", **kwargs):
        from google import genai

        self.api_key = key
        self.model_name = model_name
        self.client = genai.Client(api_key=key)
        self.lang = lang
        Base.__init__(self, **kwargs)
        logging.info(f"[GeminiCV] Initialized with model={self.model_name} lang={self.lang}")

    def _image_to_part(self, image):
        from google.genai import types

        if isinstance(image, str) and image.startswith("data:") and ";base64," in image:
            header, b64data = image.split(",", 1)
            mime = header.split(":", 1)[1].split(";", 1)[0]
            data = base64.b64decode(b64data)
        else:
            data_url = self.image2base64(image)
            header, b64data = data_url.split(",", 1)
            mime = header.split(":", 1)[1].split(";", 1)[0]
            data = base64.b64decode(b64data)

        return types.Part(
            inline_data=types.Blob(
                mime_type=mime,
                data=data,
            )
        )

    def _form_history(self, system: str | None, history: list[dict[str, Any]], images: Any = None) -> list[Any]:
        from google.genai import types

        contents = []
        images = images or []
        system_len = len(system) if isinstance(system, str) else 0
        history_len = len(history) if history else 0
        images_len = len(images)
        logging.info(f"[GeminiCV] _form_history called: system_len={system_len} history_len={history_len} images_len={images_len}")

        image_parts = []
        for img in images:
            try:
                image_parts.append(self._image_to_part(img))
            except Exception:
                if self._FACTORY_NAME == "Google Cloud":
                    raise
                continue

        remaining_history = history or []
        if system or remaining_history:
            parts = []
            if system:
                parts.append(types.Part(text=system))
            if remaining_history:
                first = remaining_history[0]
                parts.append(types.Part(text=first.get("content", "")))
                remaining_history = remaining_history[1:]
            parts.extend(image_parts)
            contents.append(types.Content(role="user", parts=parts))
        elif image_parts:
            contents.append(types.Content(role="user", parts=image_parts))

        role_map = {"user": "user", "assistant": "model", "system": "user"}
        for h in remaining_history:
            role = role_map.get(h.get("role"), "user")
            contents.append(
                types.Content(
                    role=role,
                    parts=[types.Part(text=h.get("content", ""))],
                )
            )

        return contents

    def describe(self, image):
        from google.genai import types

        prompt = (
            "请用中文详细描述一下图中的内容，比如时间，地点，人物，事情，人物心情等，如果有数据请提取出数据。"
            if self.lang.lower() == "chinese"
            else "Please describe the content of this picture, like where, when, who, what happen. If it has number data, please extract them out."
        )

        contents = [
            types.Content(
                role="user",
                parts=[
                    types.Part(text=prompt),
                    self._image_to_part(image),
                ],
            )
        ]

        res = self.client.models.generate_content(
            model=self.model_name,
            contents=contents,
        )
        return res.text, total_token_count_from_response(res)

    def describe_with_prompt(self, image, prompt=None):
        from google.genai import types

        vision_prompt = prompt if prompt else vision_llm_describe_prompt()

        contents = [
            types.Content(
                role="user",
                parts=[
                    types.Part(text=vision_prompt),
                    self._image_to_part(image),
                ],
            )
        ]

        res = self.client.models.generate_content(
            model=self.model_name,
            contents=contents,
        )
        return res.text, total_token_count_from_response(res)

    async def async_chat(
        self, system: str | None, history: list[dict[str, Any]], gen_conf: dict[str, Any], images: Any = None, video_bytes: bytes | None = None, filename: str = "", **kwargs: Any
    ) -> tuple[str, int]:
        gen_conf = deepcopy(gen_conf) if gen_conf is not None else {}
        if video_bytes:
            try:
                size = len(video_bytes) if video_bytes else 0
                logging.info(f"[GeminiCV] async_chat called with video: size={size}")
                summary, summary_num_tokens = await thread_pool_exec(self._process_video, video_bytes, filename)
                return summary, summary_num_tokens
            except Exception as e:
                logging.info(f"[GeminiCV] async_chat video error: {type(e).__name__}")
                return "**ERROR**: " + str(e), 0

        from google.genai import types

        history_len = len(history) if history else 0
        images_len = len(images) if images else 0
        logging.info(f"[GeminiCV] async_chat called: history_len={history_len} images_len={images_len}")

        generation_config = types.GenerateContentConfig(
            temperature=gen_conf.get("temperature", 0.3),
            top_p=gen_conf.get("top_p", 0.7),
        )
        try:
            response = await self.client.aio.models.generate_content(
                model=self.model_name,
                contents=self._form_history(system, history, images),
                config=generation_config,
            )
            ans = response.text
            logging.info("[GeminiCV] async_chat completed")
            return ans, total_token_count_from_response(response)
        except Exception as e:
            if self._FACTORY_NAME == "Google Cloud":
                e = vertex_request_error(e)
            logging.warning(f"[GeminiCV] async_chat error: {type(e).__name__}")
            return "**ERROR**: " + str(e), 0

    async def async_chat_streamly(self, system: str | None, history: list[dict[str, Any]], gen_conf: dict[str, Any], images: Any = None, **kwargs: Any) -> AsyncIterator[str | int]:
        gen_conf = deepcopy(gen_conf) if gen_conf is not None else {}
        ans = ""
        response = None
        try:
            from google.genai import types

            generation_config = types.GenerateContentConfig(
                temperature=gen_conf.get("temperature", 0.3),
                top_p=gen_conf.get("top_p", 0.7),
            )
            history_len = len(history) if history else 0
            images_len = len(images) if images else 0
            logging.info(f"[GeminiCV] async_chat_streamly called: history_len={history_len} images_len={images_len}")

            response_stream = await self.client.aio.models.generate_content_stream(
                model=self.model_name,
                contents=self._form_history(system, history, images),
                config=generation_config,
            )

            async for chunk in response_stream:
                if chunk.text:
                    ans += chunk.text
                    yield chunk.text
            logging.info("[GeminiCV] chat_streamly completed")
        except Exception as e:
            if self._FACTORY_NAME == "Google Cloud":
                e = vertex_request_error(e)
            logging.warning(f"[GeminiCV] chat_streamly error: {type(e).__name__}")
            yield ans + "\n**ERROR**: " + str(e)

        yield total_token_count_from_response(response)

    def _process_video(self, video_bytes, filename):
        from google import genai
        from google.genai import types

        video_size_mb = len(video_bytes) / (1024 * 1024)
        client = self.client if hasattr(self, "client") else genai.Client(api_key=self.api_key)
        logging.info(f"[GeminiCV] _process_video called: size_mb={video_size_mb:.2f}")

        tmp_path = None
        try:
            if video_size_mb <= 20:
                response = client.models.generate_content(
                    model="models/gemini-2.5-flash",
                    contents=types.Content(parts=[types.Part(inline_data=types.Blob(data=video_bytes, mime_type="video/mp4")), types.Part(text="Please summarize the video in proper sentences.")]),
                )
            else:
                logging.info(f"Video size {video_size_mb:.2f}MB exceeds 20MB. Using Files API...")
                video_suffix = Path(filename).suffix or ".mp4"
                with tempfile.NamedTemporaryFile(delete=False, suffix=video_suffix) as tmp:
                    tmp.write(video_bytes)
                    tmp_path = Path(tmp.name)
                uploaded_file = client.files.upload(file=tmp_path)

                response = client.models.generate_content(model="gemini-2.5-flash", contents=[uploaded_file, "Please summarize this video in proper sentences."])

            summary = response.text or ""
            logging.info("[GeminiCV] Video summarized")
            return summary, num_tokens_from_string(summary)
        except Exception as e:
            logging.warning(f"[GeminiCV] Video processing failed: {type(e).__name__}")
            raise
        finally:
            if tmp_path and tmp_path.exists():
                tmp_path.unlink()


class NvidiaCV(Base):
    _FACTORY_NAME = "NVIDIA"

    def __init__(self, key, model_name, lang="Chinese", base_url="https://ai.api.nvidia.com/v1/vlm", **kwargs):
        if not base_url:
            base_url = "https://ai.api.nvidia.com/v1/vlm"
        self.lang = lang
        factory, llm_name = model_name.split("/")
        if factory != "liuhaotian":
            self.base_url = append_path_segment(base_url, f"{factory}/{llm_name}")
        else:
            self.base_url = append_path_segment(f"{base_url}/community", llm_name.replace("-v1.6", "16"))
        self.key = key
        Base.__init__(self, **kwargs)

    def _image_prompt(self, text, images):
        if not images:
            return text
        htmls = ""
        for img in images:
            htmls += ' <img src="{}"/>'.format(f"data:image/jpeg;base64,{img}" if img[:4] != "data" else img)
        return text + htmls

    def describe(self, image: Any) -> tuple[str, int]:
        b64 = self.image2base64(image)
        response = requests.post(
            url=self.base_url,
            headers={
                "accept": "application/json",
                "content-type": "application/json",
                "Authorization": f"Bearer {self.key}",
            },
            json={"messages": self.prompt(b64)},
            timeout=60,
        )
        response = response.json()
        return (
            response["choices"][0]["message"]["content"].strip(),
            total_token_count_from_response(response),
        )

    def _request(self, msg: list[dict[str, Any]], gen_conf: dict[str, Any] | None = None) -> dict[str, Any]:
        gen_conf = deepcopy(gen_conf) if gen_conf is not None else {}
        response = requests.post(
            url=self.base_url,
            headers={
                "accept": "application/json",
                "content-type": "application/json",
                "Authorization": f"Bearer {self.key}",
            },
            json={"messages": msg, **gen_conf},
            timeout=60,
        )
        return response.json()

    def describe_with_prompt(self, image, prompt=None):
        b64 = self.image2base64(image)
        vision_prompt = self.vision_llm_prompt(b64, prompt) if prompt else self.vision_llm_prompt(b64)
        response = self._request(vision_prompt)
        return (response["choices"][0]["message"]["content"].strip(), total_token_count_from_response(response))

    async def async_chat(self, system: str | None, history: list[dict[str, Any]], gen_conf: dict[str, Any], images: Any = None, **kwargs: Any) -> tuple[str, int]:
        gen_conf = deepcopy(gen_conf) if gen_conf is not None else {}
        try:
            response = await thread_pool_exec(self._request, self._form_history(system, history, images), gen_conf)
            return (response["choices"][0]["message"]["content"].strip(), total_token_count_from_response(response))
        except Exception as e:
            return "**ERROR**: " + str(e), 0

    async def async_chat_streamly(self, system: str | None, history: list[dict[str, Any]], gen_conf: dict[str, Any], images: Any = None, **kwargs: Any) -> AsyncIterator[str | int]:
        gen_conf = deepcopy(gen_conf) if gen_conf is not None else {}
        total_tokens = 0
        try:
            response = await thread_pool_exec(self._request, self._form_history(system, history, images), gen_conf)
            cnt = response["choices"][0]["message"]["content"]
            total_tokens += total_token_count_from_response(response)
            for resp in cnt:
                yield resp
        except Exception as e:
            yield "\n**ERROR**: " + str(e)

        yield total_tokens


class AnthropicCV(Base):
    _FACTORY_NAME = "Anthropic"

    # 子类（GoogleCV/Vertex 上的 Claude）不走本类 __init__，兜底给一个默认值，
    # 否则 describe / _clean_conf 取 self.max_tokens 会 AttributeError。
    max_tokens = 8192

    def __init__(self, key, model_name, lang="Chinese", base_url=None, **kwargs):
        import anthropic

        # TenantLLMService.model_instance 按位置传 lang，缺这个形参会让 base_url 被顶掉
        # （TypeError: got multiple values for argument 'base_url'）。
        # /v1/messages 由 SDK 自己拼，用户多填的 /v1 或整条端点都要先摘掉
        base_url = strip_trailing_segment(strip_trailing_segment(base_url, "v1/messages"), "v1") or None
        self.client = anthropic.Anthropic(api_key=key, base_url=base_url)
        self.async_client = anthropic.AsyncAnthropic(api_key=key, base_url=base_url)
        self.model_name = model_name
        self.lang = lang
        self.system = ""
        self.max_tokens = 8192
        if "haiku" in self.model_name or "opus" in self.model_name:
            self.max_tokens = 4096
        Base.__init__(self, **kwargs)

    def _image_prompt(self, text, images):
        if not images:
            return text
        # 单张图片按 str/bytes 传入时不能直接迭代（会逐字符拆开），与 Base 的处理保持一致
        if isinstance(images, str) or "bytes" in type(images).__name__:
            images = [images]
        pmpt = [{"type": "text", "text": text}]
        for raw in images:
            # 会话上传的图片是原始 blob，不归一化会 "Object of type bytes is not JSON serializable"
            img = self._normalize_image(raw)
            pmpt.append(
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": (img.split(":")[1].split(";")[0] if isinstance(img, str) and img[:4] == "data" else "image/png"),
                        "data": (img.split(",")[1] if isinstance(img, str) and img[:4] == "data" else img),
                    },
                }
            )
        return pmpt

    @staticmethod
    def _answer_text(response: dict) -> str:
        """从 /v1/messages 响应里取出正文。

        不能直接取 content[0]["text"]：开了思考的模型（kimi-k2.5、claude thinking，
        很多第三方 Anthropic 兼容端点默认就开）第一个块是 {"type": "thinking", ...}，
        取 ["text"] 会 KeyError('text')；正文可能还被拆成多个 text 块。
        """
        blocks = response.get("content") or []
        return "\n".join(str(blk.get("text", "")) for blk in blocks if isinstance(blk, dict) and blk.get("type") == "text").strip()

    def _describe(self, messages):
        response = self.client.messages.create(model=self.model_name, max_tokens=self.max_tokens, messages=messages).to_dict()
        answer = self._answer_text(response)
        if not answer:
            # 思考块吃满 max_tokens 时会没有正文，给出可行动的原因而不是空字符串
            raise ValueError(f"No text content in response (stop_reason={response.get('stop_reason')}, max_tokens={self.max_tokens}).")
        return answer, total_token_count_from_response(response)

    def describe(self, image):
        return self._describe(self.prompt(self.image2base64(image)))

    def describe_with_prompt(self, image, prompt=None):
        return self._describe(self.vision_llm_prompt(self.image2base64(image), prompt if prompt else vision_llm_describe_prompt()))

    def _clean_conf(self, gen_conf: dict[str, Any]) -> dict[str, Any]:
        apply_claude_sampling_policy(self.model_name.lower(), gen_conf)
        gen_conf.pop("presence_penalty", None)
        gen_conf.pop("frequency_penalty", None)
        # /v1/messages 要求 max_tokens 必填，且不认 OpenAI 那套 max_token(s) 之外的别名
        requested = gen_conf.pop("max_tokens", None)
        legacy = gen_conf.pop("max_token", None)
        limit = requested or legacy
        gen_conf["max_tokens"] = int(limit) if limit else self.max_tokens
        return gen_conf

    async def async_chat(self, system: str | None, history: list[dict[str, Any]], gen_conf: dict[str, Any], images: Any = None, **kwargs: Any) -> tuple[str, int]:
        gen_conf = deepcopy(gen_conf) if gen_conf is not None else {}
        gen_conf = self._clean_conf(gen_conf)
        ans = ""
        try:
            response = await self.async_client.messages.create(
                model=self.model_name,
                # system 是 /v1/messages 的顶层参数，messages 里不能再出现 system 角色
                messages=self._form_history("", history, images),
                system=system,
                stream=False,
                **gen_conf,
            )
            response = response.to_dict()
            ans = self._answer_text(response)
            if response.get("stop_reason") == "max_tokens":
                ans += "...\nFor the content length reason, it stopped, continue?" if is_english([ans]) else "······\n由于长度的原因，回答被截断了，要继续吗？"
            return (
                ans,
                total_token_count_from_response(response),
            )
        except Exception as e:
            if self._FACTORY_NAME == "Google Cloud":
                e = vertex_request_error(e)
            return ans + "\n**ERROR**: " + str(e), 0

    async def async_chat_streamly(self, system: str | None, history: list[dict[str, Any]], gen_conf: dict[str, Any], images: Any = None, **kwargs: Any) -> AsyncIterator[str | int]:
        gen_conf = deepcopy(gen_conf) if gen_conf is not None else {}
        gen_conf = self._clean_conf(gen_conf)
        total_tokens = 0
        try:
            response = await self.async_client.messages.create(
                model=self.model_name,
                # system 是 /v1/messages 的顶层参数，messages 里不能再出现 system 角色
                messages=self._form_history("", history, images),
                system=system,
                stream=True,
                **gen_conf,
            )
            think = False
            async for res in response:
                if res.type == "content_block_delta":
                    if res.delta.type == "thinking_delta" and res.delta.thinking:
                        if not think:
                            yield "<think>"
                            think = True
                        yield res.delta.thinking
                        total_tokens += num_tokens_from_string(res.delta.thinking)
                    else:
                        text = getattr(res.delta, "text", "") or ""
                        if think:
                            # 思考段结束，闭合标签后继续吐正文，不能把这段正文丢掉
                            yield "</think>"
                            think = False
                        if text:
                            yield text
                            total_tokens += num_tokens_from_string(text)
        except Exception as e:
            if self._FACTORY_NAME == "Google Cloud":
                e = vertex_request_error(e)
            yield "\n**ERROR**: " + str(e)

        yield total_tokens


class GoogleCV(AnthropicCV, GeminiCV):
    _FACTORY_NAME = "Google Cloud"

    @staticmethod
    def _vertex_http_options(region: str) -> Any:
        region_norm = (region or "").strip().lower()
        multipoint_hosts = {
            "eu": "https://aiplatform.eu.rep.googleapis.com/",
            "us": "https://aiplatform.us.rep.googleapis.com/",
        }
        base_url = multipoint_hosts.get(region_norm)
        if base_url:
            from google.genai.types import HttpOptions

            return HttpOptions(base_url=base_url, api_version="v1")
        return None

    def __init__(self, key: str, model_name: str, lang: str = "Chinese", base_url: str | None = None, **kwargs: Any) -> None:
        self.model_name = model_name
        self.lang = lang
        project_id, region, credits = vertex_credentials(key)
        if "claude" in self.model_name:
            from anthropic import AnthropicVertex, AsyncAnthropicVertex
            from google.auth.transport.requests import Request

            self.max_tokens = 4096 if "haiku" in model_name or "opus" in model_name else 8192
            options: dict[str, Any] = {"region": region, "project_id": project_id}
            if credits is not None:
                try:
                    credits.refresh(Request())
                except Exception as error:
                    raise vertex_request_error(error) from None
                options["access_token"] = credits.token
            self.client = AnthropicVertex(**options)
            self.async_client = AsyncAnthropicVertex(**options)
        else:
            from google import genai

            client_kwargs: dict[str, Any] = {"vertexai": True, "project": project_id, "location": region}
            http_options = self._vertex_http_options(region)
            if http_options is not None:
                # The SDK also puts location in the URL path.
                client_kwargs["location"] = region.strip().lower()
                client_kwargs["http_options"] = http_options
            if credits is not None:
                client_kwargs["credentials"] = credits
            self.client = genai.Client(**client_kwargs)
            # The bundle and connection probe close the two transports separately.
            self.async_client = self.client.aio
        Base.__init__(self, **kwargs)

    def _form_history(self, system: str | None, history: list[dict[str, Any]], images: Any = None) -> list[Any]:
        # AnthropicCV inherits Base's messages. The other parent builds GenAI Content.
        if "claude" in self.model_name:
            return Base._form_history(self, system, deepcopy(history), images)
        if isinstance(images, (str, bytes)):
            images = [images]
        return GeminiCV._form_history(self, system, history, images)

    def describe(self, image: Any) -> tuple[str, int]:
        try:
            if "claude" in self.model_name:
                return AnthropicCV.describe(self, image)
            return GeminiCV.describe(self, image)
        except Exception as error:
            raise vertex_request_error(error) from None

    def describe_with_prompt(self, image: Any, prompt: str | None = None) -> tuple[str, int]:
        try:
            if "claude" in self.model_name:
                return AnthropicCV.describe_with_prompt(self, image, prompt)
            return GeminiCV.describe_with_prompt(self, image, prompt)
        except Exception as error:
            raise vertex_request_error(error) from None

    async def async_chat(self, system: str | None, history: list[dict[str, Any]], gen_conf: dict[str, Any], images: Any = None, **kwargs: Any) -> tuple[str, int]:
        gen_conf = deepcopy(gen_conf) if gen_conf is not None else {}
        if "claude" in self.model_name:
            return await AnthropicCV.async_chat(self, system, history, gen_conf, images)
        else:
            return await GeminiCV.async_chat(self, system, history, gen_conf, images)

    async def async_chat_streamly(self, system: str | None, history: list[dict[str, Any]], gen_conf: dict[str, Any], images: Any = None, **kwargs: Any) -> AsyncIterator[str | int]:
        gen_conf = deepcopy(gen_conf) if gen_conf is not None else {}
        if "claude" in self.model_name:
            async for ans in AnthropicCV.async_chat_streamly(self, system, history, gen_conf, images):
                yield ans
        else:
            async for ans in GeminiCV.async_chat_streamly(self, system, history, gen_conf, images):
                yield ans


class MoonshotCV(GptV4):
    _FACTORY_NAME = "Moonshot"

    def __init__(self, key, model_name="moonshot-v1-8k-vision-preview", lang="Chinese", base_url="https://api.moonshot.cn/v1", **kwargs):
        if not base_url:
            base_url = "https://api.moonshot.cn/v1"
        super().__init__(key, model_name, lang=lang, base_url=base_url, **kwargs)


class RAGconCV(GptV4):
    """
    RAGcon CV Provider - routes through LiteLLM proxy

    Supports vision models through LiteLLM.
    Default Base URL: https://connect.ragcon.ai/v1
    """

    _FACTORY_NAME = "RAGcon"

    def __init__(self, key: str | None, model_name: str, lang: str = "Chinese", base_url: str | None = "", **kwargs: Any) -> None:
        if not base_url:
            base_url = "https://connect.ragcon.com/v1"

        # Initialize client
        base_url = ensure_api_version(base_url)
        self.client = OpenAI(api_key=key, base_url=base_url)
        self.async_client = AsyncOpenAI(api_key=key, base_url=base_url)
        self.model_name = model_name
        self.lang = lang

        Base.__init__(self, **kwargs)
