"""Extractor tags from scoped examples and the optional authorized model."""

import asyncio
from copy import deepcopy
from io import BytesIO
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from openpyxl import Workbook

from core.flow.extractor import extractor_tag as tags
from core.flow.extractor.extractor import Extractor
from tests.unit.test_flow_extractor_auto import node


def test_file_rows_share_csv_boundaries_and_headerless_sheets() -> None:
    rows = [("prefix\nRAGFlow, the\nguide", ("RAG", "ops_example")), ("中文", ("测试",))]
    csv = '\ufeffprefix\r\n"RAGFlow, the\r\nguide","RAG, ops.example, ops_example"\r\n\r\n中文,测试'
    assert tags.parse_examples(csv.encode(), "labels.CSV") == rows
    text = "prefix\nRAGFlow, the\nguide\tRAG,ops.example\n中文\t测试"
    assert tags.parse_examples(text.encode(), "labels.txt") == rows
    workbook = Workbook()
    data = BytesIO()
    for i, (content, names) in enumerate(rows):
        sheet = workbook.active if not i else workbook.create_sheet()
        sheet.append([content, ",".join(names)])
    workbook.save(data)
    workbook.close()
    assert tags.parse_examples(data.getvalue(), "labels.xlsx") == rows
    assert tags.parse_examples(b"only\none\ncolumn", "empty.csv") == []


@pytest.mark.parametrize(
    ("payload", "name"), [(b"row,tag", "invalid"), (b"row,tag", "invalid.xls"), (b"\xff", "invalid.txt"), (b"ok,first\n" + b"x" * (1 + 2**20), "large.csv")], ids=["extension", "xls", "UTF8", "excess"]
)
def test_invalid_source_is_not_partially_used(payload: bytes, name: str) -> None:
    with pytest.raises(ValueError):
        tags.parse_examples(payload, name)


@pytest.fixture
def index() -> tags.TagIndex:
    return tags.build_index(tags.TagFile("owner", "f", "bucket", "file", "labels.csv", 0, 1, "English"), [("apple pear", ("fruit", "fresh", "food")), ("apple tree", ("fruit",))])


def test_matching_uses_sets_and_keeps_small_source_confidence(index: tags.TagIndex) -> None:
    assert index.proportions == {"fruit": 3 / 1004, "fresh": 2 / 1004, "food": 2 / 1004}
    assert round(0.2 / 1001 / (2 / 1001)) == 0
    assert index.match("apple apple", 2) == index.match("apple pear", 2) == {"fresh": 1, "food": 1}
    assert index.match("apple rock", 2) == index.match("", 1) == {}


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ('<think>{"a":9}</think>\n```json\n{"tags":{"ops.example":9,"alien":10}}\n```', {"ops_example": 9}),
        ('Answer: {"ops.example":9,"a":6.1}', {"ops_example": 9}),
        ('{"b":8,"a":8}', {"a": 8}),
        ('**ERROR** {"a":2}', {}),
        ('{"a":true,"b":"9"}', {}),
        ('{"a":-1,"b":11}', {}),
        ('{"a":NaN,"b":Infinity}', {}),
        ("garbage", {}),
    ],
)
def test_scores_are_bounded_and_restricted_to_known_labels(raw: str, expected: dict[str, int]) -> None:
    assert tags.parse_response(raw, {"ops_example": 1.0, "a": 1.0, "b": 1.0}, 1) == expected


@pytest.mark.parametrize("params", [{"auto_tags": 0, "tag_file_id": "f"}, {"auto_tags": 3}, {"auto_tags": 1, "tag_file_id": "  "}])
async def test_disabled_does_not_open_files_or_models(monkeypatch: pytest.MonkeyPatch, params: dict[str, Any]) -> None:
    monkeypatch.setattr(tags, "resolve_index", lambda *_: pytest.fail("unexpected tag source lookup"))
    monkeypatch.setattr(Extractor, "_load_chat_model", lambda *_: pytest.fail("unexpected model lookup"))
    original = [{"text": "apple"}]
    result = await node(llm_id="unavailable", **params).invoke(chunks=original)
    assert result["chunks"] == original


