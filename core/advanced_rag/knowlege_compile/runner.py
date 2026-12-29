"""Bound extraction, local preparation and ordered publication per document."""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from itertools import zip_longest
from typing import Any

from common.exceptions import TaskCanceledException
from common.token_utils import num_tokens_from_string
from core.advanced_rag.knowlege_compile import structure
from core.advanced_rag.knowlege_compile._common import COMPILE_MAX_IN_FLIGHT, STRUCTURE_DEFAULT_CONTEXT, bounded_map

STRUCTURE_CONTEXT_FRACTION = 0.5
DOC_STRUCTURE_COMPILE_MAX_IN_FLIGHT = COMPILE_MAX_IN_FLIGHT
DOC_STRUCTURE_LLM_POOL_SIZE = 20
DOC_STRUCTURE_MERGE_MAX_DOCS = 512
DOC_STRUCTURE_MERGE_MAX_IN_FLIGHT = 3
STRUCTURE_CHAIN_CORRECTION_TIMEOUT_S = 120.0

Row = dict[str, Any]


@dataclass(slots=True)
class StructureInput:
    template: Row
    chunks: list[Row]
    chat: Any
    language: str

    @property
    def key(self) -> str:
        return self.template["id"]


def structure_budget(item: StructureInput) -> int:
    context = getattr(item.chat, "max_length", None) or STRUCTURE_DEFAULT_CONTEXT
    kind = item.template["config"].get("kind", item.template["kind"])
    if kind == "knowledge_graph":
        return min(4096, max(2048, int(context * 0.1)))
    return max(1024, int(context * STRUCTURE_CONTEXT_FRACTION))


def structure_batches(item: StructureInput, check: Callable[[], None]) -> Iterator[list[Row]]:
    budget = structure_budget(item)
    batch: list[Row] = []
    seen: set[str] = set()
    tokens = 0
    for chunk in item.chunks:
        check()
        key = chunk.get("id")
        text = chunk.get("content_with_weight") or chunk.get("text")
        if not key or key in seen or not isinstance(text, str) or not text.strip():
            continue
        seen.add(key)
        size = num_tokens_from_string(text)
        if batch and tokens + size > budget:
            yield batch
            batch, tokens = [], 0
        batch.append(chunk)
        tokens += size
        if tokens >= budget:
            yield batch
            batch, tokens = [], 0
    if batch:
        yield batch


async def prepare_semantic_batches(item: StructureInput, doc_id: str, cancel_check: Callable[[], bool]) -> tuple[list[Row], list[Row]]:
    """Determine durable sources once. Keep the extracted payloads for publication."""

    def check() -> None:
        if cancel_check():
            raise TaskCanceledException("Semantic grouping cancelled")

    async def extract(batch: list[Row]) -> tuple[list[Row], Row]:
        return await structure.extract_semantic_batch(batch, doc_id, item.template["config"], item.chat, item.language, check)

    batches = list(structure_batches(item, check))
    results = await bounded_map(batches, DOC_STRUCTURE_COMPILE_MAX_IN_FLIGHT, extract)
    check()
    return [group for groups, _ in results for group in groups], [result for _, result in results]


