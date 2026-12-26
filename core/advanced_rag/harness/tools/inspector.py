"""Inspect the current claim's evidence without expanding its document scope."""

from __future__ import annotations

from ..types import Row
from .search import _narrow_by_keywords


def _neighbors(chunks: list[Row], chunk_id: str, before: int, after: int, *, include: bool) -> list[Row]:
    found = [c for c in chunks if c.get("chunk_id") == chunk_id]
    if len(found) != 1:
        return []
    target = found[0]
    same = [c for c in chunks if c.get("doc_id") == target.get("doc_id") and c.get("kb_id") == target.get("kb_id")]
    same.sort(key=lambda c: c.get("positions") or [])
    pos = same.index(target)
    return [c for c in same[max(0, pos - before) : pos + after + 1] if include or c is not target]


def open_context(chunks: list[Row], chunk_id: str) -> list[Row]:
    return _neighbors(chunks, chunk_id, 2, 2, include=True)


def compare_sources(chunks: list[Row], chunk_ids: list[str]) -> list[Row]:
    return [c for c in chunks if c.get("chunk_id") in chunk_ids]


def grep_within(chunks: list[Row], doc_id: str, pattern: str) -> list[Row]:
    return _narrow_by_keywords([c for c in chunks if c.get("doc_id") == doc_id], pattern)


def request_adjacent(chunks: list[Row], chunk_id: str, direction: str) -> list[Row]:
    return _neighbors(chunks, chunk_id, 3 if direction == "previous" else 0, 3 if direction == "next" else 0, include=False)
