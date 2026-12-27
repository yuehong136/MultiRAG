"""Page identity, generated navigation and in-flight cancellation."""

import asyncio
from threading import Event
from typing import Any
from unittest.mock import Mock

import numpy as np
import pytest

from api.db.services.compiled_output_service import stage_index
from api.db.services.compiled_skill_service import _prune, _unlink
from api.db.services.file_commit_service import CommitError
from core.svr.dataset_skill_generator import SkillNode, skill_node_es_row, skill_tree_node
from core.utils.compilation_index import CompilationIndex


def _node(key: str, *children: SkillNode) -> SkillNode:
    return SkillNode(0, key, f"Overview: {key}", np.ones(5), ["d"], children=list(children), folder_name=key)


def test_remove_uses_the_tree_not_a_prefix_or_a_markdown_match() -> None:
    first = _node("path/one", _node("unnested-id"))
    sibling = _node("path/one-more")
    parent = _node("chapter", first, sibling)
    parent.summary = "See also\n- **path/one/** (1 docs): Example"
    roots = [skill_tree_node(parent), skill_tree_node(_node("path/one/separate-root"))]
    retained, removed, owner = _prune(roots, "path/one")
    assert removed == {"path/one", "unnested-id"}
    assert owner == "chapter"
    assert [row["skill_kwd"] for row in retained] == ["chapter", "path/one/separate-root"]
    assert retained[0]["children_kwd"] == [skill_tree_node(sibling)]
    assert len(roots[0]["children_kwd"]) == 2
    row = skill_node_es_row("kb", parent)
    changed = _unlink(row, "path/one")
    assert changed["children_kwd"] == ["path/one-more"]
    assert "- **path/one-more/** (1 docs)" in changed["md_with_weight"]
    assert changed["md_with_weight"].split("## Overview")[1].count("- **path/one/**") == 1
    assert changed["source_doc_ids"] == row["source_doc_ids"]
    empty = _unlink(changed, "path/one-more")
    assert empty["children_kwd"] == []
    assert "## Contents" not in empty["md_with_weight"]
    assert "## Overview" in empty["md_with_weight"]
    assert _prune(roots, "other") == (roots, set(), None)
    assert _prune(roots[:1], "chapter") == ([], {"chapter", "path/one", "path/one-more", "unnested-id"}, None)


def test_duplicate_identifiers_are_not_safe_to_delete() -> None:
    with pytest.raises(CommitError, match="Inconsistent"):
        _prune([skill_tree_node(_node("root", _node("duplicate"))), skill_tree_node(_node("duplicate"))], "duplicate")


async def test_cancel_during_milvus_staging_removes_the_new_keys() -> None:
    entered = Event()
    release = Event()
    index = Mock(spec=CompilationIndex)
    rows = [{"id": "page", "compile_kwd": "skill"}]
    result = [{"parts": ["unpublished"]}]

    def write(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        assert items == rows
        entered.set()
        assert release.wait(timeout=5)
        return result

    index.write.side_effect = write
    task = asyncio.create_task(stage_index(index, rows))
    assert await asyncio.to_thread(entered.wait, 5)
    task.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    index.remove_verified.assert_called_once_with(result)
