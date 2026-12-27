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
from core.nlp import naive_merge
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


def _compile_delimiter_pattern(delimiters):
    raw_delimiters = "".join(delimiter for delimiter in (delimiters or []) if delimiter)
    custom_delimiters = [m.group(1) for m in re.finditer(r"`([^`]+)`", raw_delimiters)]
    if not custom_delimiters:
        return ""
    return "|".join(re.escape(text) for text in sorted(set(custom_delimiters), key=len, reverse=True))


def _split_text_by_pattern(text, pattern):
    if not pattern:
        return [text or ""]

    split_texts = re.split(r"(%s)" % pattern, text or "", flags=re.DOTALL)
    chunks = []
    for i in range(0, len(split_texts), 2):
        chunk = split_texts[i]
        if not chunk:
            continue
        if i + 1 < len(split_texts):
            chunk += split_texts[i + 1]
        if chunk.strip():
            chunks.append(chunk)
    return chunks


def _merge_plain_text(payload: str, chunk_token_size: int, percent: int, mode: str) -> list[str]:
    text = RAGFlowPdfParser.remove_tag(payload.replace("\r\n", "\n").replace("\r", "\n")).strip()
    if mode != "token_size":
        return naive_merge(text, chunk_token_size, "", percent)
    if not text:
        return []
    if chunk_token_size <= 0 or num_tokens_from_string(text) <= chunk_token_size:
        return [text]

    # Keep punctuation with its sentence, line breaks with the next one.
    # Space-only paragraph separators retain the previous overlap convention.
    text = re.sub(r"\n[ \t]+\n", "\n", text)
    pieces = re.split(r"(?<=[!?。；！？])(?![!?。；！？])|(?<!\n)(?=\n)", text)
    share = (100 - percent) / 100
    threshold = chunk_token_size * share
    chunks: list[str] = []
    current = "\n"
    tokens = 0
    for piece in pieces:
        if not piece:
            continue
        if tokens > threshold:
            chunks.append(current.strip())
            current = current[int(len(current) * share) :] if percent else ""
            tokens = 0
        current += piece
        tokens += num_tokens_from_string(piece if tokens else current)
    if tail := current.strip():
        chunks.append(tail)
    return chunks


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


