"""Native DashScope Fun-ASR-Flash audio, using the instance's region and key."""

import base64
import json
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import requests

from common.token_utils import num_tokens_from_string

_MAX_ENCODED = 10 * 1024 * 1024
_DEFAULT_API = "https://dashscope.aliyuncs.com/api/v1"


def _check_size(size: int) -> None:
    if size > _MAX_ENCODED:
        raise ValueError("Fun-ASR-Flash Base64 audio exceeds the 10 MB encoded-input limit. Use a public audio URL.")


def _audio(source: str) -> tuple[str, str]:
    remote = source.startswith(("http://", "https://"))
    if source.startswith("data:"):
        metadata, separator, data = source.partition(",")
        match = re.fullmatch(r"data:audio/([\w.+-]+);base64", metadata, re.IGNORECASE)
        if not separator or not match or not data:
            raise ValueError("Expected a Base64 audio data URI")
        _check_size(len(data))
        base64.b64decode(data, validate=True)
        extension = match[1].lower().removeprefix("x-")
    else:
        path = urlsplit(source).path if remote else source
        extension = Path(path).suffix[1:].lower()
    fmt = {"wave": "wav", "mpeg": "mp3"}.get(extension, extension)
    if not re.fullmatch(r"[a-z0-9][a-z0-9.+-]*", fmt):
        raise ValueError("Cannot determine audio format. Use a file extension or audio data URI.")
    if remote or source.startswith("data:"):
        return fmt, source
    path = Path(source)
    _check_size(4 * ((path.stat().st_size + 2) // 3))
    with path.open("rb") as audio_file:
        raw = audio_file.read(_MAX_ENCODED // 4 * 3 + 1)
    _check_size(4 * ((len(raw) + 2) // 3))
    media = "mpeg" if fmt == "mp3" else fmt
    return fmt, f"data:audio/{media};base64,{base64.b64encode(raw).decode('ascii')}"


def _post(key: str, api: str | None, model: str, source: str, *, stream: bool) -> requests.Response:
    fmt, audio = _audio(source)
    part = {"type": "input_audio", "input_audio": {"data": audio}}
    payload = {"model": model, "input": {"messages": [{"role": "user", "content": [part]}]}, "parameters": {"format": fmt}}
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json", "X-DashScope-SSE": "enable" if stream else "disable"}
    return requests.post(f"{api or _DEFAULT_API}/services/aigc/multimodal-generation/generation", headers=headers, json=payload, timeout=60, stream=stream, allow_redirects=False)


def _text(result: Any) -> str:
    if not isinstance(result, dict) or result.get("code") or result.get("error"):
        raise ValueError("Fun-ASR-Flash rejected the audio request")
    output = result.get("output")
    value = result.get("text") or (output.get("text") if isinstance(output, dict) else None)
    return value.strip() if isinstance(value, str) else ""


def _error(exc: Exception) -> str:
    # URLs may carry signed query strings. Never propagate transport or filesystem details.
    if isinstance(exc, requests.RequestException | OSError):
        return "**ERROR**: Could not read audio or contact Fun-ASR-Flash"
    return f"**ERROR**: {exc}"


def transcribe(key: str, api: str | None, model: str, source: str) -> tuple[str, int]:
    try:
        with _post(key, api, model, source, stream=False) as response:
            response.raise_for_status()
            text = _text(response.json())
            if not text:
                raise ValueError("Missing transcription text in Fun-ASR-Flash response")
            return text, num_tokens_from_string(text)
    except (OSError, ValueError) as exc:
        return _error(exc), 0


def stream_transcription(key: str, api: str | None, model: str, source: str) -> Iterator[dict[str, str]]:
    try:
        with _post(key, api, model, source, stream=True) as response:
            response.raise_for_status()
            full = ""
            # DashScope sends cumulative results. The last nonempty event is the full transcript.
            for line in response.iter_lines():
                if not line.startswith(b"data:"):
                    continue
                event = line[5:].strip()
                if event == b"[DONE]":
                    break
                if event and (text := _text(json.loads(event))):
                    full = text
                    yield {"event": "delta", "text": full}
            if not full:
                raise ValueError("Missing transcription text in Fun-ASR-Flash stream")
        yield {"event": "final", "text": full}
    except (OSError, ValueError) as exc:
        yield {"event": "error", "text": _error(exc)}
