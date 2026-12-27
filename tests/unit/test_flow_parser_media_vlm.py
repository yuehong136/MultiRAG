from collections.abc import Iterator
from contextlib import contextmanager
from io import BytesIO
from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image

import core.flow.parser.parser as parser_module
from core.flow.parser.parser import Parser, ParserParam


class _FakeBundle:
    def __init__(self, _db: Any, _tenant_id: str, _config: object) -> None:
        pass

    def transcription(self, _path: str) -> str:
        return "transcript"

    async def async_chat(self, **_kwargs: Any) -> str:
        assert _kwargs["video_bytes"] == b"video"
        assert _kwargs["filename"] == "sample.mp4"
        return "video description"


def _make_parser(file_type: str, llm_id: str) -> Parser:
    param = ParserParam()
    param.setups[file_type]["vlm"] = {"llm_id": llm_id}
    parser = Parser.__new__(Parser)
    parser._param = param
    parser._canvas = SimpleNamespace(get_tenant_id=lambda: "tenant-1")
    parser.callback = lambda *_args, **_kwargs: None
    parser._id = "parser-1"
    return parser


def _patch_model_lookup(monkeypatch: pytest.MonkeyPatch, captured: list[tuple[str, str]]) -> None:
    @contextmanager
    def fake_db_connection() -> Iterator[object]:
        yield object()

    def fake_get_model_config(_db: Any, tenant_id: str, _model_type: str, llm_id: str) -> object:
        captured.append((tenant_id, llm_id))
        return object()

    monkeypatch.setattr(parser_module, "db_connection", fake_db_connection)
    monkeypatch.setattr(parser_module, "get_model_config_by_type_and_name", fake_get_model_config)
    monkeypatch.setattr(parser_module, "LLMBundle", _FakeBundle)


@pytest.mark.parametrize("saved_format", [None, "text", "json"])
def test_audio_parser_resolves_nested_vlm_config(monkeypatch: pytest.MonkeyPatch, saved_format: str | None) -> None:
    captured: list[tuple[str, str]] = []
    _patch_model_lookup(monkeypatch, captured)
    parser = _make_parser("audio", "audio-model")

    if saved_format:
        parser._param.update({"setups": {"audio": {"output_format": saved_format, "llm_id": "audio-model"}}})
    parser._audio("sample.wav", b"audio")

    assert captured == [("tenant-1", "audio-model")]
    assert parser.output("output_format") == (saved_format or "json")
    if saved_format == "text":
        assert parser.output("text") == "transcript"
    else:
        assert parser.output("json") == [{"text": "transcript", "doc_type_kwd": "audio"}]


def test_video_parser_resolves_nested_vlm_config(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[tuple[str, str]] = []
    _patch_model_lookup(monkeypatch, captured)
    parser = _make_parser("video", "video-model")

    parser._video("sample.mp4", b"video")

    assert captured == [("tenant-1", "video-model")]
    assert parser.output("text") == "video description"


@pytest.mark.parametrize("system_prompt", ["describe image", ""])
def test_image_prompt_is_independent_of_video(monkeypatch: pytest.MonkeyPatch, system_prompt: str) -> None:
    captured: list[tuple[str, str]] = []
    _patch_model_lookup(monkeypatch, captured)
    calls: list[tuple[str, str]] = []

    class VisionBundle(_FakeBundle):
        def __init__(self, _db: Any, _tenant_id: str, _config: object, *, lang: str = "") -> None:
            assert lang in ("", "English")

        def describe_with_prompt(self, image: bytes, prompt: str) -> str:
            assert image.startswith(b"\xff\xd8")
            calls.append(("image", prompt))
            return "image description"

        def describe(self, image: bytes) -> str:
            return self.describe_with_prompt(image, "default")

        async def async_chat(self, **kwargs: Any) -> str:
            assert kwargs["video_bytes"] == b"video"
            calls.append(("video", kwargs["video_prompt"]))
            return "video description"

    monkeypatch.setattr(parser_module, "LLMBundle", VisionBundle)
    parser = _make_parser("image", "image-model")
    parser._param.setups["image"].update(parse_method="image-model", lang="English", system_prompt=system_prompt, prompt="ignored")
    with BytesIO() as buf, Image.new("RGB", (2, 2)) as image:
        image.save(buf, format="PNG")
        parser._image("image.png", buf.getvalue())
    result = parser.output("json")[0]
    with result["image"]:
        assert result["text"] == "image description"
        assert result["doc_type_kwd"] == "image"

    video = _make_parser("video", "video-model")
    video._param.setups["video"].update(prompt="describe every frame", system_prompt="ignored")
    video._video("clip.mp4", b"video")

    assert calls == [("image", system_prompt or "default"), ("video", "describe every frame")]
    assert captured == [("tenant-1", "image-model"), ("tenant-1", "video-model")]


def test_audio_json_keeps_one_typed_transcript(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[tuple[str, str]] = []
    _patch_model_lookup(monkeypatch, captured)
    parser = _make_parser("audio", "audio-model")
    parser._param.setups["audio"]["output_format"] = "json"
    parser._audio("sample.wav", b"audio")
    assert captured == [("tenant-1", "audio-model")]
    assert parser.output("json") == [{"text": "transcript", "doc_type_kwd": "audio"}]
    assert parser.output("output_format") == "json"
