from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError
from sqlalchemy.orm import Session
from sqlalchemy.sql import Update

import api.apps.services.dataset_api_service as dataset_service
from api.utils.api_utils import get_parser_config
from api.utils.validation_utils import CreateDatasetReq


def _connectors_session(monkeypatch: pytest.MonkeyPatch, kb: SimpleNamespace, captured: dict[str, Any]) -> tuple[Session, list[tuple[str, str]]]:
    """update_dataset ends by reading the dataset's linked connectors; answer that one read with none."""
    query = object()
    asked: list[tuple[str, str]] = []

    def connectors(dataset_id: str, tenant_id: str) -> object:
        asked.append((dataset_id, tenant_id))
        return query

    class _ConnectorsSession(Session):
        def execute(self, statement: object, *args: object, **kwargs: object) -> SimpleNamespace:
            if isinstance(statement, Update):
                params = statement.compile().params
                assert params["id_1"] == "kb1"
                captured.update(params)
                return SimpleNamespace(rowcount=1)
            assert statement is query
            return SimpleNamespace(mappings=lambda: [])

    monkeypatch.setattr(dataset_service, "_dataset_connectors", connectors)

    def locked(_db: Session, dataset_id: str, actor_id: str, *, lock: bool) -> tuple[SimpleNamespace, bool]:
        assert (dataset_id, actor_id, lock) == ("kb1", "tenant1", True)
        return kb, True

    session = _ConnectorsSession()
    monkeypatch.setattr(dataset_service.KnowledgebaseService, "get_for_settings", locked)
    monkeypatch.setattr(session, "refresh", lambda instance: setattr(instance, "to_dict", lambda: {**vars(kb), **captured}))
    return session, asked


def test_create_dataset_req_accepts_parent_child_config():
    req = CreateDatasetReq(
        name="ds",
        parser_config={
            "parent_child": {
                "use_parent_child": True,
                "children_delimiter": "@@",
            }
        },
    )

    dumped = req.model_dump()
    assert dumped["parser_config"]["parent_child"]["use_parent_child"] is True
    assert dumped["parser_config"]["parent_child"]["children_delimiter"] == "@@"


def test_create_dataset_req_rejects_empty_parent_child_delimiter():
    with pytest.raises(ValidationError) as exc_info:
        CreateDatasetReq(name="ds", parser_config={"parent_child": {"children_delimiter": ""}})

    assert "String should have at least 1 character" in str(exc_info.value)


def test_get_parser_config_flattens_enabled_parent_child_config():
    parser_config = get_parser_config(
        "naive",
        {
            "parent_child": {
                "use_parent_child": True,
                "children_delimiter": "\n\n",
            }
        },
    )

    assert parser_config["parent_child"]["use_parent_child"] is True
    assert parser_config["enable_children"] is True
    assert parser_config["children_delimiter"] == "\n\n"


def test_get_parser_config_clears_disabled_parent_child_delimiter():
    parser_config = get_parser_config(
        "naive",
        {
            "children_delimiter": "@@",
            "parent_child": {
                "use_parent_child": False,
                "children_delimiter": "\n\n",
            },
        },
    )

    assert parser_config["children_delimiter"] == ""
    assert parser_config["enable_children"] is False
    assert parser_config["parent_child"] == {}


def test_update_dataset_flattens_parent_child_config(monkeypatch):
    captured = {}
    kb_payload = {
        "id": "kb1",
        "tenant_id": "tenant1",
        "name": "old",
        "parser_id": "naive",
        "parser_config": {"delimiter": "\n", "children_delimiter": ""},
        "pipeline_id": "",
        "chunk_num": 0,
        "embd_id": "bge@builtin",
        "pagerank": 0,
    }
    kb = SimpleNamespace(**kb_payload)

    monkeypatch.setattr(dataset_service, "ensure_tenant_model_id_for_params", lambda _db, _tenant_id, payload: payload)
    monkeypatch.setattr(dataset_service, "remap_dictionary_keys", lambda payload: payload)

    db, asked = _connectors_session(monkeypatch, kb, captured)
    ok, data = dataset_service.update_dataset(
        db,
        "tenant1",
        "kb1",
        {
            "parser_config": {
                "parent_child": {
                    "use_parent_child": True,
                    "children_delimiter": "@@",
                }
            }
        },
    )

    assert ok is True, data
    assert asked == [("kb1", "tenant1")]
    assert data["connectors"] == []
    assert captured["parser_config"]["enable_children"] is True
    assert captured["parser_config"]["children_delimiter"] == "@@"


