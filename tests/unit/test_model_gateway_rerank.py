"""``/v1/rerank``: address rules against the rerank drivers, the DashScope dialect, relay and usage."""

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any

import httpx
import pytest

from api.model_gateway import rerank
from api.model_gateway.catalog import DASHSCOPE, RELAY_FACTORIES, ModelUnavailable, UpstreamTarget, relay_types, upstream_from_config
from api.model_gateway.health import HEALTHY, HealthTarget, probe_body
from api.model_gateway.store import ResolvedModel
from api.model_gateway.usage import usage_from_payload
from tests.unit.test_model_gateway_health import _round
from tests.unit.test_model_gateway_relay import AUTH, Gateway

MODEL_ID = "d" * 32
RERANK = "/v1/rerank"
_BASE_URLS = ["", "http://m.internal:8000", "http://m.internal:8000/", "http://m.internal:8000/v1", "http://m.internal:8000/v1/rerank", "http://m.internal:8000/proxy"]
# Providers whose driver posts the Cohere/Jina request with ``requests`` to an address it keeps on itself.
_PLAIN = sorted(factory for factory in RELAY_FACTORIES if "rerank" in relay_types(factory) and factory not in {"VLLM", "Tongyi-Qianwen"})
_REQUEST = {"model": "rerank-default", "query": "what is a gateway?", "documents": ["a relay", "a fruit"], "top_n": 2, "return_documents": False}
_COHERE_ANSWER = {"id": "r1", "results": [{"index": 0, "relevance_score": 0.9}, {"index": 1, "relevance_score": 0.1}], "meta": {"tokens": {"input_tokens": 11}}}
_DASHSCOPE_ANSWER = {
    "output": {"results": [{"index": 0, "relevance_score": 0.9, "document": {"text": "a relay"}}, {"index": 1, "relevance_score": 0.1}]},
    "usage": {"total_tokens": 14},
    "request_id": "ds-1",
}


def _config(factory: str, base_url: str, name: str = "served-model") -> dict[str, str]:
    return {"llm_factory": factory, "api_base": base_url, "llm_name": name, "api_key": "upstream-key"}


def test_every_provider_with_a_usable_rerank_driver_is_relayed():
    from core.llm import RerankModel

    relayed = {factory for factory in RELAY_FACTORIES if "rerank" in relay_types(factory)}

    # LM-Studio's driver is a stub that cannot rerank.
    assert relayed == {factory for factory in RELAY_FACTORIES if factory in RerankModel} - {"LM-Studio"}
    assert set(_PLAIN) | {"VLLM", "Tongyi-Qianwen"} == relayed
    with pytest.raises(ModelUnavailable) as raised:
        upstream_from_config(_config("DeepSeek", ""), MODEL_ID, "rerank")
    assert raised.value.reason == "endpoint_not_supported"


@pytest.mark.parametrize(
    ("factory", "path", "expected"),
    [
        ("PPIO", "/proxy", "/proxy/rerank"),
        ("PPIO", "/proxy/openai/", "/proxy/openai/rerank"),
        ("PPIO", "/proxy/v1/rerank/", "/proxy/v1/rerank"),
        ("NovitaAI", "/proxy/v1/", "/proxy/v1/rerank"),
        ("NovitaAI", "/proxy/openai/", "/proxy/openai/rerank"),
        ("NovitaAI", "/proxy/private-rank", "/proxy/private-rank"),
        ("NovitaAI", "/proxy/v1/rerank", "/proxy/v1/rerank"),
    ],
)
def test_rerank_provider_and_explicit_endpoints(factory: str, path: str, expected: str) -> None:
    from core.llm import RerankModel

    host = "https://private.invalid"
    target = upstream_from_config(_config(factory, host + path), MODEL_ID, "rerank")
    native = RerankModel[factory]("unit-test-key", "served-model", base_url=host + path)
    assert target.endpoint_url("rerank") == native.base_url == host + expected


