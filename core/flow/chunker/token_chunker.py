#
#  Copyright 2025 The InfiniFlow Authors. All Rights Reserved.
#
#  Licensed under the Apache License, Version 2.0 (the "License");
#  you may not use this file except in compliance with the License.
#  You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
#  Unless required by applicable law or agreed to in writing, software
#  distributed under the License is distributed on an "AS IS" BASIS,
#  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#  See the License for the specific language governing permissions and
#  limitations under the License.

import random
import re
from copy import deepcopy
from typing import Any

from common.float_utils import normalize_overlapped_percent
from common.token_utils import num_tokens_from_string
from core.flow.base import ProcessBase, ProcessParamBase
from core.flow.chunker.schema import TokenChunkerFromUpstream
from core.flow.parser.pdf_chunk_metadata import (
    PDF_POSITIONS_KEY,
    extract_pdf_positions,
    finalize_pdf_chunk,
    restore_pdf_text_previews,
)
from core.nlp import TextSpan, merge_paragraphs, split_records
from core.nlp.delim import DelimiterPattern, compile_delimiter_pattern, join_paragraphs, normalize_text_newlines
from deepdoc.parser.pdf_parser import RAGFlowPdfParser


class TokenChunkerParam(ProcessParamBase):
    def __init__(self) -> None:
        super().__init__()
        self.delimiter_mode = "token_size"
        self.chunk_token_size = 512
        self.chunk_size = 256
        self.overlap = 0
        self.drop_empty = False
        self.drop_duplicates = False
        self.delimiters = ["\n"]
        self.overlapped_percent = 0
        self.children_delimiters = []
        self.table_context_size = 0
        self.image_context_size = 0

    def update(self, conf: dict[str, Any], allow_redundant: bool = False) -> "TokenChunkerParam":
        if "overlapped_percent" in conf:
            conf = {**conf, "overlapped_percent": normalize_overlapped_percent(conf["overlapped_percent"])}
        return super().update(conf, allow_redundant)

    def check(self) -> None:
        self.check_valid_value(self.delimiter_mode, "Delimiter mode abnormal.", ["token_size", "delimiter", "one", "length"])
        if type(self.chunk_size) is not int or type(self.overlap) is not int:
            raise ValueError("chunk_size and overlap must be integers")
        if type(self.drop_empty) is not bool or type(self.drop_duplicates) is not bool:
            raise ValueError("drop_empty and drop_duplicates must be booleans")
        if self.delimiters is None:
            self.delimiters = []
        elif isinstance(self.delimiters, str):
            self.delimiters = [self.delimiters]
        else:
            self.delimiters = [d for d in self.delimiters if isinstance(d, str)]
        self.delimiters = [d for d in self.delimiters if d]

        if self.children_delimiters is None:
            self.children_delimiters = []
        elif isinstance(self.children_delimiters, str):
            self.children_delimiters = [self.children_delimiters]
        else:
            self.children_delimiters = [d for d in self.children_delimiters if isinstance(d, str)]
        self.children_delimiters = [d for d in self.children_delimiters if d]

        self.check_positive_integer(self.chunk_token_size, "Chunk token size.")
        self.check_nonnegative_number(self.overlapped_percent, "Overlapped percentage.")
        if not 0 <= self.overlapped_percent <= 90:
            raise ValueError("Overlapped percentage must be in [0, 90]")
        self.check_nonnegative_number(self.table_context_size, "Table context size.")
        self.check_nonnegative_number(self.image_context_size, "Image context size.")

    def get_input_form(self) -> dict[str, dict]:
        return {}


def _split_by_length(text: str, chunk_size: int, overlap: int) -> list[str]:
    size = chunk_size if chunk_size > 0 else 256
    step = size - min(max(overlap, 0), size - 1)
    windows = []
    for start in range(0, len(text), step):
        windows.append(text[start : start + size])
        if start + size >= len(text):
            break
    return windows