async def test_unauthorized_source_never_calls_a_model(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    def fail(*args: Any) -> None:
        raise LookupError("sensitive blob address")

    monkeypatch.setattr(tags, "resolve_index", fail)
    monkeypatch.setattr(Extractor, "_load_chat_model", lambda *_: pytest.fail("unexpected model lookup"))
    original = [{"text": "private example"}]
    result = await node(auto_tags=2, tag_file_id="denied", llm_id="chosen").invoke(chunks=original)
    assert result["chunks"] == original
    assert "sensitive blob address" not in caplog.text and "private example" not in caplog.text


async def test_auto_tags_authorization_cache_concurrency_and_partial_failure(index: tags.TagIndex, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    cache: dict[str, str] = {}
    active = maximum = 0
    calls: list[str] = []

    def write(key: str, value: str, ttl: int) -> None:
        assert ttl == 86400 and "river" not in key and "owner" not in key
        cache[key] = value

    async def predict(prompt: str, messages: list[dict[str, str]], *_args: Any, **kwargs: Any) -> str:
        nonlocal active, maximum
        active += 1
        maximum = max(active, maximum)
        text = messages[0]["content"]
        calls.append(text)
        assert "wrong" not in prompt and "apple pear" in prompt
        try:
            await asyncio.sleep(0.01)
            if text == "fail":
                raise RuntimeError("sensitive model details")
            return '{"fruit":7,"invalid":10}'
        finally:
            active -= 1

    model = SimpleNamespace(max_length=256, async_chat=predict)
    monkeypatch.setattr(tags, "resolve_index", lambda *_: index)
    monkeypatch.setattr(tags, "REDIS_CONN", SimpleNamespace(get=cache.get, set=write))
    monkeypatch.setattr(Extractor, "_load_chat_model", lambda *_: (model, None))
    component = node(auto_tags=1, tag_file_id="f", llm_id="chosen")
    original: list[dict[str, Any]] = [{"content_with_weight": "apple pear", "text": "wrong", "tag_kwd": ["old"]}, {"text": "apple", "tag_feas": {"old": 4}}, {"text": " "}]
    first = await component.invoke(chunks=original)
    assert not calls and first["chunks"][0]["tag_feas"] == {"fresh": 1}
    assert first["chunks"][0]["tag_kwd"] == ["old"] and first["chunks"][1:] == original[1:]
    original.extend([{"text": "fail"}, {"text": "pear tree leaf " * 300}, *({"text": f"river {i % 21}"} for i in range(22))])
    before = deepcopy(original)
    result = await component.invoke(chunks=original)
    assert result["chunks"][0]["tag_feas"] == {"fresh": 1} and "tag_feas" not in result["chunks"][3]
    assert all(row["tag_feas"] == {"fruit": 7} for row in result["chunks"][4:])
    assert original == before and 1 < maximum <= 8 and len(calls) == 23 and len(cache) == 22
    assert len(max(calls, key=len)) < len(original[4]["text"])
    assert "sensitive model details" not in caplog.text
    assert (await component.invoke(chunks=original))["chunks"] == result["chunks"]
    assert len(calls) == 24 and calls[-1] == "fail"
    monkeypatch.setattr(Extractor, "_load_chat_model", lambda *_: (_ for _ in ()).throw(LookupError("revoked")))
    assert (await component.invoke(chunks=original))["chunks"][4:] == original[4:]


async def test_timeout_and_caller_cancellation_never_leave_predictions_running(index: tags.TagIndex, monkeypatch: pytest.MonkeyPatch) -> None:
    entered = asyncio.Event()
    stopped = asyncio.Event()

    async def never(messages: list[dict[str, Any]]) -> str:
        entered.set()
        try:
            await asyncio.Future()
        finally:
            stopped.set()
        return ""

    monkeypatch.setattr(tags, "resolve_index", lambda *_: index)
    monkeypatch.setattr(tags, "REDIS_CONN", SimpleNamespace(get=lambda *_: None))
    monkeypatch.setattr(tags, "_MODEL_TIMEOUT", 0.02)
    original = [{"text": "river"}]
    await tags.run_auto_tags(original, "owner", "f", "English", 1, "model", AsyncMock(return_value=("model", 256)), never)
    assert entered.is_set() and stopped.is_set() and "tag_feas" not in original[0]
    entered.clear()
    stopped.clear()
    monkeypatch.setattr(tags, "_MODEL_TIMEOUT", 60)
    job = asyncio.create_task(tags.run_auto_tags(original, "owner", "f", "English", 1, "model", AsyncMock(return_value=("model", 256)), never))
    await asyncio.wait_for(entered.wait(), 2)
    job.cancel()
    with pytest.raises(asyncio.CancelledError):
        await job
    assert stopped.is_set() and "tag_feas" not in original[0]


def test_label_with_multiline_invalid_record_keeps_raw_text() -> None:
    source = '"first\nitem",tag\n\n"raw\r\nline",extra,column\nnext,a.b'
    assert tags.parse_examples(source.encode(), "labels.csv") == [("first\nitem", ("tag",)), ('"raw\nline",extra,column\nnext', ("a_b",))]


async def test_optional_default_model_is_authorized_before_each_cache_read(index: tags.TagIndex, monkeypatch: pytest.MonkeyPatch) -> None:
    cache: dict[str, str] = {}
    prepare = AsyncMock(side_effect=[("first", 1024), ("first", 1024), ("other", 1024), LookupError("inactive")])
    predict = AsyncMock(side_effect=['<think>secret</think>{"fresh":7,"other":"</think>"}', '{"fresh":6}'])
    monkeypatch.setattr(tags, "resolve_index", lambda *_: index)
    monkeypatch.setattr(tags, "REDIS_CONN", SimpleNamespace(get=cache.get, set=lambda key, value, ttl: cache.update({key: value})))
    for score in [7, 7, 6, None]:
        rows: list[dict[str, Any]] = [{"text": "apple pear"}, {"text": "river"}]
        await tags.run_auto_tags(rows, "owner", "f", "English", 1, "", prepare, predict)
        assert rows[0]["tag_feas"] == {"fresh": 1}
        assert rows[1].get("tag_feas") == ({"fresh": score} if score else None)
    assert prepare.await_count == 4 and predict.await_count == 2 and len(cache) == 2