async def run_structure_compile_over_batches(
    inputs: list[StructureInput], embedding: Any, tenant: str, kb: str, doc_id: str, cancel_check: Callable[[], bool], progress: Callable[[str], None] | None = None
) -> None:
    if not inputs:
        return
    pool = structure.LLMCallPool(DOC_STRUCTURE_LLM_POOL_SIZE)
    buffers: dict[str, list[Row]] = {item.key: [] for item in inputs}
    aliases: dict[str, dict[str, str]] = {item.key: {} for item in inputs}
    if len(buffers) != len(inputs):
        raise ValueError("Repeated compilation template")
    texts = {row["id"]: row.get("content_with_weight") or row.get("text") or "" for item in inputs for row in item.chunks if row.get("id")}
    produced: set[str] = set()
    extractions: deque[tuple[StructureInput, asyncio.Task[list[Row]]]] = deque()
    flushes: deque[asyncio.Task[None]] = deque()

    def check() -> None:
        if cancel_check():
            raise TaskCanceledException("Structure compilation cancelled")

    def outstanding() -> list[asyncio.Task[Any]]:
        return [*flushes, *(task for _, task in extractions)]

    async def wait_until_ready(head: asyncio.Task[Any]) -> None:
        # Even completed out-of-order jobs count against the window. Watch
        # *all* tasks so a later failure can interrupt a stalled head.
        while True:
            check()
            waiting = []
            for task in outstanding():
                if task.done():
                    task.result()
                else:
                    waiting.append(task)
            if head.done():
                return
            await asyncio.wait(waiting, timeout=0.25, return_when=asyncio.FIRST_COMPLETED)

    async def flush(item: StructureInput, rows: list[Row], previous: asyncio.Task[None] | None) -> None:
        check()
        chat = pool.wrap(item.chat, priority=20)
        kind = item.template["config"].get("kind", item.template["kind"])
        docs, local_aliases = await structure.prepare_structure_merge(rows, chat, embedding)
        check()
        if kind in structure.CHAIN_KINDS:
            try:
                async with asyncio.timeout(STRUCTURE_CHAIN_CORRECTION_TIMEOUT_S):
                    docs = await structure.validate_and_correct_chain(docs, texts, chat, kind)
            except TimeoutError:
                logging.warning("Chain validation timed out, retaining locally merged structure")
        # Only the native search/write phase depends on predecessor rows.
        if previous is not None:
            await asyncio.shield(previous)
        check()
        stats = await structure.merge_compiled_structures(
            docs, chat, embedding, tenant, kb, compilation_template_id=item.key, cancel_check=cancel_check, local_aliases=local_aliases, prior_aliases=aliases[item.key]
        )
        if not stats.get("graphs") or stats["inserted"] + stats["updated"] + stats["duplicates_dropped"] != len(docs):
            raise ValueError("Incomplete structure merge")
        check()

    async def submit_flush(item: StructureInput) -> None:
        if len(flushes) >= DOC_STRUCTURE_MERGE_MAX_IN_FLIGHT:
            await wait_until_ready(flushes[0])
            flushes.popleft().result()
        check()
        rows, buffers[item.key] = buffers[item.key], []
        previous = flushes[-1] if flushes else None
        flushes.append(asyncio.create_task(flush(item, rows, previous)))

    async def consume() -> None:
        item, task = extractions[0]
        await wait_until_ready(task)
        extractions.popleft()
        for row in task.result():
            produced.add(item.key)
            buffers[item.key].append(row)
            if len(buffers[item.key]) == DOC_STRUCTURE_MERGE_MAX_DOCS:
                await submit_flush(item)

    def batches(item: StructureInput) -> Iterator[tuple[list[Row], Row | None]]:
        prepared = item.template.get("pipeline_extractions")
        if prepared is not None:
            indexed = {row["id"]: row for row in item.chunks}
            ids = [key for result in prepared for key in result["sources"]]
            if ids != list(indexed):
                raise TaskCanceledException("Semantic compilation sources changed")
            if progress:
                progress(f"Using {len(ids)} semantic chunks for template {item.key}")
            for extraction in prepared:
                yield [indexed[key] for key in extraction["sources"]], extraction
        else:
            for batch in structure_batches(item, check):
                yield batch, None

    try:
        # Take one batch per template at a time. A large model must not force
        # a smaller one to inherit its context budget or its source selection.
        for number, group in enumerate(zip_longest(*(batches(item) for item in inputs)), start=1):
            for item, entry in zip(inputs, group, strict=True):
                if entry is None:
                    continue
                batch, prepared = entry
                if len(extractions) >= DOC_STRUCTURE_COMPILE_MAX_IN_FLIGHT:
                    await consume()
                check()
                if progress:
                    progress(f"Compiling structure batch {number} for template {item.key}")
                work = (
                    structure.compile_prepared_batch(prepared, batch, item.template, embedding, doc_id, item.language)
                    if prepared is not None
                    else structure.compile_structure_from_text(
                        batch,
                        item.template["config"],
                        pool.wrap(item.chat, priority=30),
                        embedding,
                        doc_id,
                        language=item.language,
                        max_workers=3,
                        compilation_template_id=item.key,
                    )
                )
                extractions.append((item, asyncio.create_task(work)))
        while extractions:
            await consume()
        for item in inputs:
            if item.key not in produced:
                raise ValueError("No compiled structure was produced")
            if buffers[item.key]:
                await submit_flush(item)
        while flushes:
            await wait_until_ready(flushes[0])
            flushes.popleft().result()
        # An edge in the last flush can still connect the first entity. Propagate
        # failures so the worker never publishes a partially cleaned workspace.
        for item in inputs:
            check()
            if structure._struct_infer_type(item.template["config"]) == "timeline":
                await structure.cleanup_timeline_isolated_entities(tenant, kb, doc_id, compilation_template_id=item.key)
        check()
    finally:
        tasks = outstanding()
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
