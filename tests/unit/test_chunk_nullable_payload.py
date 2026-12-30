"""Nullable mapped fields retain the legacy omitted-field chunk contract."""

import sys
from typing import Any

import pytest
from pydantic import ValidationError


@pytest.mark.parametrize("available,expected", [(None, True), (0, False), (1, True)])
def test_nullable_chunk_payload_preserves_defaults_and_disabled_zero(client: Any, available: int | None, expected: bool) -> None:
    module = sys.modules["api.apps.restful_apis.chunk"]
    fields = ["content_with_weight", "docnm_kwd", "important_kwd", "question_kwd", "img_id", "position_int", "tag_kwd", "tag_feas"]
    row: dict[str, Any] = dict.fromkeys(fields)
    row.update(doc_id="doc", kb_id="kb", available_int=available)

    payload = module._chunk_payload("chunk", row)

    assert payload == module.Chunk(id="chunk", dataset_id="kb", document_id="doc", available=expected).model_dump()
    assert module._chunk_payload("chunk", {}) == module.Chunk(id="chunk").model_dump()


@pytest.mark.parametrize("source", [{"kb_id": "kb"}, {"kb_id": ["kb"]}, {"dataset_id": "kb"}, {"dataset_id": ["kb"]}])
def test_chunk_identity_stays_scoped_to_one_dataset(client: Any, source: dict[str, Any]) -> None:
    module = sys.modules["api.apps.restful_apis.chunk"]
    row = {**source, "doc_id": "doc", "id": "chunk"}
    assert module._chunk_in_scope(row, "kb", "doc", "chunk")
    assert module._chunk_payload("chunk", row)["dataset_id"] == "kb"
    assert not module._chunk_in_scope(row, "other", "doc", "chunk")
    mixed = {**row, "kb_id": ["kb", "other"]}
    assert not module._chunk_in_scope(mixed, "kb", "doc", "chunk")
    with pytest.raises(ValidationError):
        module._chunk_payload("chunk", mixed)


def test_non_null_malformed_chunk_fields_still_fail_validation(client: Any) -> None:
    module = sys.modules["api.apps.restful_apis.chunk"]

    with pytest.raises(ValidationError):
        module._chunk_payload("chunk", {"important_kwd": 0})
    with pytest.raises(ValueError):
        module._chunk_payload("chunk", {"available_int": "invalid"})


@pytest.mark.parametrize(("value", "expected"), [(None, "text"), ([], "text"), (1, "text"), ("", ""), ("image", "image"), ("table", "table"), ("a###b", "a###b")])
def test_chunk_type_is_a_single_string_even_with_an_image_id(client: Any, value: object, expected: str) -> None:
    module = sys.modules["api.apps.restful_apis.chunk"]
    source = {"img_id": "kb-id", "doc_type_kwd": value}
    assert module._chunk_payload("chunk", source)["doc_type_kwd"] == expected
    assert module._strip_chunk_runtime_fields(source)["doc_type_kwd"] == expected
    assert module._strip_chunk_runtime_fields({})["doc_type_kwd"] == "text"
    assert source["doc_type_kwd"] == value