@pytest.mark.parametrize("factory", _PLAIN)
@pytest.mark.parametrize("api_base", _BASE_URLS)
def test_rerank_url_matches_the_rerank_driver(factory, api_base):
    from core.llm import RerankModel

    try:
        driver_url = RerankModel[factory]("upstream-key", "served-model", base_url=api_base).base_url
    except ValueError:
        driver_url = ""
    try:
        target = upstream_from_config(_config(factory, api_base), MODEL_ID, "rerank")
    except ModelUnavailable as unavailable:
        # No address and no default: the driver has nothing to post to either.
        assert (unavailable.reason, driver_url) == ("missing_base_url", "")
        return

    assert (target.endpoint_url("rerank"), target.model_name, target.dialect) == (driver_url, "served-model", "")
    assert target.authorization() == "Bearer upstream-key"


@pytest.mark.parametrize(("api_base", "path"), [("{root}", "/rerank"), ("{root}/", "/rerank"), ("{root}/v1", "/v1/rerank"), ("{root}/v1/rerank", "/v1/rerank/rerank")])
def test_vllm_rerank_url_is_where_the_cohere_client_posts(api_base, path):
    """The driver hands the stored address to Cohere's client; a local server shows the path it adds."""
    from core.llm import RerankModel

    seen: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            seen.append(self.path)
            self.rfile.read(int(self.headers.get("content-length", "0")))
            body = json.dumps({"id": "r1", "results": [{"index": 0, "relevance_score": 0.5}]}).encode()
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args: Any) -> None:
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        stored = api_base.format(root=f"http://127.0.0.1:{server.server_port}")
        RerankModel["VLLM"]("upstream-key", "served-model___VLLM", base_url=stored).similarity("q", ["d"])
        target = upstream_from_config(_config("VLLM", stored, "served-model___VLLM"), MODEL_ID, "rerank")
    finally:
        server.shutdown()
        server.server_close()

    assert target.endpoint_url("rerank") == f"http://127.0.0.1:{server.server_port}{seen[0]}"
    assert (seen, target.model_name) == ([path], "served-model")


@pytest.mark.parametrize(
    "api_base",
    [
        "",
        "https://dashscope.aliyuncs.com",
        "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "https://dashscope.aliyuncs.com/compatible-mode/v1/",
        "https://dashscope-intl.aliyuncs.com/compatible-mode/v1",
        "https://dashscope.aliyuncs.com/api/v1",
        "https://dashscope-proxy.internal/api/v1/",
        "https://relay.internal/dashscope/compatible-mode/v1",
        "https://dashscope-us.aliyuncs.com/compatible-mode/v1",
    ],
)
def test_tongyi_rerank_goes_to_the_native_service_the_driver_calls(api_base):
    from core.llm import RerankModel

    try:
        native = RerankModel["Tongyi-Qianwen"]("upstream-key", "gte-rerank-v2", base_url=api_base)._dashscope_http_api_url or "https://dashscope.aliyuncs.com/api/v1"
    except ValueError:
        # A compatible root the driver has no native address for cannot be relayed either.
        with pytest.raises(ModelUnavailable) as raised:
            upstream_from_config(_config("Tongyi-Qianwen", api_base, "gte-rerank-v2"), MODEL_ID, "rerank")
        assert raised.value.reason == "unsupported_base_url"
        return
    target = upstream_from_config(_config("Tongyi-Qianwen", api_base, "gte-rerank-v2"), MODEL_ID, "rerank")

    assert target.endpoint_url("rerank") == f"{native}/services/rerank/text-rerank/text-rerank"
    assert (target.dialect, target.model_name) == (DASHSCOPE, "gte-rerank-v2")


def test_the_dashscope_request_nests_the_same_fields():
    body = {"model": "gte-rerank-v2", "query": "q", "documents": ["a", {"text": "b"}], "top_n": 2, "return_documents": True, "instruct": "rank", "rank_fields": ["text"]}

    assert rerank.to_upstream(DASHSCOPE, body) == {
        "model": "gte-rerank-v2",
        "input": {"query": "q", "documents": ["a", "b"]},
        "parameters": {"top_n": 2, "return_documents": True, "instruct": "rank"},
    }
    # qwen3-rerank rejects return_documents, so the driver does not send it and neither does the gateway.
    assert rerank.to_upstream(DASHSCOPE, {**body, "model": "qwen3-rerank"})["parameters"] == {"top_n": 2, "instruct": "rank"}
    assert rerank.to_upstream("", body) is body


