"""Malformed history must not shift a later assistant citation to another role."""

from copy import deepcopy
from typing import Any

import pytest

from api.apps.restful_apis.agent_api import _normalize_agent_session


@pytest.mark.parametrize("single", [True, False])
def test_stored_reference_packages_keep_explicit_ids_on_assistant_only(single: bool) -> None:
    first = {"reference": [None, {"id": "a", "citation_id": 7}, {"id": "b", "citation_id": False}]}
    second = {"chunks": {"0": {"id": "c", "citation_id": "wrong"}, "3": False}}
    packages = first if single else {"meta": "ignore", "10": second, "2": first}
    conversation: dict[str, Any] = {"message": [{"role": role} for role in ("assistant", "user", "tool", "assistant", "user", "system", "assistant")], "reference": packages}
    before = deepcopy(conversation)
    messages = _normalize_agent_session(conversation)["messages"]
    assert conversation == before
    assert all("reference" not in messages[i] for i in [0, 1, 2, 4, 5])
    assert [(item["id"], item["citation_id"]) for item in messages[3]["reference"]] == [("a", "7"), ("b", "2")]
    if single:
        assert "reference" not in messages[6]
    else:
        assert [(item["id"], item["citation_id"]) for item in messages[6]["reference"]] == [("c", "0")]


@pytest.mark.parametrize("package", [{"doc_aggs": []}, {"bad": True}, {"chunks": False}, {"reference": [None, False, []]}])
def test_invalid_reference_package_has_no_citations(package: dict[str, Any]) -> None:
    history = _normalize_agent_session({"message": [{"role": "user"}, {"role": "assistant"}], "reference": package})
    assert not history["messages"][1].get("reference")