def _build_json_chunks(json_result: list[dict[str, Any]], delimiter_pattern: str | None, *, length: tuple[int, int] | None = None) -> list[dict[str, Any]]:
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
            text = RAGFlowPdfParser.remove_tag(text)
        preview_positions = extract_pdf_positions(item)
        img_id = item.get("img_id")
        image = item.get("image")

        if ck_type == "text":
            if length is not None:
                text_segments = _split_by_length(text, *length)
            else:
                text_segments = _split_text_by_pattern(text, delimiter_pattern) if delimiter_pattern else [text]
            for segment in text_segments:
                if not segment or (length is None and not segment.strip()):
                    continue
                chunk = {
                    "text": segment,
                    "doc_type_kwd": "text",
                    "ck_type": "text",
                    PDF_POSITIONS_KEY: deepcopy(preview_positions),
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


def _merge_text_chunks_by_token_size(chunks, chunk_token_size, overlapped_percent):
    merged = []
    prev_text_idx = -1
    threshold = chunk_token_size * (100 - overlapped_percent) / 100.0

    for chunk in chunks:
        if chunk["ck_type"] != "text":
            merged.append(deepcopy(chunk))
            prev_text_idx = -1
            continue

        current = deepcopy(chunk)
        should_start_new = prev_text_idx < 0 or merged[prev_text_idx]["tk_nums"] > threshold
        if should_start_new:
            if prev_text_idx >= 0 and overlapped_percent > 0 and merged[prev_text_idx]["text"]:
                overlapped = RAGFlowPdfParser.remove_tag(merged[prev_text_idx]["text"])
                overlap_start = int(len(overlapped) * (100 - overlapped_percent) / 100.0)
                current["text"] = overlapped[overlap_start:] + current["text"]
                current["tk_nums"] = num_tokens_from_string(current["text"])
            merged.append(current)
            prev_text_idx = len(merged) - 1
            continue

        if merged[prev_text_idx]["text"] and current["text"]:
            merged[prev_text_idx]["text"] += "\n" + current["text"]
        else:
            merged[prev_text_idx]["text"] += current["text"]
        merged[prev_text_idx][PDF_POSITIONS_KEY].extend(current.get(PDF_POSITIONS_KEY) or [])
        merged[prev_text_idx]["tk_nums"] += current["tk_nums"]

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
        if chunk.get("img_id"):
            doc["img_id"] = chunk["img_id"]
        if chunk.get("image") is not None:
            doc["image"] = chunk["image"]
        docs.append(finalize_pdf_chunk(doc))

    return docs


def _split_chunk_docs_by_children(chunks, pattern):
    if not pattern:
        return chunks

    docs = []
    for chunk in chunks:
        if chunk.get("doc_type_kwd", "text") != "text":
            docs.append(chunk)
            continue

        split_texts = _split_text_by_pattern(chunk.get("text", ""), pattern)
        mom = chunk.get("text", "")
        for text in split_texts:
            if not text.strip():
                continue
            child = deepcopy(chunk)
            child["mom"] = mom
            child["text"] = text
            docs.append(child)

    return docs


class TokenChunker(ProcessBase):
    component_name = "TokenChunker"

    async def _invoke(self, **kwargs: Any) -> None:
        try:
            from_upstream = TokenChunkerFromUpstream.model_validate(kwargs)
        except Exception as e:
            self.set_output("_ERROR", f"Input error: {e!s}")
            return

        length = (self._param.chunk_size, self._param.overlap) if self._param.delimiter_mode == "length" else None
        delimiter_pattern = _compile_delimiter_pattern(self._param.delimiters)
        custom_pattern = "|".join(re.escape(t) for t in sorted(set(self._param.children_delimiters), key=len, reverse=True))

        self.set_output("output_format", "chunks")
        self.callback(random.randint(1, 5) / 100.0, "Start to split into chunks.")
        overlapped_percent = normalize_overlapped_percent(self._param.overlapped_percent)
        if from_upstream.output_format in ["markdown", "text", "html"]:
            payload = getattr(from_upstream, f"{from_upstream.output_format}_result") or ""
            if self._param.delimiter_mode == "one":
                self.set_output("chunks", [{"text": payload}] if payload.strip() else [])
                self.callback(1, "Done.")
                return
            if length is not None:
                cks = _split_by_length(payload, *length)
            elif delimiter_pattern:
                cks = _split_text_by_pattern(payload, delimiter_pattern)
            else:
                cks = _merge_plain_text(payload, self._param.chunk_token_size, overlapped_percent, self._param.delimiter_mode)
            if custom_pattern:
                docs = []
                for c in cks:
                    if not c.strip():
                        continue
                    for text in _split_text_by_pattern(c, custom_pattern):
                        if not text.strip():
                            continue
                        docs.append({"text": text, "mom": c})
            elif length is not None or delimiter_pattern:
                # Explicit boundaries preserve the text on either side, including newlines.
                docs = [{"text": c} for c in cks]
            else:
                docs = [{"text": c.strip()} for c in cks if c.strip()]
            self.set_output("chunks", _filter_chunks(docs, self._param.drop_empty, self._param.drop_duplicates))

            self.callback(1, "Done.")
            return

        # A title splitter also forwards parser JSON. Its declared output wins,
        # even if it deliberately emitted no chunks.
        json_result = (from_upstream.chunks if from_upstream.output_format == "chunks" else from_upstream.json_result) or []
        if self._param.delimiter_mode == "one":
            sections = []
            for item in json_result:
                text = item.get("text")
                if not isinstance(text, str):
                    text = item.get("content_with_weight")
                if isinstance(text, str) and text.strip():
                    sections.append(text)
            merged_text = "\n".join(sections)
            self.set_output("chunks", [{"text": merged_text}] if merged_text.strip() else [])
            self.callback(1, "Done.")
            return
        chunks = _build_json_chunks(json_result, delimiter_pattern, length=length)
        _attach_context_to_media_chunks(chunks, self._param.table_context_size, self._param.image_context_size)
        if length is None and not delimiter_pattern:
            chunks = _merge_text_chunks_by_token_size(chunks, self._param.chunk_token_size, overlapped_percent)

        if custom_pattern:
            chunks = _split_chunk_docs_by_children(chunks, custom_pattern)

        await restore_pdf_text_previews(chunks, from_upstream, self._canvas)
        self.set_output("chunks", _filter_chunks(_finalize_json_chunks(chunks, keep_whitespace=length is not None), self._param.drop_empty, self._param.drop_duplicates))
        self.callback(1, "Done.")
