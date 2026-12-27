from typing import Any
from unittest.mock import Mock

from sqlalchemy.orm import Session

from api.db.model_contract import MODEL_TYPE_BITS
from api.db.services.provider_model_resolution import populate_model_labels


def test_model_labels_use_one_metadata_query_and_keep_the_actual_binding() -> None:
    db = Mock(spec=Session)
    a, b = "a" * 32, "b" * 32
    db.execute.return_value = [
        (a, MODEL_TYPE_BITS["embedding"], "model", "first", "local"),
        (b, MODEL_TYPE_BITS["chat"], "model", "second", "local"),
    ]
    rows: list[dict[str, Any]] = [{"tenant_id": "me", "embd_id": a} for _ in range(120)]
    rows.extend(
        [
            {"tenant_id": "me", "embd_id": a, "tenant_embd_id": b, "llm_id": "old", "tenant_llm_id": b},
            {"tenant_id": "other", "embd_id": a, "tenant_embd_id": a},
            {"tenant_id": "me", "embd_id": a, "tenant_embd_id": "malformed"},
        ]
    )
    populate_model_labels(db, "me", rows)
    db.execute.assert_called_once()
    statement = db.execute.call_args.args[0]
    assert set(statement.selected_columns.keys()) == {"id", "model_type", "model_name", "instance_name", "provider_name"}
    assert all(item["embd_id"] == "model@first@local" and item["tenant_embd_id"] == a for item in rows[:120])
    assert rows[-3]["llm_id"] == "model@second@local"
    assert [item["embd_id"] for item in rows[-3:]] == [a, a, a]


def test_explicit_names_and_shared_references_skip_private_model_query() -> None:
    db = Mock(spec=Session)
    rows: list[dict[str, Any]] = [{"tenant_id": "me", "embd_id": "model@local"}, {"tenant_id": "other", "embd_id": "a" * 32}]
    before = [row.copy() for row in rows]
    populate_model_labels(db, "me", rows)
    assert rows == before
    db.execute.assert_not_called()
