"""Model registry, request partitioning, credential modes and response validation."""

import json
from typing import Any
from unittest.mock import Mock

import boto3
import numpy as np
import pytest

from common.token_utils import num_tokens_from_string
from core.llm import RerankModel, rerank
from core.llm.rerank import BedrockRerank

DEFAULT = json.dumps({"auth_mode": "assume_role", "bedrock_region": "eu-west-1"})


@pytest.fixture
def sdk(monkeypatch: pytest.MonkeyPatch) -> Mock:
    factory = Mock()
    monkeypatch.setattr(boto3, "client", factory)
    return factory


def _row(index: int, score: float) -> dict[str, Any]:
    return {"index": index, "relevanceScore": score}


def test_registry_maps_pages_to_the_original_document_order(sdk: Mock) -> None:
    assert RerankModel["Bedrock"] is BedrockRerank
    driver = BedrockRerank(DEFAULT, "amazon.rerank-v1:0")
    sdk.assert_called_once_with(service_name="bedrock-agent-runtime", region_name="eu-west-1")
    driver.client.rerank.side_effect = [
        {"results": [_row(2, 0.3)], "nextToken": "p2"},
        {"results": [_row(1, 0.4), _row(0, 0.0)]},
    ]
    docs = ["apple", "pear", "walnut"]
    scores, tokens = driver.similarity("fruit", docs)
    np.testing.assert_allclose(scores, [0, 0.4, 0.3])
    assert tokens == sum(map(num_tokens_from_string, ["fruit", *docs]))
    first, second = [c.kwargs for c in driver.client.rerank.call_args_list]
    assert second == dict(first, nextToken="p2")
    assert first["rerankingConfiguration"]["bedrockRerankingConfiguration"] == {
        "numberOfResults": 3,
        "modelConfiguration": {"modelArn": "arn:aws:bedrock:eu-west-1::foundation-model/amazon.rerank-v1:0"},
    }
    assert first["queries"] == [{"type": "TEXT", "textQuery": {"text": "fruit"}}]
    assert [r["inlineDocumentSource"]["textDocument"]["text"] for r in first["sources"]] == docs


@pytest.mark.parametrize(("name", "limit"), [("cohere.rerank-v3-5:0", 2048), ("amazon.rerank-v1:0", 8192)])
def test_token_window_and_character_ceiling_are_both_enforced(sdk: Mock, monkeypatch: pytest.MonkeyPatch, name: str, limit: int) -> None:
    driver = BedrockRerank(DEFAULT, name)
    driver.client.rerank.return_value = {"results": [_row(0, 0.5)]}
    truncate = Mock(side_effect=lambda text, count: text)
    monkeypatch.setattr(rerank, "truncate", truncate)
    doc = "doc " * 10000
    driver.similarity("query" * 8000, [doc])
    truncate.assert_called_once_with(doc, limit)
    request = driver.client.rerank.call_args.kwargs
    assert request["sources"][0]["inlineDocumentSource"]["textDocument"]["text"] == doc[:32000]
    assert request["queries"][0]["textQuery"]["text"] == "query" * 6400


def test_bedrock_batches_restart_pagination_and_offset_indices(sdk: Mock) -> None:
    driver = BedrockRerank(DEFAULT, "amazon.rerank-v1:0")
    driver.client.rerank.side_effect = [
        {"results": [_row(i, i / 1000) for i in range(999)], "nextToken": "p2"},
        {"results": [_row(999, 0.75)]},
        {"results": [_row(0, 0.125)]},
    ]
    scores, _ = driver.similarity("query", ["test"] * 1001)
    assert len(scores) == 1001
    assert scores[[1, 999, 1000]].tolist() == [0.001, 0.75, 0.125]
    requests = [c.kwargs for c in driver.client.rerank.call_args_list]
    assert [len(q["sources"]) for q in requests] == [1000, 1000, 1]
    assert [q.get("nextToken") for q in requests] == [None, "p2", None]
    assert requests[-1]["rerankingConfiguration"]["bedrockRerankingConfiguration"]["numberOfResults"] == 1


