"""Chunkers used by the saved ingestion templates."""

import re
from collections.abc import Iterator
from typing import Any

from bs4 import BeautifulSoup
from markdown import markdown

from core.flow.base import ProcessBase, ProcessParamBase
from core.flow.chunker.schema import TokenChunkerFromUpstream
from core.nlp.delim import join_paragraphs

_Row = dict[str, Any]


def _text(item: _Row) -> str:
    return str(item.get("text") or item.get("content_with_weight") or item.get("content") or "")


def tag_rows(text: str) -> Iterator[tuple[str, str]]:
    """Share complete quoted records with file-backed extractor labels."""
    for _, content, labels in _tag_records(text):
        yield content, labels


def _tag_records(text: str) -> Iterator[tuple[int, str, str]]:
    from core.app.qa import qa_csv_rows, tag_csv_delimiter

    lines = text.splitlines()
    delimiter = tag_csv_delimiter(lines)
    prefix: list[str] = []
    start = -1
    for index, parts, raw in qa_csv_rows(lines, delimiter=delimiter):
        if len(parts) != 2:
            if raw.strip():
                if not prefix:
                    start = index
                prefix.append(raw)
            continue
        # Plain tabs allow a question to start on an earlier physical line.
        # CSV coordinates describe the complete, possibly quoted record.
        source = start if prefix and delimiter == "\t" else index
        yield source, "\n".join([*prefix, parts[0]]).strip(), parts[1]
        prefix.clear()


def _pairs(text: str, *, tags: bool) -> Iterator[tuple[int, str, str]]:
    from core.app.qa import qa_csv_rows

    if tags:
        yield from _tag_records(text)
        return

    start = -1
    question = ""
    answer: list[str] = []
    for index, parts, raw in qa_csv_rows(text.splitlines()):
        if len(parts) != 2:
            if question and raw.strip():
                answer.append(raw)
            continue
        if question:
            yield start, question, "\n".join(answer).strip()
        start, question, answer = index, parts[0].strip(), [parts[1]]
    if question:
        yield start, question, "\n".join(answer).strip()


def _markdown_pairs(text: str) -> Iterator[tuple[int, str, str]]:
    path: list[tuple[int, str]] = []
    answer: list[str] = []
    fenced = False
    start = -1
    for index, line in enumerate(text.splitlines()):
        if line.strip().startswith("```"):
            fenced = not fenced
        heading = None if fenced else re.match(r"^(#{1,6})(?!#)[ \t]*(\S.*)", line.rstrip())
        if not heading:
            answer.append(line)
            continue
        if path and (content := "\n".join(answer).strip()):
            yield start, "\n".join(title for _, title in path), content
        answer.clear()
        start = index
        depth = len(heading[1])
        while path and path[-1][0] >= depth:
            path.pop()
        path.append((depth, heading[2]))
    if path and (content := "\n".join(answer).strip()):
        yield start, "\n".join(title for _, title in path), content


def _records(data: TokenChunkerFromUpstream, *, tags: bool) -> Iterator[tuple[int, str, str, _Row]]:
    if data.output_format == "html":
        for index, row in enumerate(BeautifulSoup(data.html_result or "", "html.parser").find_all("tr")):
            fields = [s for cell in row.find_all(["td", "th"]) if (s := cell.get_text().strip())]
            if len(fields) >= 2:
                yield index, fields[0], fields[1], {}
    elif data.output_format == "markdown" and not tags:
        for index, q, a in _markdown_pairs(data.markdown_result or ""):
            yield index, q, a, {}
    elif data.output_format in ("text", "markdown"):
        for index, q, a in _pairs(data.markdown_result or data.text_result or "", tags=tags):
            yield index, q, a, {}
    else:
        for item in data.json_result or data.chunks or []:
            for index, q, a in _pairs(_text(item), tags=tags):
                yield index, q, a, item


class _BuiltinParam(ProcessParamBase):
    def check(self) -> None:
        # The file format and parser settings belong to the preceding Parser.
        return None


class OneChunkerParam(_BuiltinParam):
    pass


class PresentationChunkerParam(_BuiltinParam):
    pass


class TableChunkerParam(_BuiltinParam):
    pass


class QAChunkerParam(_BuiltinParam):
    def __init__(self) -> None:
        super().__init__()
        self.lang = ""


class TagChunkerParam(_BuiltinParam):
    pass


class _Builtin(ProcessBase):
    async def _invoke(self, **kwargs: Any) -> None:
        data = TokenChunkerFromUpstream.model_validate(kwargs)
        self.set_output("output_format", "chunks")
        self.set_output("chunks", self.split(data))

    def split(self, data: TokenChunkerFromUpstream) -> list[_Row]:
        raise NotImplementedError


class OneChunker(_Builtin):
    component_name = "OneChunker"

    def split(self, data: TokenChunkerFromUpstream) -> list[_Row]:
        rows = data.json_result or data.chunks or []
        flat = data.output_format in {"text", "markdown", "html"}
        body = getattr(data, f"{data.output_format}_result") or "" if flat else join_paragraphs(map(_text, rows))
        image = None if flat else next((row["image"] for row in rows if row.get("image")), None)
        if not body.strip() and not image:
            return []
        kind = "text"
        if not flat and len(rows) == 1:
            kind = rows[0].get("doc_type_kwd") or rows[0].get("ck_type") or rows[0].get("type") or "text"
        chunk = {"text": body, "ck_type": kind, "doc_type_kwd": kind, **({"image": image} if image else {})}
        if not flat and len(rows) == 1:
            for field in ("positions", "_pdf_positions"):
                if rows[0].get(field) is not None:
                    chunk[field] = rows[0][field]
        return [chunk]


class PresentationChunker(_Builtin):
    component_name = "PresentationChunker"

    def split(self, data: TokenChunkerFromUpstream) -> list[_Row]:
        return data.json_result or data.chunks or []


class TableChunker(OneChunker):
    component_name = "TableChunker"

    def split(self, data: TokenChunkerFromUpstream) -> list[_Row]:
        if data.output_format in {"text", "markdown", "html"}:
            return super().split(data)
        return data.json_result or data.chunks or []


class QAChunker(_Builtin):
    component_name = "QAChunker"

    def split(self, data: TokenChunkerFromUpstream) -> list[_Row]:
        from core.app.qa import beAdoc, rmPrefix

        lang = (self._param.lang or "").strip()
        english = lang.casefold() == "english"
        language = lang or getattr(self._canvas, "_language", None)
        rows = []
        for index, question, answer, source in _records(data, tags=False):
            if not question:
                continue
            if data.output_format == "markdown":
                answer = markdown(rmPrefix(answer), extensions=["tables", "fenced_code"])
            row = beAdoc({"doc_type_kwd": "text"}, question, answer, english, row_num=index, language=language)
            for field in ("image", "_pdf_positions", "positions"):
                if source.get(field) is not None:
                    row[field] = source[field]
            rows.append(row)
        return rows


class TagChunker(_Builtin):
    component_name = "TagChunker"

    def split(self, data: TokenChunkerFromUpstream) -> list[_Row]:
        from core.app.tag import beAdoc

        return [beAdoc({"doc_type_kwd": "text"}, q, a, True, row_num=index, language=getattr(self._canvas, "_language", None)) for index, q, a, _ in _records(data, tags=True) if q]