def _filter_chunks(docs: list[dict[str, Any]], drop_empty: bool, drop_duplicates: bool) -> list[dict[str, Any]]:
    if not drop_empty and not drop_duplicates:
        return docs
    seen: set[str] = set()
    kept = []
    for doc in docs:
        # Equal captions do not imply that two source figures or tables are identical.
        if doc.get("doc_type_kwd", "text") == "text":
            text = doc["text"]
            if (drop_empty and not text.strip()) or text in seen:
                continue
            if drop_duplicates:
                seen.add(text)
        kept.append(doc)
    return kept


def _build_json_chunks(json_result: list[dict[str, Any]], *, keep_whitespace: bool, length: tuple[int, int] | None = None) -> list[dict[str, Any]]:
    chunks = []
    for item in json_result:
        doc_type = str(item.get("doc_type_kwd") or "").strip().lower()
        if doc_type == "table":
            ck_type = "table"
        elif doc_type == "image":
            ck_type = "image"
        else:
            ck_type = "text"

        text = item.get("text")
        if not isinstance(text, str):
            text = item.get("content_with_weight")
        if not isinstance(text, str):
            text = ""

        if length is None:
            text = normalize_text_newlines(RAGFlowPdfParser.remove_tag(text))
        preview_positions = extract_pdf_positions(item)
        img_id = item.get("img_id")
        image = item.get("image")

        if ck_type == "text":
            if length is not None:
                text_segments = [(segment, preview_positions) for segment in _split_by_length(text, *length)]
            else:
                text_segments = [(text, preview_positions)]
            for segment, positions in text_segments:
                if not segment or (not keep_whitespace and not segment.strip()):
                    continue
                chunk = {
                    "text": segment,
                    "doc_type_kwd": "text",
                    "ck_type": "text",
                    PDF_POSITIONS_KEY: deepcopy(positions),
                    "tk_nums": num_tokens_from_string(segment),
                }

                if img_id:
                    chunk["img_id"] = img_id
                if image is not None:
                    chunk["image"] = image
                chunks.append(chunk)
            continue

        chunk = {
            "text": text or "",
            "doc_type_kwd": ck_type,
            "ck_type": ck_type,
            "img_id": img_id,
            PDF_POSITIONS_KEY: deepcopy(preview_positions),
            "tk_nums": num_tokens_from_string(text or ""),
            "context_above": "",
            "context_below": "",
        }
        if image is not None:
            chunk["image"] = image
        chunks.append(chunk)

    return chunks


def _take_sentences(text, need_tokens, from_end=False):
    split_pat = r"([。!?？；！\n]|\. )"
    texts = re.split(split_pat, text or "", flags=re.DOTALL)
    sentences = []
    for i in range(0, len(texts), 2):
        sentences.append(texts[i] + (texts[i + 1] if i + 1 < len(texts) else ""))
    iterator = reversed(sentences) if from_end else sentences
    collected = ""
    for sentence in iterator:
        collected = sentence + collected if from_end else collected + sentence
        if num_tokens_from_string(collected) >= need_tokens:
            break
    return collected


def _attach_context_to_media_chunks(chunks, table_context_size, image_context_size):
    for i, chunk in enumerate(chunks):
        if chunk["ck_type"] not in {"table", "image"}:
            continue

        context_size = image_context_size if chunk["ck_type"] == "image" else table_context_size
        if context_size <= 0:
            continue

        remain_above = context_size
        remain_below = context_size
        parts_above = []
        parts_below = []

        prev = i - 1
        while prev >= 0 and remain_above > 0:
            prev_chunk = chunks[prev]
            if prev_chunk["ck_type"] == "text":
                if prev_chunk["tk_nums"] >= remain_above:
                    parts_above.insert(0, _take_sentences(prev_chunk["text"], remain_above, from_end=True))
                    remain_above = 0
                    break
                parts_above.insert(0, prev_chunk["text"])
                remain_above -= prev_chunk["tk_nums"]
            prev -= 1

        after = i + 1
        while after < len(chunks) and remain_below > 0:
            after_chunk = chunks[after]
            if after_chunk["ck_type"] == "text":
                if after_chunk["tk_nums"] >= remain_below:
                    parts_below.append(_take_sentences(after_chunk["text"], remain_below))
                    remain_below = 0
                    break
                parts_below.append(after_chunk["text"])
                remain_below -= after_chunk["tk_nums"]
            after += 1

        chunk["context_above"] = "".join(parts_above)
        chunk["context_below"] = "".join(parts_below)


