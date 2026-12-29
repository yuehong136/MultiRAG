"""
TokenChunker utility wrapper.

This module keeps the analyze_v2 direct-call interface while reusing the
runtime implementation from core.flow.chunker.token_chunker.
"""

import logging
from collections.abc import Callable
from typing import Any

from common.float_utils import normalize_overlapped_percent
from common.misc_utils import thread_pool_exec
from core.flow.chunker.token_chunker import _filter_chunks, _finalize_json_chunks, split_json_payload, split_text_payload

logger = logging.getLogger(__name__)


class FlowTokenChunker:
    """Canvas-free TokenChunker facade for analyze_v2 and service utilities."""

    @staticmethod
    async def split_text(
        text: str,
        chunk_token_size: int = 512,
        delimiters: list[str] | None = None,
        overlapped_percent: float | int = 0,
        children_delimiters: list[str] | None = None,
        callback: Callable[..., Any] | None = None,
        *,
        delimiter_mode: str = "token_size",
        length: tuple[int, int] | None = None,
        drop_empty: bool = False,
        drop_duplicates: bool = False,
    ) -> list[dict]:
        if callback:
            callback(0.1, "Start to split into chunks.")

        docs = await thread_pool_exec(
            split_text_payload,
            text or "",
            chunk_token_size,
            normalize_overlapped_percent(overlapped_percent),
            delimiter_mode,
            delimiters if delimiters is not None else ["\n"],
            children_delimiters or [],
            length,
        )
        docs = _filter_chunks(docs, drop_empty, drop_duplicates)
        if callback:
            callback(1.0, f"Split into {len(docs)} chunks.")

        return docs

    @staticmethod
    async def split_json(
        json_result: list[dict] | None,
        chunk_token_size: int = 512,
        delimiters: list[str] | None = None,
        overlapped_percent: float | int = 0,
        children_delimiters: list[str] | None = None,
        table_context_size: int = 0,
        image_context_size: int = 0,
        callback: Callable[..., Any] | None = None,
        *,
        delimiter_mode: str = "token_size",
        chapters: bool = False,
        length: tuple[int, int] | None = None,
        drop_empty: bool = False,
        drop_duplicates: bool = False,
    ) -> list[dict]:
        if callback:
            callback(0.1, "Start to split into chunks.")

        chunks = await thread_pool_exec(
            split_json_payload,
            json_result or [],
            chunk_token_size,
            normalize_overlapped_percent(overlapped_percent),
            delimiter_mode,
            delimiters if delimiters is not None else ["\n"],
            children_delimiters or [],
            length,
            table_context_size,
            image_context_size,
            chapters=chapters,
        )
        docs = chunks if delimiter_mode == "one" else _finalize_json_chunks(chunks, keep_whitespace=length is not None)
        docs = _filter_chunks(docs, drop_empty, drop_duplicates)
        if callback:
            callback(1.0, f"Split into {len(docs)} chunks.")

        return docs


async def split_chunks(
    parsed_result: dict,
    chunk_token_size: int = 512,
    delimiters: list[str] | None = None,
    overlapped_percent: float | int = 0,
    children_delimiters: list[str] | None = None,
    table_context_size: int = 0,
    image_context_size: int = 0,
    callback: Callable[..., Any] | None = None,
    *,
    delimiter_mode: str = "token_size",
    chunk_size: int = 256,
    overlap: int = 0,
    drop_empty: bool = False,
    drop_duplicates: bool = False,
) -> list[dict]:
    """
    Split parser output with the TokenChunker runtime semantics.

    REST/API field names stay unchanged: callers may still pass
    ``splitter_config`` and its existing keys.
    """
    length = (chunk_size, overlap) if delimiter_mode == "length" else None
    output_format = parsed_result.get("output_format")

    if output_format in {"text", "markdown", "html"}:
        payload = parsed_result.get(output_format, "")
        if not payload or (length is None and not str(payload).strip()):
            logger.warning("Empty %s payload for TokenChunker, keys=%s", output_format, parsed_result.keys())
            return []

        return await FlowTokenChunker.split_text(
            str(payload),
            chunk_token_size,
            delimiters,
            overlapped_percent,
            children_delimiters,
            callback,
            delimiter_mode=delimiter_mode,
            length=length,
            drop_empty=drop_empty,
            drop_duplicates=drop_duplicates,
        )

    if output_format in {"json", "chunks"}:
        return await FlowTokenChunker.split_json(
            parsed_result.get(output_format, []),
            chunk_token_size,
            delimiters,
            overlapped_percent,
            children_delimiters,
            table_context_size,
            image_context_size,
            callback,
            delimiter_mode=delimiter_mode,
            chapters=output_format == "chunks",
            length=length,
            drop_empty=drop_empty,
            drop_duplicates=drop_duplicates,
        )

    raise ValueError(f"Unsupported output_format: {output_format}")
