"""Pipeline rows use original cells; native table bookkeeping remains separate."""

from copy import deepcopy
from typing import Any

import pytest

from core.utils.table_metadata import TABLE_METADATA, aggregate_table_doc_metadata, collect_table_metadata, replace_owned_metadata, value_key


def test_pipeline_selection_does_not_mutate_index_cells_or_consume_native_carriers() -> None:
    chunks: list[dict[str, Any]] = [
        {
            "text": "first",
            "metadata": {"country": "editor"},
            "chunk_data": {"title": "private", "country": "Brazil", "score": 0, "notes": "Keep, entire; cell", "other": "hidden"},
            TABLE_METADATA: {"native": "kept"},
        },
        {"chunk_data": {"country": "Japan", "score": False, "notes": ""}},
        {"chunk_data": {"country": "Brazil", "score": "0", "notes": " \t"}},
        {"chunk_data": {"score": 0, "notes": None}},
    ]
    config = {
        "table_column_mode": "manual",
        "table_column_roles": {"title": "indexing", "country": "metadata", "score": "both"},
        "table_column_names": ["title", "country", "score", "notes", "country", "empty"],
    }
    before = deepcopy(chunks)
    metadata = aggregate_table_doc_metadata(chunks, config)
    assert metadata == {"country": ["Brazil", "Japan"], "score": [0, False, "0"], "notes": ["Keep, entire; cell"]}
    assert [value_key(item) for item in metadata["score"]] == ["0", "false", '"0"']
    assert chunks == before
    assert collect_table_metadata(chunks) == {"native": ["kept"]}
    assert all(TABLE_METADATA not in row for row in chunks)
    assert aggregate_table_doc_metadata(chunks, config) == metadata


SHEET = {"spreadsheet": {"column_mode": "auto", "column_names": ["A", "B", 3, ""], "column_roles": {"A": "vectorize", "C": "both"}}}


@pytest.mark.parametrize(
    ("config", "column"),
    [
        ({"Parser:one": SHEET, "Tokenizer:one": SHEET}, "B"),
        ({"table_column_names": ["C"], "Parser:one": SHEET}, "C"),
        ({"table_column_roles": {"A": "metadata", "B": "indexing", "C": "invalid"}}, "A"),
        ({"table_column_names": [], "Parser:one": SHEET}, None),
        ({"Parser:one": SHEET, "Parser:two": {"spreadsheet": {"column_names": ["A"]}}}, None),
        ({}, None),
        ({"Tokenizer:one": SHEET}, None),
        ({"table_column_mode": "all", "table_column_names": ["A"]}, None),
        ({"table_column_roles": "invalid", "table_column_names": ["A"]}, None),
        ({"table_column_roles": {"A": "both"}, "table_column_names": "A"}, None),
        ({"table_column_roles": {"A": None}, "table_column_names": ["A"]}, None),
        ({"table_column_roles": {"A": "both"}, "table_column_names": ["", None]}, None),
    ],
)
def test_pipeline_flat_or_single_spreadsheet_config(config: dict[str, Any], column: str | None) -> None:
    row = {"A": "text", "B": "selection", "C": "other", "": "no header"}
    chunks: list[dict[str, Any]] = [{}, {"chunk_data": "not a row"}, {"chunk_data": row}]
    assert aggregate_table_doc_metadata(chunks, config) == ({column: [row[column]]} if column else {})


def test_pipeline_scalar_cells_only() -> None:
    values = [None, ["tag"], {"ignored": "object"}, float("nan"), float("inf"), False, 0, "0", 1.25, 1.25, True, "  raw  "]
    metadata = aggregate_table_doc_metadata([{"chunk_data": {"value": value}} for value in values], {"table_column_names": ["value"]})
    assert [value_key(item) for item in metadata["value"]] == ["false", "0", '"0"', "1.25", "true", '"  raw  "']


def test_rerun_with_index_only_role_revokes_only_its_own_contribution() -> None:
    chunks = [{"chunk_data": {"region": value}} for value in ("user", "south", "south")]
    manual: dict[str, Any] = {"table_column_mode": "manual", "table_column_roles": {"region": "both"}}
    original = {"region": ["user"], "notes": "editor"}
    native = {"region": ["north"]}
    current = aggregate_table_doc_metadata(chunks, manual)
    merged, owned = replace_owned_metadata(original, {}, [native, current])
    assert merged == {"region": ["user", "north", "south"], "notes": "editor"}
    manual["table_column_roles"]["region"] = "indexing"
    replacement = aggregate_table_doc_metadata(chunks, manual)
    assert replacement == {}
    merged, owned = replace_owned_metadata(merged, owned, [native, replacement])
    assert merged == {"region": ["user", "north"], "notes": "editor"}
    assert owned == native
    assert replace_owned_metadata(merged, owned, [replacement]) == (original, {})
