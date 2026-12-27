from types import SimpleNamespace

from common.doc_store.infinity_conn_base import InfinityConnectionBase


def test_equivalent_condition_escapes_single_quotes_in_string_filters() -> None:
    connection = SimpleNamespace(
        field_keyword=lambda field: field == "source_id",
        convert_matching_field=lambda field: field,
    )

    condition = InfinityConnectionBase.equivalent_condition_to_str(
        connection,
        {
            "source_id": "O'Reilly",
            "entity_name": "投影直线L'",
        },
    )

    assert condition == "filter_fulltext('source_id', 'O''Reilly') AND entity_name='投影直线L'''"


def test_compilation_conditions_are_scoped_by_the_actual_column_type() -> None:
    connection = SimpleNamespace(field_keyword=lambda _: True)
    for kind in ("Json", "Varchar"):
        table = SimpleNamespace(show_columns=lambda: SimpleNamespace(rows=lambda: [("doc_ids_kwd", kind, "", "")]))
        predicate = InfinityConnectionBase.equivalent_condition_to_str(connection, {"doc_ids_kwd": ["O'Reilly", "a%b_c!"]}, table)
        assert predicate and "O''Reilly" in predicate
        assert ("json_contains" in predicate) == (kind == "Json")
        assert ("a!%b!_c!!" in predicate) == (kind == "Varchar")
        assert InfinityConnectionBase.equivalent_condition_to_str(connection, {"doc_ids_kwd": []}, table) == "1=0"


def test_navigation_conditions_are_exact_and_legacy_search_checks_the_schema() -> None:
    import pytest

    connection = SimpleNamespace(field_keyword=lambda _: True, convert_matching_field=lambda field: field)
    encode = InfinityConnectionBase.equivalent_condition_to_str
    for field in ("compile_kwd", "type_kwd", "parent_kwd"):
        assert encode(connection, {field: ["root", "O'Reilly"]}) == f"({field}='root' OR {field}='O''Reilly')"
        assert encode(connection, {field: []}) == "1=0"
        with pytest.raises(ValueError):
            encode(connection, {field: [None]})
    assert encode(connection, {"tag_kwd": "root"}) == "filter_fulltext('tag_kwd', 'root')"
    clause = {"must_not": {"exists": "compile_kwd"}}

    def failed_schema() -> None:
        raise RuntimeError("schema unavailable")

    with pytest.raises(RuntimeError, match="schema unavailable"):
        encode(connection, clause, SimpleNamespace(show_columns=failed_schema), read_legacy_chunks=True)
