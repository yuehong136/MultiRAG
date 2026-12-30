"""Exercise the image chunker without loading OCR weights or contacting a provider."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from importlib.util import find_spec, module_from_spec
from io import BytesIO
from threading import Barrier, Event
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from PIL import Image
from sqlalchemy.orm import Session

from common import model_http
from common.exceptions import TaskCanceledException


def test_local_weights_load_only_on_fallback_and_retry_after_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    from deepdoc import vision

    calls = 0

    class LocalOCR:
        def __init__(self) -> None:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise OSError("missing weights")

        def __call__(self, image: Any) -> list[tuple[None, tuple[str, float]]]:
            assert image.shape == (64, 64, 3)
            return [(None, ("Local text produced after the weights become available.", 0.99))]

    # Execute the real module body in its own namespace. The shared worker
    # may already have imported picture while collecting unrelated tests.
    monkeypatch.setattr(vision, "OCR", LocalOCR)
    spec = find_spec("core.app.picture")
    assert spec is not None and spec.loader is not None
    picture = module_from_spec(spec)
    spec.loader.exec_module(picture)
    assert calls == 0

    remote_text = "Usable PaddleOCR text from the tenant's selected model."
    monkeypatch.setattr(picture, "db_connection", nullcontext)
    monkeypatch.setattr(picture, "_try_paddleocr_image", Mock(side_effect=[remote_text, "", "   ", ""]))
    image = BytesIO()
    Image.new("RGB", (64, 64)).save(image, "PNG")

    def read() -> str:
        result = picture.chunk("page.png", image.getvalue(), "owner", "English")
        assert len(result) == 1
        return result[0]["content_with_weight"]

    assert read() == remote_text
    assert calls == 0
    with pytest.raises(OSError, match="missing weights"):
        read()
    assert calls == 1
    assert read() == read() == "Local text produced after the weights become available."
    assert calls == 2


def test_concurrent_image_workers_share_one_local_ocr_instance(monkeypatch: pytest.MonkeyPatch) -> None:
    from core.app import picture

    workers = 8
    start = Barrier(workers)
    entered = Event()
    release = Event()
    # Avoid loading the real weights while retaining the declared OCR type.
    instance = Mock(spec=picture.OCR)

    def construct() -> Any:
        entered.set()
        assert release.wait(timeout=10)
        return instance

    constructor = Mock(side_effect=construct)
    monkeypatch.setattr(picture, "OCR", constructor)
    monkeypatch.setattr(picture, "_ocr", None)

    def get_reader() -> Any:
        start.wait(timeout=10)
        return picture._get_ocr()

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(get_reader) for _ in range(workers)]
        try:
            assert entered.wait(timeout=10)
        finally:
            release.set()
        assert all(future.result(timeout=10) is instance for future in futures)
    constructor.assert_called_once_with()


@pytest.fixture
def image_worker(monkeypatch: pytest.MonkeyPatch, db: Session) -> tuple[Any, bytes, Mock, Mock]:
    from core.app import picture

    monkeypatch.setattr(picture, "db_connection", lambda: nullcontext(db))
    monkeypatch.setattr(picture, "get_tenant_default_model_by_type", Mock(side_effect=LookupError("No default image2text model is set.")))
    local = Mock(return_value=[(None, ("  invoice 42 ", 0.99))])
    monkeypatch.setattr(picture, "_get_ocr", lambda: local)
    image = BytesIO()
    Image.new("RGB", (64, 64)).save(image, "PNG")
    return picture, image.getvalue(), local, Mock()


def test_short_local_text_is_kept_and_reported_as_degraded(image_worker: tuple[Any, bytes, Mock, Mock]) -> None:
    picture, data, local, callback = image_worker
    chunks = picture.chunk("page.png", data, "owner", "English", callback=callback)
    assert [chunk["content_with_weight"] for chunk in chunks] == ["invoice 42"]
    assert chunks[0]["doc_type_kwd"] == "image"
    local.assert_called_once()
    warnings = [call.kwargs["msg"] for call in callback.call_args_list if call.kwargs.get("msg", "").startswith("[WARN]")]
    assert len(warnings) == 1 and "No default image2text model is set." in warnings[0]
    assert not any(call.kwargs.get("prog") == -1 or call.args[:1] == (0.8,) for call in callback.call_args_list)


def test_no_text_and_no_vision_is_still_a_failure(image_worker: tuple[Any, bytes, Mock, Mock]) -> None:
    picture, data, local, callback = image_worker
    local.return_value = [(None, ("  \n ", 0.99))]
    assert picture.chunk("blank.png", data, "owner", "English", callback=callback) == []
    callback.assert_called_with(prog=-1, msg="No default image2text model is set.")


@pytest.mark.parametrize(("description", "expected"), [("invoice 42", "invoice 42"), ("receipt", "invoice 42\nreceipt")])
def test_vision_adds_only_distinct_text(image_worker: tuple[Any, bytes, Mock, Mock], monkeypatch: pytest.MonkeyPatch, description: str, expected: str) -> None:
    picture, data, _, callback = image_worker
    monkeypatch.setattr(picture, "get_tenant_default_model_by_type", Mock(return_value={}))
    describe = Mock(return_value=description)
    monkeypatch.setattr(picture, "LLMBundle", Mock(return_value=SimpleNamespace(describe=describe)))
    chunks = picture.chunk("page.png", data, "owner", "English", callback=callback)
    assert [chunk["content_with_weight"] for chunk in chunks] == [expected]
    describe.assert_called_once()


def test_vision_cancellation_never_falls_back_to_ocr(image_worker: tuple[Any, bytes, Mock, Mock]) -> None:
    picture, data, _, callback = image_worker
    picture.get_tenant_default_model_by_type.side_effect = TaskCanceledException("cancelled")
    with pytest.raises(TaskCanceledException):
        picture.chunk("page.png", data, "owner", "English", callback=callback)


@pytest.mark.parametrize("description", ["  ", "**ERROR**: private provider detail"])
def test_failed_description_does_not_pollute_short_ocr(image_worker: tuple[Any, bytes, Mock, Mock], monkeypatch: pytest.MonkeyPatch, description: str) -> None:
    picture, data, _, callback = image_worker
    monkeypatch.setattr(picture, "get_tenant_default_model_by_type", Mock(return_value={}))
    monkeypatch.setattr(picture, "LLMBundle", Mock(return_value=SimpleNamespace(describe=Mock(return_value=description))))
    chunks = picture.chunk("page.png", data, "owner", "English", callback=callback)
    assert [chunk["content_with_weight"] for chunk in chunks] == ["invoice 42"]
    assert callback.call_args.kwargs["msg"].startswith("[WARN]")
    assert "private provider detail" not in str(callback.call_args_list)


def test_sync_ocr_failure_does_not_persist_negative_task_progress(image_worker: tuple[Any, bytes, Mock, Mock], monkeypatch: pytest.MonkeyPatch) -> None:
    import requests

    from core.llm.ocr_model import PaddleOCROcrModel

    picture, data, local, callback = image_worker
    parser = PaddleOCROcrModel({"paddleocr_api_url": "http://ocr.local/ocr", "paddleocr_algorithm": "PP-OCRv6"}, "model")
    monkeypatch.setattr(picture, "get_ocr_model_reference", Mock(return_value="a" * 32))
    monkeypatch.setattr(picture, "get_model_config_by_type_and_name", Mock(return_value={}))
    monkeypatch.setattr(picture, "LLMBundle", Mock(return_value=SimpleNamespace(mdl=parser)))
    post = Mock(side_effect=requests.Timeout("private endpoint detail"))
    monkeypatch.setattr(model_http, "post", post)
    chunks = picture.chunk("page.png", data, "owner", "English", callback=callback, parser_config={"layout_recognize": "PaddleOCR"})
    assert [chunk["content_with_weight"] for chunk in chunks] == ["invoice 42"]
    post.assert_called_once()
    assert post.call_args.kwargs["json"]["fileType"] == 1
    local.assert_called_once()
    assert all(not call.args or call.args[0] >= 0 for call in callback.call_args_list)
    assert "private endpoint detail" not in str(callback.call_args_list)


@pytest.mark.parametrize("answer", ["A bird lands.\nA wave recedes.", "  ", "**ERROR**: internal provider response"])
def test_video_response_is_indexed_once_or_rejected(image_worker: tuple[Any, bytes, Mock, Mock], monkeypatch: pytest.MonkeyPatch, answer: str) -> None:
    picture, _, local, callback = image_worker
    chat = AsyncMock(return_value=answer)
    monkeypatch.setattr(picture, "get_tenant_default_model_by_type", Mock(return_value={}))
    monkeypatch.setattr(picture, "LLMBundle", Mock(return_value=SimpleNamespace(async_chat=chat)))
    tokenize = Mock(wraps=picture.tokenize)
    monkeypatch.setattr(picture, "tokenize", tokenize)
    chunks = picture.chunk("clip.MP4", b"sample", "owner", "English", callback=callback, parser_config={"video_prompt": "Describe."})
    chat.assert_awaited_once_with(system="", history=[], gen_conf={}, video_bytes=b"sample", filename="clip.MP4", video_prompt="Describe.")
    local.assert_not_called()
    if answer.strip() and not answer.startswith("**ERROR**:"):
        assert [(row["doc_type_kwd"], row["content_with_weight"]) for row in chunks] == [("video", answer)]
        tokenize.assert_called_once()
        assert tokenize.call_args.args[1] == answer
    else:
        assert not chunks
        tokenize.assert_not_called()
        callback.assert_called_once_with(prog=-1, msg="No usable video description.")


def test_video_cancellation_propagates_and_provider_failure_is_not_indexed(image_worker: tuple[Any, bytes, Mock, Mock], monkeypatch: pytest.MonkeyPatch) -> None:
    picture, _, _, callback = image_worker
    chat = AsyncMock(side_effect=[TaskCanceledException("canceled"), RuntimeError("private detail")])
    monkeypatch.setattr(picture, "get_tenant_default_model_by_type", Mock(return_value={}))
    monkeypatch.setattr(picture, "LLMBundle", Mock(return_value=SimpleNamespace(async_chat=chat)))
    with pytest.raises(TaskCanceledException):
        picture.chunk("clip.mp4", b"sample", "owner", "English", callback=callback)
    callback.assert_not_called()
    assert picture.chunk("clip.mp4", b"sample", "owner", "English", callback=callback) == []
    callback.assert_called_once_with(prog=-1, msg="Video description failed (RuntimeError).")


async def test_video_worker_emits_one_index_record(image_worker: tuple[Any, bytes, Mock, Mock], monkeypatch: pytest.MonkeyPatch, db: Session) -> None:
    from core.svr import task_executor

    picture, _, _, callback = image_worker
    text = "A bird lands.\nA wave recedes."
    chat = AsyncMock(return_value=text)
    monkeypatch.setattr(picture, "get_tenant_default_model_by_type", Mock(return_value={}))
    monkeypatch.setattr(picture, "LLMBundle", Mock(return_value=SimpleNamespace(async_chat=chat)))
    monkeypatch.setattr(task_executor.File2DocumentService, "get_storage_address", lambda *a, **kw: ("scratch", "clip.mp4"))
    monkeypatch.setattr(task_executor, "get_storage_binary", AsyncMock(return_value=b"sample"))
    task = {
        "id": "task",
        "doc_id": "source",
        "kb_id": "kb",
        "tenant_id": "owner",
        "location": "clip.mp4",
        "name": "clip.mp4",
        "parser_id": "picture",
        "language": "English",
        "size": 6,
        "from_page": 0,
        "to_page": 1,
        "parser_config": {"enable_children": True, "children_delimiter": "\n"},
        "kb_parser_config": {},
    }
    chunks = await task_executor.build_chunks(task, callback, db)
    chat.assert_awaited_once()
    assert [(c["doc_id"], c["chunk_order_int"], c["content_with_weight"]) for c in chunks] == [("source", 0, text)]
