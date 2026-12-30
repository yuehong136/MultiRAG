"""One chat turn owns its research state, including the ordered citation pool."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Awaitable, Callable
from copy import deepcopy
from functools import partial
from typing import Any

from common.asyncio_utils import finish_owned_work
from core.prompts.generator import message_fit_in
from core.utils.tavily_conn import Tavily

from .harness.config import get_mode
from .harness.prompts.report_prompt import EMPTY, PARTIAL, REPORT
from .harness.types import Row
from .think_log import END, START, Progress, Stage, emit

_LOG = logging.getLogger(__name__)


def _recent_history(messages: list[Row]) -> list[Row]:
    history = []
    for message in messages[:-1][-6:]:
        role, content = message.get("role"), message.get("content")
        if role in ("user", "assistant") and isinstance(content, str):
            visible = re.sub(r"<(think|retrieving)>.*?</\1>", "", content, flags=re.DOTALL)
            visible = re.sub(r"\[ID:\d+\]|##\d+\$\$", "", visible).strip()
            if visible:
                history.append({"role": role, "content": visible[:768]})
    return history


def _kb_id(chunk: Row) -> str:
    value = chunk.get("kb_id")
    if isinstance(value, list) and len(value) == 1:
        value = value[0]
    return value if isinstance(value, str) else ""


def _empty() -> Row:
    return {"total": 0, "chunks": [], "doc_aggs": []}


class RAGTools:
    def __init__(
        self,
        chat_mdl: Any,
        prompt_config: Row,
        kb_retrieve: partial | None = None,
        *,
        reader_id: str | None = None,
        internet_enabled: bool = False,
        messages: list[Row] | None = None,
        compilation: dict[str, list[Row]] | None = None,
        sql: Callable[..., Awaitable[Row | None]] | None = None,
    ) -> None:
        self.reader_id = reader_id
        self.chat_mdl = chat_mdl
        self._kb_retrieve = kb_retrieve
        self.history = _recent_history(messages or [])
        self.user_question = str(messages[-1]["content"]) if messages else ""
        key = prompt_config.get("tavily_api_key")
        self.web_key = key.strip() if internet_enabled and isinstance(key, str) else ""
        self.has_web = bool(self.web_key)
        self._web_result: Row | None = None
        self._web_lock = asyncio.Lock()
        # These lookups belong to one chat turn. Independent claims may issue
        # the same retrieval concurrently, but never share mutable citations.
        self._search_cache: dict[tuple[Any, ...], Row] = {}
        self._search_locks: dict[tuple[Any, ...], asyncio.Lock] = {}
        fixed = kb_retrieve.keywords if kb_retrieve else {}
        self.kb_ids = tuple(fixed.get("kb_ids", ()))
        self.bindings = dict(zip(self.kb_ids, zip(fixed.get("tenant_id", ()), fixed.get("kb_names", ()), strict=True), strict=True))
        self.embed_mdl = fixed.get("embd_mdl")
        selected = fixed.get("doc_ids")
        self.doc_ids: list[str] | None = None if selected is None else list(dict.fromkeys(selected))
        if self.doc_ids is not None and "-999" in self.doc_ids:
            self.doc_ids = []

        def permitted(row: Row) -> bool:
            if self.doc_ids is None:
                return True
            if row.get("compile_kwd") == "wiki_page" and "parts" in row and "source_doc_ids" not in row:
                # Native page manifests omit provenance until hydration.
                return bool(self.doc_ids)
            refs = row.get("source_doc_ids", row.get("doc_ids_kwd", [row.get("doc_id")]))
            return isinstance(refs, list) and bool(refs) and all(doc in self.doc_ids for doc in refs)

        self.compilation = {key: [row for row in rows if permitted(row)] for key, rows in (compilation or {}).items() if key in self.bindings}
        self.sql = sql if self.kb_ids and self.doc_ids != [] and not fixed.get("filter_exp") else None
        self.kbinfos = _empty()
        self.mode = get_mode(3)
        self.outcome = "insufficient"
        self.callback: Progress | None = None

    def within_documents(self, kb: str, documents: list[str]) -> RAGTools:
        """Bind a follow-up to one reader and dataset without changing concurrent claims."""
        if kb not in self.bindings or self._kb_retrieve is None:
            raise PermissionError("Dataset outside this chat")
        tenant, name = self.bindings[kb]
        docs = [d for d in dict.fromkeys(documents) if self.doc_ids is None or d in self.doc_ids]
        retrieve = partial(self._kb_retrieve, tenant_id=[tenant], kb_ids=[kb], kb_names=[name], doc_ids=docs)
        if self.reader_id is not None:
            retrieve = partial(retrieve, source_reader_id=self.reader_id)
        # Reapply the manifest filter. Keep lookup caches private so access is
        # rechecked even if a previous call used the same query and documents.
        scoped = RAGTools(self.chat_mdl, {}, retrieve, reader_id=self.reader_id, compilation=self.compilation)
        scoped.mode, scoped.callback = self.mode, self.callback
        return scoped

    async def ask(self, system: str, data: Row, *, native: Any = None) -> str:
        message = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        budget = int((getattr(self.chat_mdl, "max_length", None) or 8192) * 0.75)
        _, fitted = message_fit_in([{"role": "system", "content": system}, {"role": "user", "content": message}], budget)
        # Intermediate prompts must never invoke application-bound tools.
        result = await (native or self.chat_mdl).async_chat(fitted[0]["content"], fitted[1:], {"temperature": 0}, allow_tools=native is not None)
        if not isinstance(result, str) or result.lstrip().startswith("**ERROR**"):
            raise RuntimeError("Research model unavailable")
        return result

    def excerpts(self, chunks: list[Row] | None = None) -> list[Row]:
        rows = self.kbinfos["chunks"] if chunks is None else chunks
        return [
            {"id": index, "chunk_id": row.get("chunk_id"), "doc_id": row.get("doc_id"), "text": (row.get("content_with_weight") or row.get("text") or "")[:700]} for index, row in enumerate(rows[:16])
        ]

    async def progress(self, stage: Stage, *, count: int = 0, round_number: int = 0) -> None:
        await emit(self.callback, stage, count=count, round_number=round_number)

    async def lookup(
        self, query: str, *, kb: str | None = None, docs: list[str] | None = None, mode: str | None = None, chunk_ids: list[str] | None = None, dataset_map: bool = False, refresh_sources: bool = False
    ) -> Row:
        if self._kb_retrieve is None or self.doc_ids == []:
            return _empty()
        # Compiler rows have their own publication and provenance checks.
        options: Row = {"must_not": {"exists": "compile_kwd"}}
        if kb is not None:
            if kb not in self.bindings:
                raise PermissionError("Dataset outside this chat")
            tenant, name = self.bindings[kb]
            options.update(tenant_id=[tenant], kb_ids=[kb], kb_names=[name])
        if docs is not None:
            narrowed = [d for d in dict.fromkeys(docs) if self.doc_ids is None or d in self.doc_ids]
            if not narrowed:
                return _empty()
            options["doc_ids"] = narrowed
            if kb is not None and self.reader_id is not None:
                options["source_reader_id"] = self.reader_id
        if chunk_ids is not None:
            if not chunk_ids:
                return _empty()
            if kb is None or not docs:
                raise ValueError("Source chunks require a dataset and document scope")
            options["chunk_ids"] = list(dict.fromkeys(chunk_ids))
        if mode is not None:
            if mode not in ("sparse", "dense") or (mode == "dense" and self.embed_mdl is None):
                raise ValueError("Unsupported retrieval mode")
            options["search_mode"] = {mode: {}}
        selected = options.get("doc_ids", self.doc_ids)
        if selected is not None:
            # Never reuse a mutable selection retained by a caller's partial.
            options["doc_ids"] = list(selected)
        datasets = options.get("kb_ids", self.kb_ids)
        if (dataset_map or refresh_sources) and self.reader_id is not None:
            if kb is None:
                raise ValueError("Dataset navigation requires a dataset binding")
            # A map miss and an exact reference both need fresh authorization.
            # Never serve previously visible passages after membership changes.
            if dataset_map and selected is None:
                options.update(source_reader_id=self.reader_id, dataset_map_fallback=True)
            result = await self._kb_retrieve(question=query, **options)
            return self._checked_result(result, datasets, selected, chunk_ids)
        # Bindings, filters and limits come from the immutable per-turn retriever.
        # Exact source reads preserve publication order before pagination.
        key = (" ".join(query.split()).casefold(), tuple(datasets), mode, None if selected is None else tuple(sorted(selected)), None if chunk_ids is None else tuple(options["chunk_ids"]))
        async with self._search_locks.setdefault(key, asyncio.Lock()):
            if key not in self._search_cache:
                result = await self._kb_retrieve(question=query, **options)
                self._search_cache[key] = self._checked_result(result, datasets, selected, chunk_ids)
            else:
                await self.progress(Stage.REUSE)
            return deepcopy(self._search_cache[key])

    @staticmethod
    def _checked_result(result: Row, datasets: list[str] | tuple[str, ...], selected: list[str] | None, chunk_ids: list[str] | None) -> Row:
        chunks = result.get("chunks", [])
        for chunk in chunks:
            if chunk.get("compile_kwd") or (chunk_ids is not None and chunk.get("chunk_id") not in chunk_ids):
                raise PermissionError("Search result outside the published source references")
            if (datasets and _kb_id(chunk) not in datasets) or (selected is not None and chunk.get("doc_id") not in selected):
                raise PermissionError("Search result outside this chat")
        # Aggregations can cover more hits than the returned evidence.
        documents = {c.get("doc_id") for c in chunks}
        aggs = [a for a in result.get("doc_aggs", []) if not datasets or a.get("doc_id") in documents]
        return {"chunks": list(chunks), "doc_aggs": aggs, "total": result.get("total", 0)}

    async def web(self) -> Row:
        if not self.has_web or not self.user_question:
            return _empty()
        async with self._web_lock:
            if self._web_result is None:
                await self.progress(Stage.WEB)
                found: Row = await finish_owned_work(asyncio.to_thread(Tavily(self.web_key).retrieve_chunks, self.user_question))
                self._web_result = found
            return self._web_result

    async def _retrieve_information(self, search_query: str) -> Row:
        result = await self.lookup(search_query)
        if self.has_web:
            if not self.user_question:
                self.user_question = search_query
            self.merge(result, await self.web())
        return result

    @staticmethod
    def merge(target: Row, result: Row) -> None:
        # Workers return private results. Merge only in plan order so citations
        # cannot change when two searches complete in the opposite order.
        seen = {(_kb_id(c), c.get("doc_id"), c.get("chunk_id")) for c in target["chunks"]}
        docs = {d["doc_id"] for d in target["doc_aggs"]}
        for chunk in result.get("chunks", []):
            key = (_kb_id(chunk), chunk.get("doc_id"), chunk.get("chunk_id"))
            if key not in seen and len(seen) < 128:
                seen.add(key)
                target["chunks"].append(chunk)
        for agg in result.get("doc_aggs", []):
            if agg["doc_id"] not in docs and len(docs) < 128:
                docs.add(agg["doc_id"])
                target["doc_aggs"].append(agg)
        target["total"] = target.get("total", 0) + result.get("total", 0)

    async def _research(self, question: str, query: str) -> None:
        from .agentic_rag_graph import run_agentic_rag

        # Clone at the start of the async turn. Scoped document views borrow
        # this unbound model. Only native claims need another private binding.
        original = self.chat_mdl
        isolate = getattr(original, "isolated", None)
        if not callable(isolate):
            await run_agentic_rag(self, question, query)
            return
        async with isolate() as research_model:
            self.chat_mdl = research_model
            try:
                await run_agentic_rag(self, question, query)
            finally:
                self.chat_mdl = original

    async def research(self, chunk_info: Row, question: str, query: str, depth: int = 3, callback: Progress | None = None) -> None:
        self._search_cache.clear()
        self._search_locks.clear()
        self.mode = get_mode(depth)
        self.kbinfos = chunk_info
        self.user_question = self.user_question or question
        if callback is not None:
            await callback(START)
        self.callback = callback
        deadline = asyncio.timeout(self.mode.timeout_seconds)
        try:
            async with deadline:
                await self._research(question, query)
        except TimeoutError:
            if not deadline.expired() or not self.kbinfos["chunks"]:
                _LOG.warning("[Agentic RAG] Research timed out without a usable result.")
                raise
            self.outcome = "partial"
            await self.progress(Stage.LIMIT)
        except asyncio.CancelledError:
            _LOG.info("[Agentic RAG] Research cancelled.")
            raise
        except Exception:
            _LOG.warning("[Agentic RAG] Research failed.")
            raise
        finally:
            self.callback = None
            if callback is not None:
                await callback(END)

    def report_prompt(self) -> str:
        if not self.kbinfos["chunks"]:
            return EMPTY
        return REPORT if self.outcome == "sufficient" else f"{REPORT}\n{PARTIAL}"
