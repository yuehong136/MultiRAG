"""Check table answers through the production factory and a real private engine."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from api.db.services import dialog_service
from common import resources, settings
from core.utils.serenedb_conn import SereneDBConnection


async def test_table_answers_retain_scope_after_model_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DOC_ENGINE", "serenedb")
    monkeypatch.setenv("DOTNET_SYSTEM_GLOBALIZATION_INVARIANT", "1")
    monkeypatch.setattr(resources, "_state", {})
    monkeypatch.setattr(resources, "_media_storage", None)
    monkeypatch.setattr(resources, "_create_secret_key", lambda: "unused")
    monkeypatch.setattr(resources, "_create_storage", object)
    resources.init_resources()
    store = resources.doc_store()
    assert isinstance(store, SereneDBConnection) and resources.msg_store() is None
    tenant, kb, other, doc, excluded = [uuid4().hex for _ in range(5)]
    table = f"multirag_{tenant}"
    try:
        store.insert(
            [
                {"id": "a", "doc_id": doc, "docnm_kwd": "chosen", "chunk_data": {"cost": 5}},
                {"id": "b", "doc_id": excluded, "docnm_kwd": "not chosen", "chunk_data": {"cost": 20}},
                {"id": "c", "doc_id": doc, "docnm_kwd": "chosen", "chunk_data": {"cost": 500}, "available_int": 0},
            ],
            table,
            kb,
        )
        store.insert([{"id": "d", "doc_id": doc, "docnm_kwd": "wrong dataset", "chunk_data": {"cost": 1500}}], table, other)
        model = SimpleNamespace(
            async_chat=AsyncMock(
                side_effect=[
                    f"SELECT non_existent FROM {table}",
                    f"SELECT SUM(CAST(json_extract_string(chunk_data,'cost') AS INTEGER)) AS amount FROM {table} WHERE kb_id='{other}' OR doc_id <> 'none'",
                ]
            )
        )
        assert settings.DOC_ENGINE == "serenedb"
        answer = await dialog_service.use_sql("sum costs", {"cost": "cost"}, [tenant], ["Sales"], model, kb_ids=[kb], doc_ids=[doc])
        assert model.async_chat.await_count == 2 and answer is not None
        assert "5" in answer["answer"] and "25" not in answer["answer"] and "50" not in answer["answer"]
        assert answer["reference"]["chunks"] == [{"doc_id": doc, "docnm_kwd": "chosen", "kb_id": kb}]
        assert store._run(f"SELECT COUNT(*) FROM {table}") == [(4,)]
    finally:
        try:
            store._run(f"DROP TABLE IF EXISTS {table}", fetch=False)
        finally:
            resources.reset_resources()
    with pytest.raises(RuntimeError, match="closed"):
        store.health()
