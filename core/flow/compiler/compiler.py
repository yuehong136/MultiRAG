"""Prepare semantic source boundaries before indexing and publish only after readback."""

import re
from copy import deepcopy
from typing import Any

import xxhash
from sqlalchemy import select

from agent.component.llm import LLMParam
from api.db.db_models import Document, Knowledgebase, db_connection
from api.db.joint_services.tenant_model_service import build_default_bundle_async, build_named_bundle_async
from api.db.services.compilation_template_group_service import resolve_pipeline_templates
from api.db.services.task_service import has_canceled
from common.misc_utils import thread_pool_exec
from common.token_utils import encoder, num_tokens_from_string
from core.advanced_rag.knowlege_compile.runner import StructureInput, prepare_semantic_batches
from core.flow.base import ProcessBase, ProcessParamBase
from core.flow.compiler.schema import CompilerFromUpstream
from core.utils.table_metadata import TABLE_ROW_KEY

Row = dict[str, Any]


class CompilerParam(ProcessParamBase, LLMParam):
    def __init__(self) -> None:
        super().__init__()
        self.compilation_template_group_ids: list[str] = []

    def check(self) -> None:
        # A template can select its own model, with a document or tenant default.
        super().check(require_model=False)
        if not isinstance(self.llm_id, str) or (self.llm_id and not self.llm_id.strip()):
            raise ValueError("Invalid compiler model reference")
        groups = self.compilation_template_group_ids
        if isinstance(groups, str):
            groups = [groups]
        if not isinstance(groups, list) or not groups or any(not isinstance(group, str) or not group.strip() for group in groups):
            raise ValueError("Expected nonempty compilation template group IDs")
        self.compilation_template_group_ids = list(dict.fromkeys(group.strip() for group in groups))


def _templates(tenant: str, groups: list[str]) -> list[dict[str, Any]]:
    with db_connection() as db:
        return resolve_pipeline_templates(db, tenant, groups)


def _document_model(tenant: str, doc_id: str) -> str | None:
    with db_connection() as db:
        doc = db.scalar(select(Document).join(Knowledgebase, Knowledgebase.id == Document.kb_id).where(Document.id == doc_id, Knowledgebase.tenant_id == tenant))
        if doc is None:
            raise ValueError("Document unavailable for semantic grouping")
        return (doc.parser_config or {}).get("llm_id")


def _eligible(chunk: Row) -> bool:
    return bool(chunk["text"].strip() and not chunk.get("toc_kwd") and chunk.get("available_int", 1) == 1)