def _merge_text_chunks(chunks: list[dict[str, Any]], chunk_token_size: int, overlapped_percent: int, pattern: DelimiterPattern | None = None, *, records: bool = False) -> list[dict[str, Any]]:
    merged: list[dict[str, Any]] = []
    pending: list[dict[str, Any]] = []

    def flush() -> None:
        texts = [normalize_text_newlines(RAGFlowPdfParser.remove_tag(ck["text"])) for ck in pending]
        pieces = split_records(texts, pattern) if records and pattern else merge_paragraphs(texts, chunk_token_size, pattern, overlapped_percent)
        for body, spans in pieces:
            current = deepcopy(pending[spans[0].source])
            current["text"] = body
            current["tk_nums"] = num_tokens_from_string(body)
            positions: list[Any] = []
            for span in spans:
                source = pending[span.source]
                for pos in span.positions(source.get(PDF_POSITIONS_KEY) or [], len(texts[span.source])):
                    if not positions or positions[-1] != pos:
                        positions.append(deepcopy(pos))
            current[PDF_POSITIONS_KEY] = positions
            merged.append(current)
        pending.clear()

    for chunk in chunks:
        if chunk["ck_type"] != "text":
            flush()
            merged.append(deepcopy(chunk))
        elif chunk.get("img_id") or chunk.get("image") is not None:
            flush()
            pending.append(chunk)
            flush()
        else:
            pending.append(chunk)
    flush()
    return merged


def _finalize_json_chunks(chunks: list[dict[str, Any]], *, keep_whitespace: bool = False) -> list[dict[str, Any]]:
    docs = []
    for chunk in chunks:
        text = (chunk.get("context_above") or "") + (chunk.get("text") or "") + (chunk.get("context_below") or "")
        if not text or (not keep_whitespace and not text.strip()):
            continue

        doc = {
            "text": text,
            "doc_type_kwd": chunk.get("doc_type_kwd", "text"),
        }
        if chunk.get(PDF_POSITIONS_KEY):
            doc[PDF_POSITIONS_KEY] = deepcopy(chunk[PDF_POSITIONS_KEY])
        if chunk.get("mom"):
            doc["mom"] = chunk["mom"]
            doc["tk_nums"] = num_tokens_from_string(text)
        if chunk.get("img_id"):
            doc["img_id"] = chunk["img_id"]
        if chunk.get("image") is not None:
            doc["image"] = chunk["image"]
        docs.append(finalize_pdf_chunk(doc))

    return docs


def _split_chunk_docs_by_children(chunks: list[dict[str, Any]], pattern: DelimiterPattern) -> list[dict[str, Any]]:
    docs = []
    for chunk in chunks:
        if chunk.get("doc_type_kwd", "text") != "text":
            docs.append(chunk)
            continue
        mom = chunk["text"]
        for start, end in pattern.spans(mom):
            child = deepcopy(chunk)
            child["mom"] = mom
            child["text"] = mom[start:end]
            child["tk_nums"] = num_tokens_from_string(child["text"])
            if positions := chunk.get(PDF_POSITIONS_KEY):
                child[PDF_POSITIONS_KEY] = deepcopy(TextSpan(0, start, end).positions(positions, len(mom)))
            docs.append(child)
    return docs


def _split_patterns(mode: str, delimiters: list[str]) -> tuple[DelimiterPattern | None, DelimiterPattern | None]:
    configured = compile_delimiter_pattern(delimiters)
    records = configured if configured and (configured.wrapped or mode == "delimiter") else None
    return records, configured or compile_delimiter_pattern("\n!?。；！？")