def test_the_dashscope_answer_becomes_the_shape_cohere_and_jina_clients_read():
    answer = json.loads(rerank.from_upstream(DASHSCOPE, json.dumps(_DASHSCOPE_ANSWER).encode()))

    assert answer == {"id": "ds-1", "results": _DASHSCOPE_ANSWER["output"]["results"], "usage": {"total_tokens": 14}, "meta": {"tokens": {"input_tokens": 14}}}
    assert rerank.from_upstream("", b"as it is") == b"as it is"
    for unreadable in (b"not json", b"{}", b'{"output": {}}', b"[]"):
        with pytest.raises((ValueError, KeyError, TypeError)):
            rerank.from_upstream(DASHSCOPE, unreadable)


def test_a_dashscope_rejection_is_put_in_the_error_envelope():
    rejected = json.loads(rerank.error_from_upstream(DASHSCOPE, b'{"code":"InvalidParameter","message":"documents is empty","request_id":"ds-2"}'))

    assert rejected == {"error": {"message": "documents is empty", "type": "invalid_request_error", "param": None, "code": "InvalidParameter"}, "request_id": "ds-2"}
    assert rerank.error_from_upstream(DASHSCOPE, b"<html>bad gateway</html>") == b"<html>bad gateway</html>"
    already = b'{"error":{"message":"x","code":"y"}}'
    assert rerank.error_from_upstream(DASHSCOPE, already) == already


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"meta": {"tokens": {"input_tokens": 11}}}, (11, None, 11)),
        ({"meta": {"tokens": {"input_tokens": 11, "output_tokens": 2}}}, (11, 2, 13)),
        ({"usage": {"total_tokens": 14}}, (None, None, 14)),
        ({"usage": {"prompt_tokens": 9, "total_tokens": 9}, "meta": {"tokens": {"input_tokens": 1}}}, (9, None, 9)),
        ({"meta": {"billed_units": {"search_units": 1}}}, (None, None, None)),
        ({"meta": {"tokens": {"input_tokens": "11"}}}, (None, None, None)),
    ],
)
def test_rerank_usage_is_read_from_either_shape(payload, expected):
    usage = usage_from_payload(payload)

    assert (usage.prompt_tokens, usage.completion_tokens, usage.total_tokens) == expected
    assert usage.source == ("reported" if expected[2] is not None else "unavailable")


def _with_rerank(gateway: Gateway, *, dialect: str = "", endpoint: str = "http://rerank.test/v1/rerank") -> None:
    upstream = UpstreamTarget(MODEL_ID, "Tongyi-Qianwen" if dialect else "Xinference", "bge-reranker", endpoint, "upstream-key", endpoint=endpoint, dialect=dialect)
    gateway.store.models["rerank-default"] = ResolvedModel(MODEL_ID, "rerank-default", "rerank", upstream)
    gateway.store.caller = gateway.store.caller.__class__(**{**_fields(gateway.store.caller), "allowed_model_ids": gateway.store.caller.allowed_model_ids | {MODEL_ID}})


def _fields(caller: Any) -> dict[str, Any]:
    return {name: getattr(caller, name) for name in caller.__dataclass_fields__}


def test_a_rerank_request_is_relayed_as_it_is_and_logged_with_its_tokens():
    gateway = Gateway(lambda request: httpx.Response(200, json=_COHERE_ANSWER))
    _with_rerank(gateway)

    response = gateway.call("POST", RERANK, headers=AUTH, json=_REQUEST)

    upstream = gateway.upstream_requests[0]
    assert (str(upstream.url), upstream.headers["authorization"]) == ("http://rerank.test/v1/rerank", "Bearer upstream-key")
    assert gateway.upstream_json() == {**_REQUEST, "model": "bge-reranker"}
    assert (response.status_code, response.json()) == (200, _COHERE_ANSWER)
    entry = gateway.only_record()
    assert (entry.endpoint, entry.model, entry.upstream_model_name, entry.status_code, entry.stream) == ("rerank", "rerank-default", "bge-reranker", 200, False)
    assert (entry.usage.prompt_tokens, entry.usage.total_tokens, entry.usage.source) == (11, 11, "reported")


