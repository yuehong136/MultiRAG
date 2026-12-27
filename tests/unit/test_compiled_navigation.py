from copy import deepcopy
from typing import Any

import pytest

from api.db.services.compiled_navigation_service import _prune, revision_of
from api.db.services.file_commit_service import CommitError
from core.advanced_rag.knowlege_compile.dataset_nav import _make_nav_cluster_row, _make_nav_doc_row


def _rows() -> list[dict[str, Any]]:
    return [
        _make_nav_cluster_row("kb", "top", "deleted marker", "root", 0, ["a", "b", "c"], [0.0, 0.0, 1.0]),
        _make_nav_cluster_row("kb", "one", "deleted marker", "top", 1, ["a", "b"], [0.0, 0.0, 1.0]),
        _make_nav_doc_row("kb", "a", "deleted marker", "one", 2, [0.0, 0.0, 1.0]),
        _make_nav_doc_row("kb", "b", "second", "one", 2, [1.0, 0.0, 0.0]),
        _make_nav_doc_row("kb", "c", "third", "top", 1, [0.0, 1.0, 0.0]),
    ]


def test_rebuild_both_ancestors_from_survivors_without_model_or_source_mutation() -> None:
    rows = _rows()
    original = deepcopy(rows)
    changed, (group, top) = _prune(rows, rows[2]["id"])
    assert rows == original
    assert changed == {r["id"] for r in rows[:3]}
    assert group["doc_ids_kwd"] == ["b"] and group["doc_count_int"] == 1
    assert top["doc_ids_kwd"] == ["b", "c"] and top["doc_count_int"] == 2
    assert "deleted" not in str((group, top))
    assert "second" in top["content_with_weight"] and "third" in top["content_with_weight"]
    assert top["q_3_vec"] == pytest.approx([2**-0.5, 2**-0.5, 0])
    changed, (top,) = _prune(rows, rows[1]["id"])
    assert changed == {r["id"] for r in rows[:4]}
    assert top["doc_ids_kwd"] == ["c"] and top["q_3_vec"] == [0.0, 1.0, 0.0]
    assert _prune(rows, rows[0]["id"]) == ({row["id"] for row in rows}, [])


def test_last_leaf_prunes_empty_ancestors_and_detached_nodes_are_independent() -> None:
    root, group, a, _, c = _rows()
    for ancestor in (root, group):
        ancestor["doc_ids_kwd"] = ["a"]
    c["parent_kwd"] = "removed"
    assert _prune([root, group, a, c], a["id"]) == ({r["id"] for r in (a, group, root)}, [])
    assert _prune([root, group, a, c], c["id"]) == ({c["id"]}, [])
    assert _prune([{"id": "old", "doc_id": "doc", "md_with_weight": "legacy"}], "old") == ({"old"}, [])


def test_reject_ambiguous_tree_instead_of_following_a_title_or_a_cycle() -> None:
    rows = _rows()
    with pytest.raises(CommitError, match="not found"):
        _prune(rows, "one")
    rows[0]["parent_kwd"] = "one"
    with pytest.raises(CommitError, match="Inconsistent"):
        _prune(rows, rows[1]["id"])
    rows[0]["name"] = "one"
    with pytest.raises(CommitError, match="Inconsistent"):
        _prune(rows, rows[2]["id"])
    rows = _rows()
    rows[1]["doc_ids_kwd"] = ["c"]
    with pytest.raises(CommitError, match="membership"):
        _prune(rows, rows[1]["id"])


def test_republication_with_reused_ids_invalidates_confirmations() -> None:
    a, b = {"id": "a", "parts": ["one"]}, {"id": "b", "parts": ["two"]}
    assert revision_of([a, b]) == revision_of([b, a])
    assert revision_of([a, b]) != revision_of([a, {**b, "parts": ["new"]}])


def test_navigation_type_is_normalized_for_pruning_without_mutating_published_rows() -> None:
    rows = _rows()
    for row, wrap in zip(rows, (tuple, list, set, list, tuple), strict=True):
        row["type_kwd"] = wrap([row["type_kwd"]])
    rows[3]["type_kwd"] = []
    unchanged = deepcopy(rows)
    changed, (top,) = _prune(rows, rows[1]["id"])
    assert rows == unchanged
    assert changed == {row["id"] for row in rows[:4]}
    assert top["type_kwd"] == "nav_cluster" and top["doc_ids_kwd"] == ["c"]
    rows[0]["type_kwd"] = ["nav_cluster", "nav_doc"]
    with pytest.raises(CommitError, match="Inconsistent"):
        _prune(rows, rows[1]["id"])


def test_deep_subtree_is_not_cut_off_and_matching_document_names_do_not_capture_siblings() -> None:
    root, _, a, _, c = _rows()
    root["doc_ids_kwd"] = ["a", "c"]
    parent = root["name"]
    chain = []
    for depth in range(1, 70):
        name = f"chapter-{depth}"
        chain.append(_make_nav_cluster_row("kb", name, "same title", parent, depth, ["a"], [0.0, 0.0, 1.0]))
        parent = name
    a["parent_kwd"] = parent
    a["name"] = c["name"] = chain[0]["name"]
    changed, (rebuilt,) = _prune([root, *chain, a, c], chain[0]["id"])
    assert changed == {row["id"] for row in [root, *chain, a]}
    assert rebuilt["doc_ids_kwd"] == ["c"] and rebuilt["q_3_vec"] == c["q_3_vec"]