class Compiler(ProcessBase):
    component_name = "Compiler"

    _PARSER_TEXT_CHUNK_TOKEN_SIZE = 1024
    _PARSER_CANDIDATE_TOKEN_SIZE = 128
    _PARSER_MIN_COARSE_CHUNK_TOKEN_SIZE = 256
    _PARSER_MIN_SPLIT_CHARACTERS = 24

    @classmethod
    def _split_slumber_level(cls, text: str, delimiters: list[str]) -> list[str]:
        """Split at boundaries while keeping delimiters with the previous part."""
        if not text:
            return []
        pattern = "|".join(re.escape(delimiter) for delimiter in sorted(delimiters, key=len, reverse=True))
        if not pattern:
            return [text]

        parts = []
        start = 0
        for match in re.finditer(pattern, text, flags=re.DOTALL):
            end = match.end()
            if end - start >= cls._PARSER_MIN_SPLIT_CHARACTERS:
                parts.append(text[start:end])
                start = end
        if start < len(text):
            parts.append(text[start:])

        # Keep very short delimiter fragments with their neighbour, matching
        # Chonkie's min_chars behavior instead of producing tiny candidates.
        merged = []
        for part in parts:
            if merged and len(part.strip()) < cls._PARSER_MIN_SPLIT_CHARACTERS:
                merged[-1] += part
            else:
                merged.append(part)
        return [part for part in merged if part.strip()]

    @classmethod
    def _slumber_candidates(cls, text: str, level: int = 0, target_token_size: int | None = None) -> list[str]:
        """Apply paragraph→sentence splitting with token fallback."""
        target_token_size = target_token_size or cls._PARSER_TEXT_CHUNK_TOKEN_SIZE
        levels = [
            ["\n\n", "\r\n", "\n", "\r"],
            [". ", "! ", "? ", "。", "！", "？", "；", ";"],
        ]
        if not text.strip():
            return []
        if target_token_size < 1:
            raise ValueError("Invalid compiler token budget")
        if level >= len(levels):
            # A token may contain only part of a UTF-8 codepoint. Cut at the
            # next character boundary without dropping or replacing bytes.
            tokens = encoder.encode_ordinary(text)
            candidates = []
            start = 0
            while start < len(tokens):
                end = min(start + target_token_size, len(tokens))
                while True:
                    try:
                        part = encoder.decode(tokens[start:end], errors="strict")
                        break
                    except UnicodeDecodeError:
                        if end == len(tokens):
                            raise
                        end += 1
                if part.strip():
                    candidates.append(part)
                elif candidates:
                    candidates[-1] += part
                start = end
            return candidates

        splits = cls._split_slumber_level(text, levels[level])
        if len(splits) <= 1 and level < len(levels) - 1:
            return cls._slumber_candidates(text, level + 1, target_token_size)

        candidates = []
        for split in splits:
            if num_tokens_from_string(split) > target_token_size:
                candidates.extend(cls._slumber_candidates(split, level + 1, target_token_size))
            else:
                candidates.append(split)
        return candidates

    @staticmethod
    def _is_atomic_json_record(record: Row) -> bool:
        """Keep structured or position-bound Parser records intact."""
        doc_type = str(record.get("doc_type_kwd") or "").strip().lower()
        layout_type = str(record.get("layout_type") or "").strip().lower()
        text = record.get("text") or record.get("content_with_weight")
        has_markdown_table = False
        has_html_table = False
        has_fenced_code = False
        if isinstance(text, str):
            lines = text.splitlines()
            has_markdown_table = any(index + 1 < len(lines) and re.match(r"^\s*\|", lines[index]) and Compiler._is_markdown_table_separator(lines[index + 1]) for index in range(len(lines)))
            has_html_table = bool(re.search(r"<table(?:\s|>)", text, flags=re.IGNORECASE))
            has_fenced_code = bool(re.search(r"^\s*(`{3,}|~{3,})", text, flags=re.MULTILINE))
        return bool(
            doc_type in {"table", "image"}
            or record.get("img_id")
            or record.get("image")
            or layout_type in {"figure", "table"}
            or record.get("bbox")
            or record.get("position_int")
            or record.get("positions")
            or record.get("_pdf_positions")
            or record.get("toc_kwd")
            or record.get(TABLE_ROW_KEY) is not None
            or record.get("available_int", 1) != 1
            or has_markdown_table
            or has_html_table
            or has_fenced_code
        )

    @staticmethod
    def _is_markdown_table_separator(line: str) -> bool:
        cells = line.strip().strip("|").split("|")
        return len(cells) >= 1 and all(re.fullmatch(r"\s*:?-{3,}:?\s*", cell) for cell in cells)

    @classmethod
    def _split_markdown_blocks(cls, text: str) -> list[tuple[str, str | None]]:
        """Separate Markdown tables and fenced code blocks as atomic blocks."""
        lines = text.splitlines(keepends=True)
        blocks: list[tuple[str, str | None]] = []
        ordinary: list[str] = []
        index = 0

        def flush_ordinary() -> None:
            if ordinary:
                blocks.append(("".join(ordinary), None))
                ordinary.clear()

        while index < len(lines):
            fence_match = re.match(r"^\s*(`{3,}|~{3,})", lines[index])
            if fence_match:
                flush_ordinary()
                fence = fence_match.group(1)
                fence_char = fence[0]
                fence_length = len(fence)
                code = [lines[index]]
                index += 1
                while index < len(lines):
                    code.append(lines[index])
                    closing = re.match(
                        rf"^\s*{re.escape(fence_char)}{{{fence_length},}}\s*$",
                        lines[index].rstrip("\r\n"),
                    )
                    index += 1
                    if closing:
                        break
                blocks.append(("".join(code), "fenced_code"))
                continue

            if index + 1 < len(lines) and re.match(r"^\s*\|", lines[index]) and cls._is_markdown_table_separator(lines[index + 1]):
                flush_ordinary()
                table = [lines[index], lines[index + 1]]
                index += 2
                while index < len(lines) and re.match(r"^\s*\|", lines[index]):
                    table.append(lines[index])
                    index += 1
                blocks.append(("".join(table), "table"))
                continue
            ordinary.append(lines[index])
            index += 1

        flush_ordinary()
        return blocks

    @classmethod
    def _merge_small_text_chunks(cls, chunks: list[Row], target_token_size: int) -> list[Row]:
        """Merge adjacent ordinary text chunks up to the coarse target."""
        if target_token_size < cls._PARSER_MIN_COARSE_CHUNK_TOKEN_SIZE:
            return chunks

        merged = []
        pending = None
        for chunk in chunks:
            text = chunk.get("text")
            if not isinstance(text, str) or not text.strip() or cls._is_atomic_json_record(chunk):
                if pending is not None:
                    merged.append(pending)
                    pending = None
                merged.append(chunk)
                continue

            if pending is None:
                pending = dict(chunk)
                continue

            combined = f"{pending['text']}\n\n{text}"
            if (
                pending.keys() == chunk.keys() == {"text"}
                and num_tokens_from_string(pending["text"]) < cls._PARSER_MIN_COARSE_CHUNK_TOKEN_SIZE
                and num_tokens_from_string(combined) <= target_token_size
            ):
                pending["text"] = combined
            else:
                merged.append(pending)
                pending = dict(chunk)

        if pending is not None:
            merged.append(pending)
        return merged

    @classmethod
    def _normalize_upstream_chunks(cls, upstream: Row, split_json_text: bool = False, target_token_size: int | None = None) -> list[Row]:
        source = CompilerFromUpstream.selected_input(upstream)
        kind = source.output_format
        budget = target_token_size or cls._PARSER_TEXT_CHUNK_TOKEN_SIZE
        chunks: list[Row] = []
        if kind in {"chunks", "json"}:
            records = source.chunks if kind == "chunks" else source.json_result
            for record in records or []:
                chunk = deepcopy(record)
                text = chunk.get("text")
                if text is None:
                    text = chunk.get("content_with_weight")
                if text is not None and not isinstance(text, str):
                    raise ValueError("Compiler expects a string chunk body")
                chunk["text"] = text or ""
                if not text or not text.strip() or not split_json_text or cls._is_atomic_json_record(chunk):
                    chunks.append(chunk)
                else:
                    for part in cls._slumber_candidates(text, target_token_size=budget):
                        chunks.append({**deepcopy(chunk), "text": part})
        else:
            text = {"markdown": source.markdown_result, "html": source.html_result, "text": source.text_result}[kind]
            if not text or not text.strip():
                return []
            if not split_json_text:
                return [{"text": text}]
            blocks = cls._split_markdown_blocks(text) if kind == "markdown" else [(text, None)]
            for block, mark in blocks:
                if mark == "table":
                    chunks.append({"text": block, "doc_type_kwd": "table"})
                elif mark or cls._is_atomic_json_record({"text": block}):
                    chunks.append({"text": block})
                else:
                    chunks.extend({"text": part} for part in cls._slumber_candidates(block, target_token_size=budget))
        return cls._merge_small_text_chunks(chunks, budget) if split_json_text else chunks

    @staticmethod
    def _formalize_rechunked_chunks(chunks: list[Row], groups: list[Row], doc_id: str) -> list[Row]:
        by_source = {key: group for group in groups for key in group["source_chunk_ids"]}
        result: list[Row] = []
        for index, chunk in enumerate(chunks, 1):
            if not _eligible(chunk):
                result.append(chunk)
                continue
            key = f"t{index}"
            group = by_source[key]
            if key != group["source_chunk_ids"][0]:
                continue
            item = deepcopy(chunk)
            item.update(id=group["id"], doc_id=doc_id, text=group["text"])
            for field in tuple(item):
                if field.startswith("q_") and field.endswith("_vec"):
                    del item[field]
            for field in ("content_with_weight", "content_ltks", "content_sm_ltks", "vector", "questions", "summary"):
                item.pop(field, None)
            result.append(item)
        return result

    async def _invoke(self, **kwargs: Any) -> None:
        self._param.check()
        self.set_output("output_format", "chunks")
        chunks = self._normalize_upstream_chunks(kwargs)
        doc_id = self._canvas._doc_id
        self.set_output("chunks", chunks)
        if not chunks or not doc_id:
            return
        tenant = self._canvas.get_tenant_id()
        groups = self._param.compilation_template_group_ids
        templates = await thread_pool_exec(_templates, tenant, groups)
        # A second Compiler on this path must reuse the boundaries already
        # referenced by the first one's checkpointed extraction.
        already_grouped = any("pipeline_extractions" in t for t in self._canvas.compilation_templates.values())
        first = next((t for t in templates if t["kind"] not in {"tree", "wiki", "empty", "session_graph", "session_essence"} and t["config"].get("rechunk") is True), None)
        if first and not already_grouped:
            chunks = self._normalize_upstream_chunks(kwargs, True, self._PARSER_CANDIDATE_TOKEN_SIZE)
        for chunk in chunks:
            chunk["doc_id"] = doc_id
            if not already_grouped or not chunk.get("id"):
                chunk["id"] = xxhash.xxh64((chunk["text"] + str(doc_id)).encode("utf-8")).hexdigest()
        if not templates:
            self.callback(0, "No active document templates resolved from the configured groups.")
            return
        language = kwargs.get("language") or self._canvas._language
        language = language.strip() if isinstance(language, str) else ""
        options = {"max_retries": self._param.max_retries, "retry_interval": self._param.delay_after_error}
        if first and not already_grouped:
            candidates = [
                {"id": f"t{i}", "ordinal": i, "text": row["text"], "atomic": self._is_atomic_json_record(row), "table_key": row.get(TABLE_ROW_KEY)} for i, row in enumerate(chunks, 1) if _eligible(row)
            ]
            if candidates:
                document_model = await thread_pool_exec(_document_model, tenant, doc_id)
                model = first["config"].get("llm_id") or self._param.llm_id or document_model
                chat = await build_named_bundle_async(tenant, "chat", model, lang=language, **options) if model else await build_default_bundle_async(tenant, "chat", lang=language, **options)
                task_id = getattr(self._canvas, "task_id", None)
                grouped, prepared = await prepare_semantic_batches(StructureInput(first, candidates, chat, language), doc_id, lambda: bool(task_id and has_canceled(task_id)))
                chunks = self._formalize_rechunked_chunks(chunks, grouped, doc_id)
                first["pipeline_extractions"] = prepared
                self.callback(0.75, f"Grouped {len(candidates)} source passages into {len(grouped)} chunks.")
            self.set_output("chunks", chunks)
        chunk_ids = list(dict.fromkeys(chunk["id"] for chunk in chunks if _eligible(chunk)))
        if not chunk_ids:
            return
        for template in templates:
            self._canvas.compilation_templates.setdefault(
                template["id"],
                {
                    **template,
                    "pipeline_groups": groups,
                    "pipeline_template_ids": [t["id"] for t in templates],
                    "pipeline_chunk_ids": chunk_ids,
                    "pipeline_model": self._param.llm_id,
                    "pipeline_language": language,
                    "pipeline_options": options,
                },
            )
        self.callback(0.9, f"Scheduled {len(templates)} compilation templates after source indexing.")