def test_a_dashscope_rerank_is_translated_both_ways():
    gateway = Gateway(lambda request: httpx.Response(200, json=_DASHSCOPE_ANSWER))
    _with_rerank(gateway, dialect=DASHSCOPE, endpoint="https://dashscope.test/api/v1/services/rerank/text-rerank/text-rerank")

    response = gateway.call("POST", RERANK, headers=AUTH, json=_REQUEST)

    assert str(gateway.upstream_requests[0].url) == "https://dashscope.test/api/v1/services/rerank/text-rerank/text-rerank"
    assert gateway.upstream_json() == {"model": "bge-reranker", "input": {"query": _REQUEST["query"], "documents": _REQUEST["documents"]}, "parameters": {"top_n": 2, "return_documents": False}}
    assert response.status_code == 200
    assert response.json()["results"] == _DASHSCOPE_ANSWER["output"]["results"] and response.json()["usage"] == {"total_tokens": 14}
    assert gateway.only_record().usage.total_tokens == 14


def test_a_dashscope_rejection_and_an_unreadable_answer_are_reported_in_the_gateways_terms():
    rejecting = Gateway(lambda request: httpx.Response(400, json={"code": "InvalidParameter", "message": "documents is empty", "request_id": "ds-2"}))
    _with_rerank(rejecting, dialect=DASHSCOPE)
    garbled = Gateway(lambda request: httpx.Response(200, json={"output": {}}))
    _with_rerank(garbled, dialect=DASHSCOPE)

    rejected = rejecting.call("POST", RERANK, headers=AUTH, json=_REQUEST)
    broken = garbled.call("POST", RERANK, headers=AUTH, json=_REQUEST)

    assert (rejected.status_code, rejected.json()["error"]["code"], rejected.json()["error"]["message"]) == (400, "InvalidParameter", "documents is empty")
    assert (rejecting.only_record().error_type, rejecting.only_record().error_code) == ("upstream_rejected", "InvalidParameter")
    assert (broken.status_code, broken.json()["error"]["code"]) == (502, "upstream_error")


def test_rerank_and_the_other_endpoints_do_not_serve_each_others_models():
    gateway = Gateway(lambda request: httpx.Response(200, json=_COHERE_ANSWER))
    _with_rerank(gateway)

    wrong_model = gateway.call("POST", RERANK, headers=AUTH, json={**_REQUEST, "model": "chat-default"})
    wrong_endpoint = gateway.call("POST", "/v1/chat/completions", headers=AUTH, json={"model": "rerank-default", "messages": []})

    assert wrong_model.json()["error"]["code"] == wrong_endpoint.json()["error"]["code"] == "model_endpoint_mismatch"
    assert gateway.upstream_requests == []
    listed = {model["id"]: model["architecture"] for model in gateway.call("GET", "/v1/models", headers=AUTH).json()["data"]}
    assert listed["rerank-default"] == {"modality": "text->scores", "input_modalities": ["text"], "output_modalities": ["scores"]}


async def test_a_rerank_model_is_probed_with_one_document_in_its_own_request_shape():
    plain = HealthTarget("tenant-1", "a", "rerank", UpstreamTarget("a", "Xinference", "bge", "http://plain.test/v1/rerank", "upstream-key", endpoint="http://plain.test/v1/rerank"))
    native = HealthTarget(
        "tenant-1", "b", "rerank", UpstreamTarget("b", "Tongyi-Qianwen", "gte", "http://native.test/api/v1/rerank", "upstream-key", endpoint="http://native.test/api/v1/rerank", dialect=DASHSCOPE)
    )

    store, seen = await _round(lambda request: httpx.Response(200, json={"ok": True}), [plain, native])

    sent = {request.url.host: (request.url.path, json.loads(request.content)) for request in seen}
    assert sent["plain.test"] == ("/v1/rerank", {"model": "bge", "query": "test", "documents": ["test"], "top_n": 1})
    assert sent["native.test"] == ("/api/v1/rerank", {"model": "gte", "input": {"query": "test", "documents": ["test"]}, "parameters": {"top_n": 1}})
    assert probe_body(plain)["top_n"] == 1
    assert [result.status for result in store.recorded] == [HEALTHY, HEALTHY]
