"""Image admission on each data-plane protocol, against controlled upstreams."""

from dataclasses import replace
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from api.model_gateway.limits import IMAGE_USD, Limits, Quota
from api.model_gateway.schemas import GatewayKeyCreate
from tests.unit.test_model_gateway_hosted_images import _TOOL, _response
from tests.unit.test_model_gateway_image_edits import _ANSWER, EDITS
from tests.unit.test_model_gateway_relay import AUTH, IMAGES_URL, Gateway, _image_gateway
from tests.unit.test_model_gateway_responses import _REQUEST, RESPONSES, _serving

_BODY = {"model": "image-default", "prompt": "a cat"}


def _gateway() -> Gateway:
    gateway = _image_gateway(lambda _: httpx.Response(200, json=_ANSWER), frozen=True)
    model = gateway.store.models["image-default"]
    assert not isinstance(model, list)
    gateway.store.models["image-default"] = replace(model, upstream=replace(model.upstream, image_edits=True))
    return gateway


def test_image_controls_accept_one_daily_budget_and_optional_positive_rate() -> None:
    quota = {"window": "day", "unit": IMAGE_USD, "limit": 0.05}
    key = GatewayKeyCreate.model_validate({"name": "art", "ipm_limit": 1, "quotas": [quota]})
    assert key.ipm_limit == 1 and key.quotas and key.quotas[0].model_dump() == quota
    for invalid in ({"ipm_limit": 0}, {"quotas": [quota, quota]}, {"quotas": [{**quota, "window": "month"}]}):
        with pytest.raises(ValidationError):
            GatewayKeyCreate.model_validate({"name": "art", **invalid})


def test_image_generation_and_edit_share_one_limit_counting_neither_inputs_nor_masks() -> None:
    gateway = _gateway()
    gateway.store.caller = replace(gateway.store.caller, limits=Limits(ipm=4))
    files = {"image": ("cat.png", b"image"), "mask": ("mask.png", b"mask")}
    assert gateway.call("POST", EDITS, headers=AUTH, data={**_BODY, "n": "2"}, files=files).status_code == 200
    assert gateway.call("POST", IMAGES_URL, headers=AUTH, json={**_BODY, "n": 3}).status_code == 429
    assert gateway.call("POST", IMAGES_URL, headers=AUTH, json={**_BODY, "n": 2}).status_code == 200
    assert gateway.call("POST", EDITS, headers=AUTH, data=_BODY, files=files).status_code == 429
    assert len(gateway.upstream_requests) == 2
    usage = gateway.call("GET", "/v1/usage", headers=AUTH).json()
    assert usage["limits"]["ipm"] == 4


def test_a_rate_limited_edit_refuses_ambiguous_counts_before_forwarding() -> None:
    gateway = _gateway()
    gateway.store.caller = replace(gateway.store.caller, limits=Limits(ipm=3))
    for n in ([("n", (None, "1")), ("n", (None, "3"))], [("n", ("file", b"3"))], [("n", (None, "0"))]):
        response = gateway.call("POST", EDITS, headers=AUTH, data=_BODY, files=[("image", ("cat.png", b"cat")), *n])
        assert response.status_code == 400
    assert not gateway.upstream_requests


@pytest.mark.parametrize("n", [0, -2, True, None, "2", 1.5])
def test_bad_generation_counts_are_rejected_before_forwarding(n: Any) -> None:
    gateway = _gateway()
    gateway.store.caller = replace(gateway.store.caller, limits=Limits(ipm=3))
    response = gateway.call("POST", IMAGES_URL, headers=AUTH, json={**_BODY, "n": n})
    assert response.status_code == 400 and not gateway.upstream_requests


def test_layer_decomposition_admits_the_upper_bound_including_the_base_image() -> None:
    gateway = _gateway()
    gateway.store.caller = replace(gateway.store.caller, limits=Limits(ipm=5))
    body = {**_BODY, "layer_decomposition": True}
    assert gateway.call("POST", IMAGES_URL, headers=AUTH, json=body).status_code == 429
    body["layer_decomposition_options"] = {"max_images": 5}
    assert gateway.call("POST", IMAGES_URL, headers=AUTH, json=body).status_code == 200
    assert gateway.call("POST", IMAGES_URL, headers=AUTH, json=_BODY).status_code == 429


def test_a_limited_hosted_tool_requires_an_upper_bound_and_leaves_text_available() -> None:
    gateway = Gateway(lambda _: httpx.Response(200, json=_response()), frozen=True)
    _serving(gateway)
    gateway.store.caller = replace(gateway.store.caller, limits=Limits(ipm=2))
    body = {**_REQUEST, "tools": [_TOOL]}
    assert gateway.call("POST", RESPONSES, headers=AUTH, json=body).status_code == 400
    assert gateway.call("POST", RESPONSES, headers=AUTH, json={**body, "max_tool_calls": 2}).status_code == 200
    assert gateway.call("POST", RESPONSES, headers=AUTH, json={**body, "max_tool_calls": 1}).status_code == 429
    assert gateway.call("POST", RESPONSES, headers=AUTH, json=_REQUEST).status_code == 200
    assert gateway.call("POST", RESPONSES, headers=AUTH, json={**body, "tool_choice": "none"}).status_code == 200
    assert len(gateway.upstream_requests) == 3


def test_spent_image_budget_stops_hosted_tools_but_not_plain_responses() -> None:
    gateway = Gateway(lambda _: httpx.Response(200, json=_response()))
    _serving(gateway)
    gateway.store.caller = replace(gateway.store.caller, quotas=(Quota(100, "day", IMAGE_USD),))
    gateway.store.used_cost = 110
    response = gateway.call("POST", RESPONSES, headers=AUTH, json={**_REQUEST, "tools": [_TOOL]})
    assert response.status_code == 429 and response.json()["error"]["code"] == "insufficient_quota"
    assert gateway.call("POST", RESPONSES, headers=AUTH, json=_REQUEST).status_code == 200
    assert len(gateway.upstream_requests) == 1
