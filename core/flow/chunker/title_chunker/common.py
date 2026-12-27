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

import logging
import random
import re
import sys
from abc import ABC, abstractmethod
from collections import Counter
from copy import deepcopy
from typing import Any

from core.flow.base import ProcessBase, ProcessParamBase
from core.flow.parser.pdf_chunk_metadata import (
    PDF_POSITIONS_KEY,
    extract_pdf_positions,
    finalize_pdf_chunk,
    merge_pdf_positions,
    restore_pdf_text_previews,
)
from core.nlp import BULLET_PATTERN, not_bullet, not_title
from deepdoc.parser.pdf_parser import RAGFlowPdfParser
from deepdoc.parser.utils import extract_pdf_outlines

_logger = logging.getLogger(__name__)
BODY_LEVEL = sys.maxsize - 1


class TitleChunkerParam(ProcessParamBase):
    def __init__(self):
        super().__init__()
        self.method = "hierarchy"
        self.levels = []
        self.hierarchy = None
        self.include_heading_content = False
        self.root_chunk_as_heading = False

    def check(self):
        if self.method in {"hierarchy", "group"}:
            self.check_empty(self.levels, "Hierarchical setups.")
        if self.method == "hierarchy":
            self.check_empty(self.hierarchy, "Hierarchy number.")

    def get_input_form(self) -> dict[str, dict]:
        return {}


def _is_colon_title(text: str) -> bool:
    if not text.endswith((":", "：")):
        return False
    last = max(text.rfind(mark) for mark in "。？！!?;；.")
    return last >= 0 and len(text[last + 1 : -1].strip()) >= 32


