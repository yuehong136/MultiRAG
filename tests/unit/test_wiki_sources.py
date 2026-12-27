"""Provenance is kept separately from immutable article text and vectors."""

from typing import Any

from api.db.services import wiki_sources
from core.utils.compilation_index import CompilationIndex


def test_wiki_sources_are_arrays_across_legacy_and_sql_manifests() -> None:
    name = "a'文"
    keys = [f"chunk-{i}" for i in range(2001)]
    pages: list[dict[str, Any]] = [
        {"id": "map", "compile_kwd": "artifact_map_extract", "doc_id": name, "source_chunk_ids": "legacy"},
        {"id": "mapping", "compile_kwd": "artifact_map_extract", "doc_id": "other", "source_chunk_ids": keys},
        {"id": "summary", "compile_kwd": "artifact_reduce_result"},
        {"id": "plan", "compile_kwd": "artifact_compilation_plan"},
        {"id": "topic", "compile_kwd": "artifact_page_topic", "topic_kwd": "同一话题"},
        {"id": "draft", "compile_kwd": "artifact_page_draft", "artifact_slug_kwd": "entry"},
        {"id": "article", "compile_kwd": "artifact_page", "slug_kwd": "entry", "topic_kwd": "同一话题", "source_doc_ids": [name, name, "", None, "other"], "source_chunk_ids": [*keys, keys[0]]},
        {"id": "unknown", "compile_kwd": "artifact_page", "slug_kwd": "unknown", "topic_kwd": "unknown"},
    ]
    wiki_sources.stamp(pages, {name, "other"})
    index = CompilationIndex.__new__(CompilationIndex)
    index.native = False
    rows = {r["id"]: r for r in index.read(index.write(pages))}
    assert rows["map"]["source_doc_ids"] == [name]
    assert rows["map"]["source_chunk_ids"] == ["legacy"]
    for key in ("plan", "summary", "topic", "draft", "article"):
        assert rows[key]["source_doc_ids"] == [name, "other"]
    assert rows["draft"]["source_chunk_ids"] == keys
    assert set(rows["topic"]["source_chunk_ids"]) == set(keys)
    assert rows["unknown"]["source_doc_ids"] == []
    assert wiki_sources.alteration({name, "new"}, [rows["article"]])["removed_doc_ids"] == ["other"]
