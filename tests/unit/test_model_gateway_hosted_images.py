"""A hosted image is part of a Responses request, billed separately from its chat model."""

import json
from dataclasses import replace
from decimal import Decimal
from typing import Any

import httpx
import pytest

from api.model_gateway import pricing
from api.model_gateway.pricing import ModelPrice, PriceTable, Rates
from api.model_gateway.usage import ResponsesUsageTap, responses_usage_from_payload
from tests.unit.test_model_gateway_pricing import _IMAGE_MODEL
from tests.unit.test_model_gateway_relay import _SSE, AUTH, Chunks, Gateway
from tests.unit.test_model_gateway_responses import _ANSWER, _REQUEST, RESPONSES, _event, _serving
from tests.unit.test_model_gateway_responses_bridge import _chat_completion

_TOOL = {"type": "image_generation", "model": "gpt-image-2.6-sunburst"}
_ITEM = {"id": "ig_1", "type": "image_generation_call", "status": "completed", "result": "base64", "revised_prompt": "private"}
_USAGE = {
    "input_tokens": 20,
    "input_tokens_details": {"text_tokens": 10, "image_tokens": 10},
    "output_tokens": 1000,
    "total_tokens": 1020,
    "cached_tokens": 7,
    "cached_tokens_details": {"cached_text_tokens": 3, "cached_image_tokens": 4},
}
_PRICE = Decimal("0.03009475")
_RATES = {**_IMAGE_MODEL, "cache_read_input_token_cost": 1.25e-6, "cache_read_input_image_token_cost": 2e-6}


@pytest.fixture(autouse=True)
def _image_price(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pricing, "default_table", lambda: PriceTable({_TOOL["model"]: _RATES}))


def _response(**fields: Any) -> dict[str, Any]:
    return {**_ANSWER, "output": [_ITEM], "tool_usage": {"image_gen": _USAGE}, "tools": [_TOOL], **fields}


@pytest.mark.parametrize("stream", [True, False])
def test_a_tool_is_billed_once_alongside_the_primary_model(stream: bool) -> None:
    answer = _response(output=[_ITEM, {**_ITEM, "id": "ig_2"}], tools=[])
    event = _event("response.completed", response=answer)
    chunks = [
        _event("response.image_generation_call.partial_image", item_id="ig_1", partial_image_b64="preview"),
        _event("response.output_item.done", item=_ITEM, output_index=0),
        _event("response.output_item.done", item=_ITEM, output_index=0),
        event,
    ]
    gateway = Gateway(lambda _: httpx.Response(200, headers=_SSE, stream=Chunks(chunks)) if stream else httpx.Response(200, json=answer))
    model = _serving(gateway)
    gateway.store.models[model.name] = replace(model, upstream=replace(model.upstream, factory="OpenAI"), price=ModelPrice(base=Rates(Decimal("1"), Decimal("2")), source="test"))
    response = gateway.call("POST", RESPONSES, headers=AUTH, json={**_REQUEST, "stream": stream, "tools": [_TOOL]})
    assert response.status_code == 200
    if stream:
        assert response.content == b"".join(chunks)
    else:
        assert response.json() == answer
    (record,) = gateway.store.records
    usage = record.usage
    assert usage.total_tokens == 53 and usage.generated_images == 2
    assert usage.hosted_image_cost == _PRICE
    assert record.image_cost == _PRICE
    assert record.base_cost == 55 and record.cost == 55 + _PRICE
    assert usage.details and usage.details["image_generation"]["total_tokens"] == 1020
    assert usage.details["image_generation"]["calls"] == 2
    assert not any(secret in json.dumps(usage.details) for secret in ("private", "base64", "preview"))


@pytest.mark.parametrize("eol", [b"\n", b"\r\n"])
@pytest.mark.parametrize("kind", ["response.completed", "response.incomplete", "response.failed"])
def test_large_result_passes_unchanged_even_when_it_precedes_type_and_billing(eol: bytes, kind: str) -> None:
    value = 'x\\"' + "A" * (2**21) + '"usage": {"input_tokens": 42}'
    response = _response(output=[{**_ITEM, "result": value}])
    payload = {"response": response, "type": kind}
    event = b"data: " + json.dumps(payload).encode() + eol * 2
    chunks = [event[i : i + 65536] for i in range(0, len(event) - 3, 65536)]
    chunks[-1] = chunks[-1][:-3]
    chunks.append(event[-3:])
    tap = ResponsesUsageTap()
    forwarded = b"".join(tap.feed(chunk) for chunk in chunks) + tap.flush()
    assert forwarded == event
    assert tap.finished and tap.usage.total_tokens == 53
    assert tap.usage.generated_images == 1 and tap.usage.hosted_image_cost == _PRICE


def test_completed_items_survive_disconnect_and_missing_base_usage() -> None:
    tap = ResponsesUsageTap()
    tap.feed(_event("response.output_item.done", item=_ITEM, output_index=1))
    assert not tap.finished and tap.usage.generated_images == 1 and tap.usage.hosted_image_cost is None
    tap.feed(_event("response.incomplete", response=_response(usage=None, output=[])))
    assert tap.finished and tap.usage.source == "unavailable" and tap.usage.generated_images == 1
    assert tap.usage.hosted_image_cost == _PRICE