def split_text_payload(payload: str, budget: int, percent: int, mode: str, delimiters: list[str], children: list[str], length: tuple[int, int] | None) -> list[dict[str, Any]]:
    if mode == "one":
        return [{"text": payload}] if payload.strip() else []
    records, sentences = _split_patterns(mode, delimiters)
    if length is not None:
        parts = _split_by_length(payload, *length)
    else:
        text = normalize_text_newlines(RAGFlowPdfParser.remove_tag(payload))
        if records:
            parts = [text[start:end] for start, end in records.spans(text)]
        else:
            parts = [body for body, _ in merge_paragraphs([text], budget, sentences, percent)]
    docs: list[dict[str, Any]] = [{"text": part} for part in parts if length is not None or part.strip()]
    if pattern := compile_delimiter_pattern(children):
        return _split_chunk_docs_by_children(docs, pattern)
    return docs


def split_json_payload(
    rows: list[dict[str, Any]],
    budget: int,
    percent: int,
    mode: str,
    delimiters: list[str],
    children: list[str],
    length: tuple[int, int] | None,
    table_context: int,
    image_context: int,
    *,
    chapters: bool = False,
) -> list[dict[str, Any]]:
    if mode == "one":
        parts = [row.get("text") if isinstance(row.get("text"), str) else row.get("content_with_weight") for row in rows]
        sources = [text for text in parts if isinstance(text, str) and text.strip()]
        body = "\n".join(sources) if chapters else join_paragraphs(sources)
        return [{"text": body}] if body else []
    records, sentences = _split_patterns(mode, delimiters)
    chunks = _build_json_chunks(rows, keep_whitespace=length is not None or records is not None, length=length)
    if length is None:
        # Raw parser rows can share a record. Explicit upstream chapters cannot.
        if records is None:
            _attach_context_to_media_chunks(chunks, table_context, image_context)
        groups = [[chunk] for chunk in chunks] if chapters else [chunks]
        chunks = [row for group in groups for row in _merge_text_chunks(group, budget, percent, sentences, records=records is not None)]
    if length is not None or records is not None:
        _attach_context_to_media_chunks(chunks, table_context, image_context)
    if pattern := compile_delimiter_pattern(children):
        chunks = _split_chunk_docs_by_children(chunks, pattern)
    return chunks


class TokenChunker(ProcessBase):
    component_name = "TokenChunker"

    async def _invoke(self, **kwargs: Any) -> None:
        try:
            from_upstream = TokenChunkerFromUpstream.model_validate(kwargs)
        except Exception as e:
            self.set_output("_ERROR", f"Input error: {e!s}")
            return

        param = self._param
        mode = param.delimiter_mode
        length = (param.chunk_size, param.overlap) if mode == "length" else None
        percent = normalize_overlapped_percent(param.overlapped_percent)
        self.set_output("output_format", "chunks")
        self.callback(random.randint(1, 5) / 100.0, "Start to split into chunks.")
        if from_upstream.output_format in ["markdown", "text", "html"]:
            payload = getattr(from_upstream, f"{from_upstream.output_format}_result") or ""
            docs = split_text_payload(payload, param.chunk_token_size, percent, mode, param.delimiters, param.children_delimiters, length)
        else:
            chapters = from_upstream.output_format == "chunks"
            rows = (from_upstream.chunks if chapters else from_upstream.json_result) or []
            docs = split_json_payload(
                rows, param.chunk_token_size, percent, mode, param.delimiters, param.children_delimiters, length, param.table_context_size, param.image_context_size, chapters=chapters
            )
            if mode != "one":
                await restore_pdf_text_previews(docs, from_upstream, self._canvas)
                docs = _finalize_json_chunks(docs, keep_whitespace=length is not None)
        self.set_output("chunks", _filter_chunks(docs, param.drop_empty, param.drop_duplicates))
        self.callback(1, "Done.")