def test_update_dataset_clears_disabled_parent_child_config(monkeypatch):
    captured = {}
    kb_payload = {
        "id": "kb1",
        "tenant_id": "tenant1",
        "name": "old",
        "parser_id": "naive",
        "parser_config": {
            "children_delimiter": "@@",
            "enable_children": True,
            "parent_child": {
                "use_parent_child": True,
                "children_delimiter": "@@",
            },
        },
        "pipeline_id": "",
        "chunk_num": 0,
        "embd_id": "bge@builtin",
        "pagerank": 0,
    }
    kb = SimpleNamespace(**kb_payload)

    monkeypatch.setattr(dataset_service, "ensure_tenant_model_id_for_params", lambda _db, _tenant_id, payload: payload)
    monkeypatch.setattr(dataset_service, "remap_dictionary_keys", lambda payload: payload)

    db, asked = _connectors_session(monkeypatch, kb, captured)
    ok, data = dataset_service.update_dataset(
        db,
        "tenant1",
        "kb1",
        {
            "parser_config": {
                "parent_child": {
                    "use_parent_child": False,
                    "children_delimiter": "@@",
                }
            }
        },
    )

    assert ok is True, data
    assert asked == [("kb1", "tenant1")]
    assert data["connectors"] == []
    assert captured["parser_config"]["enable_children"] is False
    assert captured["parser_config"]["children_delimiter"] == ""
    assert captured["parser_config"]["parent_child"] == {}


@pytest.mark.parametrize("delimiter", ["。", "\n", "\\n", "?!"])
def test_flat_and_nested_children_share_execution_and_storage(delimiter: str) -> None:
    expected = {"use_parent_child": True, "children_delimiter": delimiter}
    for patch in [
        {"parent_child": expected},
        {"enable_children": True, "children_delimiter": delimiter},
        {"enable_children": True, "children_delimiter": delimiter, "parent_child": expected},
        {"enable_children": True, "children_delimiter": delimiter, "parent_child": {}},
    ]:
        fields = CreateDatasetReq(name="test", parser_config=patch).parser_config
        assert fields is not None
        cfg = get_parser_config("naive", fields.model_dump(exclude_unset=True))
        assert cfg["parent_child"] == expected
        assert cfg["enable_children"] is True and cfg["children_delimiter"] == delimiter


@pytest.mark.parametrize(
    "patch",
    [
        {"enable_children": True, "children_delimiter": ""},
        {"enable_children": False, "parent_child": {"use_parent_child": True}},
        {"children_delimiter": "a", "parent_child": {"children_delimiter": "b"}},
        {"enable_children": 1},
        {"children_delimiter": []},
    ],
)
def test_invalid_or_contradictory_child_settings_are_rejected(patch: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        CreateDatasetReq(name="test", parser_config=patch)


def test_literal_child_delimiters_and_disable_reach_builtin_reader() -> None:
    from core.app.naive import chunk

    text = "第一条。第二条*第三条@@第四条."
    delimiter = "。*`@@`"

    def parse(enabled: bool) -> list[dict[str, Any]]:
        config = {"chunk_token_num": 512, "delimiter": "\n", "enable_children": enabled, "children_delimiter": delimiter}
        return chunk("sample.txt", text.encode(), parser_config=config, callback=lambda *a, **kw: None)

    children = parse(True)
    assert [row["content_with_weight"].strip() for row in children] == ["第一条。", "第二条*", "第三条", "第四条."]
    assert all(row["mom_with_weight"].strip() == text for row in children)
    original = parse(False)
    assert [row["content_with_weight"].strip() for row in original] == [text]
    assert "mom_with_weight" not in original[0]


def test_explicit_disable_clears_legacy_flat_and_nested_values() -> None:
    patch = {"parent_child": {"use_parent_child": False}, "enable_children": False, "children_delimiter": ""}
    fields = CreateDatasetReq(name="test", parser_config=patch).parser_config
    assert fields is not None
    config = get_parser_config("naive", fields.model_dump(exclude_unset=True))
    assert config["parent_child"] == {}
    assert config["enable_children"] is False
    assert config["children_delimiter"] == ""


@pytest.mark.parametrize("delimiter", ["\n", r"\n"])
def test_newline_child_delimiters_only_match_literal_values(delimiter: str) -> None:
    from core.app.naive import chunk

    config = {"chunk_token_num": 512, "delimiter": "。", "enable_children": True, "children_delimiter": delimiter}
    children = chunk("sample.txt", "第一条\n第二条".encode(), parser_config=config, callback=lambda *a, **kw: None)
    assert [row["content_with_weight"].strip() for row in children] == (["第一条", "第二条"] if delimiter == "\n" else ["第一条\n第二条"])
    assert all(row["mom_with_weight"].strip() == "第一条\n第二条" for row in children)