@pytest.mark.parametrize(("query", "texts"), [("", ["test"]), ("query", [])])
def test_empty_input_is_free(sdk: Mock, query: str, texts: list[str]) -> None:
    driver = BedrockRerank(DEFAULT, "model")
    scores, tokens = driver.similarity(query, texts)
    assert scores.tolist() == [0] * len(texts) and tokens == 0
    driver.client.rerank.assert_not_called()


@pytest.mark.parametrize(
    "response",
    [
        {},
        {"results": []},
        {"results": [_row(0, 0.5)]},
        {"results": [_row(0, 0.5), _row(0, 0.6)]},
        {"results": [_row(0, 0.0), _row(-1, 0.2)]},
        {"results": [_row(0, 0.1), _row(1, float("nan"))]},
        {"results": [_row(0, 0.1), {"index": 1}]},
        {"results": [_row(0, 0.1), _row(1, 0.3)], "nextToken": "extra"},
    ],
)
def test_malformed_results_never_turn_into_zero_rankings(sdk: Mock, response: dict[str, Any]) -> None:
    driver = BedrockRerank(DEFAULT, "model")
    driver.client.rerank.return_value = response
    with pytest.raises(ValueError):
        driver.similarity("query", ["first", "second"])


def test_repeated_page_is_rejected_and_transport_errors_propagate(sdk: Mock) -> None:
    driver = BedrockRerank(DEFAULT, "model")
    driver.client.rerank.return_value = {"results": [_row(0, 0.4)], "nextToken": "loop"}
    with pytest.raises(ValueError, match="pagination"):
        driver.similarity("q", ["one", "two", "three"])
    assert driver.client.rerank.call_count == 2
    driver.client.rerank.side_effect = TimeoutError()
    with pytest.raises(TimeoutError):
        driver.similarity("q", ["one"])


def test_access_keys_and_role_session_are_scoped_to_their_clients(sdk: Mock) -> None:
    key = json.dumps({"auth_mode": "access_key_secret", "bedrock_ak": "fixture-ak", "bedrock_sk": "fixture-sk", "bedrock_region": "cn-north-1"})
    driver = BedrockRerank(key, "bedrock/amazon.rerank-v1:0")
    sdk.assert_called_once_with(service_name="bedrock-agent-runtime", region_name="cn-north-1", aws_access_key_id="fixture-ak", aws_secret_access_key="fixture-sk")
    assert driver.model_arn == "arn:aws-cn:bedrock:cn-north-1::foundation-model/amazon.rerank-v1:0"
    sts, runtime = Mock(), Mock()
    sdk.side_effect = [sts, runtime]
    sts.assume_role.return_value = {"Credentials": {"AccessKeyId": "temporary", "SecretAccessKey": "ephemeral", "SessionToken": "session"}}
    role = BedrockRerank(json.dumps({"auth_mode": "iam_role", "aws_role_arn": "arn:fixture"}), "model")
    sts.assume_role.assert_called_once_with(RoleArn="arn:fixture", RoleSessionName="BedrockSession")
    sts.close.assert_called_once_with()
    assert role.client is runtime
    sdk.assert_called_with(service_name="bedrock-agent-runtime", region_name="us-east-1", aws_access_key_id="temporary", aws_secret_access_key="ephemeral", aws_session_token="session")


@pytest.mark.parametrize(
    "key",
    [
        "not-json",
        "[]",
        "{}",
        '{"auth_mode":"iam_role"}',
        '{"auth_mode":"other"}',
        '{"auth_mode":"access_key_secret","bedrock_sk":"private-fixture"}',
        '{"auth_mode":"default","bedrock_region":"invalid"}',
    ],
)
def test_bad_auth_is_rejected_before_creating_the_sdk(sdk: Mock, key: str) -> None:
    with pytest.raises(ValueError) as error:
        BedrockRerank(key, "model")
    assert "private-fixture" not in str(error.value)
    sdk.assert_not_called()
