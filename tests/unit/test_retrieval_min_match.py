"""Retrieval thresholds reach text expressions independently of candidate fusion."""

import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from common.doc_store.doc_store_base import DocStoreConnection, FusionExpr, MatchDenseExpr, MatchTextExpr
from core.nlp.search import Dealer
from core.utils.es_conn import ESConnection


def _empty() -> MagicMock:
    store = MagicMock(spec=DocStoreConnection)
    store.db_type.return_value = "elasticsearch"
    store.get_total.return_value = 0
    store.get_doc_ids.return_value = []
    store.get_highlight.return_value = {}
    store.get_aggregation.return_value = []
    store.get_fields.return_value = {}
    return store


@pytest.mark.parametrize("question", ["annual risk report", "年度风险报告"])
@pytest.mark.parametrize("weight", [None, 0.0, 0.79, 0.8, 0.81, 1.0])
async def test_initial_and_empty_retry_keep_scope_and_candidate_weights(monkeypatch: pytest.MonkeyPatch, question: str, weight: float | None) -> None:
    store = _empty()
    dealer = Dealer(store)
    vector = AsyncMock(return_value=MatchDenseExpr("q_2_vec", [1.0, 0.0], "float", "cosine", 8, {"similarity": 0.4}))
    monkeypatch.setattr(dealer, "get_vector", vector)
    options = {} if weight is None else {"vector_similarity_weight": weight}
    output = await dealer.retrieval(
        question,
        None,
        object(),
        "tenant",
        ["book"],
        1,
        3,
        kb_ids=["kb"],
        doc_ids=["selected"],
        search_mode={"hybrid": {"weight_dense": 0.9, "weight_sparse": 0.1}},
        similarity_threshold=0.4,
        **options,
    )
    assert output["chunks"] == [] and store.search.call_count == 2 and vector.await_count == 1
    expected = (0.0, 0.0) if weight is not None and weight >= 0.8 else (0.3, 0.1)
    cls = next(cell.cell_contents for cell in ESConnection.__closure__ if isinstance(cell.cell_contents, type))
    conn = object.__new__(cls)
    conn.logger = MagicMock()
    conn.index_exist = MagicMock(return_value=True)
    conn.es = MagicMock()
    conn.es.search.return_value = {"hits": {"hits": [], "total": {"value": 0}}, "timed_out": False}
    for call, minimum, similarity in zip(store.search.call_args_list, expected, (0.4, 0.17), strict=True):
        filters, expressions = call.args[2:4]
        assert filters["doc_id"] == ["selected"] and filters["kb_id"] == ["kb"] and filters["available_int"] == 1
        text, dense, fusion = expressions
        assert isinstance(text, MatchTextExpr) and text.extra_options["minimum_should_match"] == minimum
        assert isinstance(dense, MatchDenseExpr) and dense.extra_options["similarity"] == similarity
        assert isinstance(fusion, FusionExpr) and fusion.fusion_params == {"weights": "0.1,0.9"}
        conn.search(*call.args, **call.kwargs)
        body = conn.es.search.call_args.kwargs["body"]
        assert body["query"]["bool"]["must"][0]["query_string"]["minimum_should_match"] == f"{int(100 * minimum)}%"
        knn = body["knn"][0] if isinstance(body["knn"], list) else body["knn"]
        scope = json.dumps(knn["filter"])
        assert "selected" in scope and "kb_id" in scope and "available_int" in scope and "query_string" not in scope
        assert knn["boost"] == 0.9 and knn["similarity"] == similarity


async def test_text_only_does_not_relax_or_retry() -> None:
    store = _empty()
    await Dealer(store).retrieval("年度风险报告", None, None, "tenant", ["book"], 1, 3, search_mode={"sparse": {}}, vector_similarity_weight=1.0)
    store.search.assert_called_once()
    (text,) = store.search.call_args.args[3]
    assert text.extra_options["minimum_should_match"] == 0.3
