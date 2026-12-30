import pytest

from common.doc_store.retrieval_sql import scoped_select, source_select, table_select


@pytest.mark.parametrize(
    "query",
    [
        "DELETE FROM chunks",
        "SELECT * FROM chunks; SELECT * FROM other",
        "SELECT * FROM chunks FOR UPDATE",
        "SELECT * INTO output FROM chunks",
        "SELECT * FROM other",
        "SELECT * FROM public.chunks",
        "SELECT * FROM chunks AS c JOIN other ON c.id=other.id",
        "SELECT * FROM chunks UNION SELECT * FROM other",
        "SELECT id,(SELECT COUNT(*) FROM other) FROM chunks",
        "SELECT * FROM chunks WHERE EXISTS(SELECT id FROM other)",
        "SELECT * FROM chunks WHERE id IN (SELECT id FROM other)",
        "SELECT unregistered_fn(id) FROM chunks",
        "SELECT * FROM function_source()",
        "WITH more AS (SELECT * FROM other) SELECT * FROM chunks",
        "SELECT * FROM chunks AS c(id, kb_id)",
        "SELECT * FROM chunks WHERE",
    ],
)
def test_table_select_rejects_other_sources_and_non_read_queries(query: str) -> None:
    with pytest.raises(ValueError):
        table_select(query, "chunks")


def test_scope_combines_model_expression_and_preserves_literal() -> None:
    query = scoped_select("SELECT doc_id,COUNT(*) FROM chunks WHERE value='MiX' OR kb_id = 'other' GROUP BY doc_id ORDER BY doc_id LIMIT 10", "chunks", ["mine"], ["one", "two"])
    assert "WHERE ((value = 'MiX' OR kb_id = 'other') AND kb_id = 'mine') AND doc_id IN ('one', 'two')" in query
    assert (
        source_select(query, "chunks", "docnm_kwd", True)
        == "SELECT DISTINCT doc_id, docnm_kwd, kb_id FROM chunks WHERE ((value = 'MiX' OR kb_id = 'other') AND kb_id = 'mine') AND doc_id IN ('one', 'two') LIMIT 20"
    )
    with pytest.raises(ValueError, match="source column"):
        scoped_select("SELECT 'foreign' AS doc_id FROM chunks", "chunks", ["mine"], ["mine-doc"])
    with pytest.raises(ValueError, match="Empty document"):
        scoped_select("SELECT id FROM chunks", "chunks", ["mine"], [])


def test_milvus_source_lookup_preserves_json_and_authorized_sets() -> None:
    sql = scoped_select("""SELECT SUM(chunk_data['n']) FROM chunks WHERE value > 0 OR value < 0""", "chunks", ["k1", "k2"], ["d1", "d2"], milvus=True)
    assert "chunk_data['n']" in sql
    cited = source_select(sql, "chunks", "docnm_kwd", True, milvus=True)
    assert "AND (kb_id = 'k1' OR kb_id = 'k2')" in cited and "AND (doc_id = 'd1' OR doc_id = 'd2')" in cited
    assert "DISTINCT" not in cited