class BaseTitleChunker(ABC):
    start_message = "Start to chunk by title."

    def __init__(self, process: ProcessBase, from_upstream):
        self.process = process
        self.param = process._param
        self.from_upstream = from_upstream

    async def invoke(self) -> None:
        self.process.set_output("output_format", "chunks")
        self.process.callback(random.randint(1, 5) / 100.0, self.start_message)
        line_records = self.extract_line_records()
        resolved = self.resolve_levels(line_records)
        chunks = self.build_chunks(line_records, resolved)
        await self.set_chunks(chunks)
        self.process.callback(1, "Done.")
        if _logger.isEnabledFor(logging.DEBUG):
            levels = resolved["levels"]
            headings = Counter(level for level in levels if level < BODY_LEVEL)
            _logger.debug(
                "chunker stage variant=%s records=%d body_level=%d heading_levels=%s chunks=%d plain_text=%s",
                self.param.method,
                len(line_records),
                len(levels) - sum(headings.values()),
                dict(headings),
                len(chunks),
                self.from_upstream.output_format in ("markdown", "text", "html"),
            )

    def extract_line_records(self) -> list[dict[str, Any]]:
        output_format = self.from_upstream.output_format
        if output_format in {"markdown", "text", "html"}:
            payload = getattr(self.from_upstream, f"{output_format}_result") or ""
            lines = payload.split("\n")
            # Markdown/HTML indentation and trailing spaces carry formatting.
            if output_format == "text":
                lines = [line.strip() for line in lines]
            return [{"text": line, "doc_type_kwd": "text", "img_id": None, "layout": "", PDF_POSITIONS_KEY: []} for line in lines if line.strip()]

        items = self.from_upstream.chunks if output_format == "chunks" else self.from_upstream.json_result
        return [
            {
                "text": str(item.get("text") or ""),
                "doc_type_kwd": str(item.get("doc_type_kwd") or "text"),
                "img_id": item.get("img_id"),
                "image": item.get("image"),
                "layout": "{} {} {}".format(item.get("layout", ""), item.get("layout_type", ""), item.get("layoutno", "")).strip(),
                "ck_type": item.get("ck_type"),
                PDF_POSITIONS_KEY: extract_pdf_positions(item),
            }
            for item in items or []
        ]

    def extract_outlines(self):
        file = self.from_upstream.file or {}
        outlines = file.get("outlines")
        if isinstance(outlines, list):
            return outlines
        source = file.get("blob") or file.get("binary") or file.get("path") or file.get("name")
        if not source:
            return []
        return extract_pdf_outlines(source)

    @staticmethod
    def match_regex_level(text, level_group):
        stripped = text.strip()
        for level, pattern in enumerate(level_group, start=1):
            if re.match(pattern, stripped) and not not_bullet(stripped):
                return level
        return None

    @staticmethod
    def select_level_group(lines, raw_levels):
        if not raw_levels:
            return []

        hits = [0] * len(raw_levels)
        for i, group in enumerate(raw_levels):
            for sec in lines:
                sec = sec.strip()
                if not sec:
                    continue
                for pattern in group:
                    if re.match(pattern, sec) and not not_bullet(sec):
                        hits[i] += 1
                        break

        maximum = 0
        selected = -1
        for i, hit in enumerate(hits):
            if hit <= maximum:
                continue
            selected = i
            maximum = hit

        if selected < 0:
            return []
        return [pattern for pattern in raw_levels[selected] if pattern]

    @staticmethod
    def match_layout_level(text, layout, fallback_level):
        if re.search(r"(section|title|head)", layout, re.I) and not not_title(text.split("@")[0].strip()):
            return fallback_level
        return BODY_LEVEL

    @staticmethod
    def _outline_similarity(left, right):
        left_pairs = {left[i] + left[i + 1] for i in range(len(left) - 1)}
        right_pairs = {right[i] + right[i + 1] for i in range(min(len(left), len(right) - 1))}
        return len(left_pairs & right_pairs) / max(len(left_pairs), len(right_pairs), 1)

    def resolve_outline_levels(self, line_records):
        outlines = self.extract_outlines()
        if not line_records or len(outlines) / len(line_records) <= 0.03:
            return None

        max_level = max(level for _, level, *_ in outlines) + 1
        levels = []
        for record in line_records:
            if record["doc_type_kwd"] != "text":
                levels.append(BODY_LEVEL)
                continue
            text = record["text"]
            for outline in outlines:
                outline_text, level = outline[0], outline[1]
                if self._outline_similarity(outline_text, text) > 0.8:
                    levels.append(level + 1)
                    break
            else:
                levels.append(BODY_LEVEL)

        return {
            "levels": levels,
            "most_level": max(1, max_level - 1),
            "source": "outline",
        }

    def resolve_frequency_levels(self, line_records: list[dict[str, Any]]) -> dict[str, Any]:
        level_group = self.select_level_group(
            [record["text"] for record in line_records],
            self.param.levels,
        )
        fallback_level = len(level_group) + 1
        levels = []
        for record in line_records:
            if record["doc_type_kwd"] != "text":
                levels.append(BODY_LEVEL)
                continue
            text = record["text"].partition("@")[0].strip()
            if len(text) <= 1 or re.fullmatch(r"[0-9]+", text):
                levels.append(BODY_LEVEL)
                continue
            level = self.match_regex_level(record["text"], level_group)
            if level is not None:
                levels.append(level)
                continue
            if record.get("ck_type") == "heading" or _is_colon_title(text):
                levels.append(fallback_level)
                continue
            levels.append(
                self.match_layout_level(
                    record["text"],
                    record["layout"],
                    fallback_level,
                )
            )

        if not level_group or all(level == BODY_LEVEL for level in levels):
            # Numbered headings only. Markdown is controlled by the user's
            # levels. The first matching family wins a tie, as in core.nlp.
            numbered = self.select_level_group(
                [record["text"] for record in line_records if record["doc_type_kwd"] == "text"],
                BULLET_PATTERN[:4],
            )
            if numbered:
                for i, record in enumerate(line_records):
                    if levels[i] == BODY_LEVEL and record["doc_type_kwd"] == "text":
                        levels[i] = self.match_regex_level(record["text"], numbered) or BODY_LEVEL

        most_level = None
        for level, _ in Counter(levels).most_common():
            if level < BODY_LEVEL:
                most_level = level
                break

        return {
            "levels": levels,
            "most_level": most_level,
            "source": "frequency",
        }

    def resolve_title_levels(self, line_records):
        return self.resolve_outline_levels(line_records) or self.resolve_frequency_levels(line_records)

    def build_chunks_from_record_groups(self, record_groups: list[list[dict[str, Any]]]) -> list[dict[str, Any]]:
        _logger.debug("chunker stage variant=%s groups=%d", self.param.method, len(record_groups))
        if self.from_upstream.output_format in ["markdown", "text", "html"]:
            return [{"text": "".join(record["text"] + "\n" for record in records)} for records in record_groups if records]

        chunks = []
        for records in record_groups:
            if not records:
                continue

            if records[0]["doc_type_kwd"] == "text":
                chunk = {
                    "text": RAGFlowPdfParser.remove_tag("".join(record["text"] + "\n" for record in records)),
                    "doc_type_kwd": "text",
                    PDF_POSITIONS_KEY: merge_pdf_positions(records),
                }
                for record in records:
                    if record.get("img_id"):
                        chunk["img_id"] = record["img_id"]
                        break
                for record in records:
                    if record.get("image") is not None:
                        chunk["image"] = record["image"]
                        break
            else:
                chunk = {
                    "text": records[0]["text"],
                    "doc_type_kwd": records[0]["doc_type_kwd"],
                    "img_id": records[0]["img_id"],
                    PDF_POSITIONS_KEY: records[0][PDF_POSITIONS_KEY],
                }
                if records[0].get("image") is not None:
                    chunk["image"] = records[0]["image"]

            chunks.append(chunk)

        if self.param.root_chunk_as_heading and len(chunks) > 1:
            root_text = chunks[0].get("text", "")
            for chunk in chunks[1:]:
                chunk["text"] = f"{root_text}\n{chunk.get('text', '')}"
            return chunks[1:]

        return chunks

    async def set_chunks(self, chunks):
        if self.from_upstream.output_format in ["markdown", "text", "html"]:
            self.process.set_output("chunks", chunks)
            return

        await restore_pdf_text_previews(chunks, self.from_upstream, self.process._canvas)
        self.process.set_output("chunks", [finalize_pdf_chunk(deepcopy(chunk)) for chunk in chunks])

    @abstractmethod
    def resolve_levels(self, line_records):
        raise NotImplementedError()

    @abstractmethod
    def build_chunks(self, line_records, resolved):
        raise NotImplementedError()


def resolve_target_level(levels, hierarchy):
    title_levels = sorted({level for level in levels if 0 < level < BODY_LEVEL})
    if not title_levels:
        return None

    hierarchy_num = max(int(hierarchy), 1)
    return title_levels[min(hierarchy_num, len(title_levels)) - 1]