@pytest.mark.parametrize("done_id,final_id", [(None, "ig_123"), ("ig_123", None), (None, None)])
def test_output_index_links_snapshots_when_either_id_is_missing(done_id: str | None, final_id: str | None) -> None:
    tap = ResponsesUsageTap()
    done = _event("response.output_item.done", item={**_ITEM, "id": done_id}, output_index=1)
    # Two outputs can have identical bytes. Only the second has already been observed.
    answer = _response(output=[_ITEM, {**_ITEM, "id": final_id}])
    final = _event("response.completed", response=answer)
    wire = done + done + final + final
    assert tap.feed(wire) == wire
    assert tap.usage.details and tap.usage.details["image_generation"]["calls"] == 2
    assert tap.usage.generated_images == 2 and tap.usage.hosted_image_cost == _PRICE


def test_a_failed_call_can_consume_tokens_without_producing_an_image() -> None:
    usage = responses_usage_from_payload(_response(output=[{**_ITEM, "status": "failed", "result": None}]))
    assert usage.generated_images == 0 and usage.hosted_image_cost == _PRICE
    assert usage.details and usage.details["image_generation"]["calls"] == 1


def test_cached_images_count_toward_the_price_tier(monkeypatch: pytest.MonkeyPatch) -> None:
    entry = {
        **_IMAGE_MODEL,
        "input_cost_per_token_above_1k_tokens": 1e-5,
        "output_cost_per_image_token_above_1k_tokens": 6e-5,
        "cache_read_input_image_token_cost": 2e-6,
    }
    monkeypatch.setattr(pricing, "default_table", lambda: PriceTable({_TOOL["model"]: entry}))
    image_usage = {
        "input_tokens": 1001,
        "input_tokens_details": {"text_tokens": 1000, "image_tokens": 1},
        "cached_tokens": 1,
        "cached_tokens_details": {"cached_text_tokens": 0, "cached_image_tokens": 1},
        "output_tokens": 1000,
    }
    usage = responses_usage_from_payload(_response(tool_usage={"image_gen": image_usage}))
    assert usage.hosted_image_cost == Decimal("0.070002")


@pytest.mark.parametrize("omit", ["input_cost_per_image_token", "output_cost_per_image_token", "cache_read_input_image_token_cost", "cache_read_input_token_cost"])
def test_missing_rates_do_not_become_zero(monkeypatch: pytest.MonkeyPatch, omit: str) -> None:
    entry = _RATES.copy()
    del entry[omit]
    monkeypatch.setattr(pricing, "default_table", lambda: PriceTable({_TOOL["model"]: entry}))
    usage = responses_usage_from_payload(_response())
    assert usage.hosted_image_cost is None and usage.details and usage.details["image_generation"]["cost_status"] == "unknown"


@pytest.mark.parametrize("tools", [[{**_TOOL, "model": "unlisted"}], [_TOOL, {**_TOOL, "model": "another"}]])
def test_unknown_image_model_keeps_only_the_known_chat_fee(tools: list[dict[str, str]]) -> None:
    gateway = Gateway(lambda _: httpx.Response(200, json=_response(tools=tools)))
    model = _serving(gateway)
    gateway.store.models[model.name] = replace(model, upstream=replace(model.upstream, factory="OpenAI"), price=ModelPrice(base=Rates(Decimal("1"), Decimal("2")), source="test"))
    response = gateway.call("POST", RESPONSES, headers=AUTH, json={**_REQUEST, "tools": [_TOOL]})
    assert response.status_code == 200
    record = gateway.only_record()
    assert record.usage.generated_images == 1 and record.image_cost is None
    assert record.base_cost == record.cost == 55
    assert record.usage.details and record.usage.details["image_generation"]["cost_status"] == "unknown"


@pytest.mark.parametrize("missing", [{"tools": []}, {"tool_usage": None}, {"tool_usage": {"image_gen": {"input_tokens": True}}}, {"tools": [_TOOL, {**_TOOL, "model": "another"}]}])
def test_incomplete_information_keeps_base_usage_and_marks_image_cost_unknown(missing: dict[str, Any]) -> None:
    usage = responses_usage_from_payload(_response(**missing))
    assert usage.total_tokens == 53 and usage.generated_images == 1
    assert usage.hosted_image_cost is None and usage.details and usage.details["image_generation"]["cost_status"] == "unknown"


def test_an_unused_tool_is_not_a_generation() -> None:
    usage = responses_usage_from_payload(_response(output=[], tool_usage={"image_gen": {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}}))
    assert usage.generated_images is None and "image_generation" not in (usage.details or {})


def test_forced_generation_is_not_silently_bridged() -> None:
    gateway = Gateway(lambda _: httpx.Response(404))
    _serving(gateway, responses=False)
    response = gateway.call("POST", RESPONSES, headers=AUTH, json={**_REQUEST, "tools": [_TOOL], "tool_choice": "required"})
    assert response.status_code == 400 and response.json()["error"]["code"] == "image_tool_unavailable"
    assert not gateway.upstream_requests


def test_optional_image_tool_is_not_billed_when_bridged() -> None:
    gateway = Gateway(_chat_completion)
    _serving(gateway, responses=False)
    response = gateway.call("POST", RESPONSES, headers=AUTH, json={**_REQUEST, "tools": [_TOOL]})
    assert response.status_code == 200 and "tools" not in gateway.upstream_json()
    record = gateway.only_record()
    assert record.usage.generated_images is None and record.image_cost is None
    assert record.usage.total_tokens == 1230
