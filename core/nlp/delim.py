"""Literal delimiters used by document fields and by independent canvas items."""

import re
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass

_WRAPPED = re.compile(r"`([^`]+)`")


def normalize_text_newlines(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def join_paragraphs(texts: Iterable[str]) -> str:
    """Keep existing parser line endings and separate independent paragraphs."""
    parts: list[str] = []
    for text in texts:
        if not text:
            continue
        if parts and not parts[-1].endswith("\n") and not text.startswith("\n"):
            parts.append("\n")
        parts.append(text)
    return "".join(parts)


def parse_delimiter_field(value: str) -> list[str]:
    """Keep the backticks until splitting. Bare field characters stand alone."""
    value = normalize_text_newlines(value)
    parts: list[str] = []
    start = 0
    for match in _WRAPPED.finditer(value):
        parts.extend(value[start : match.start()])
        parts.append(match[0])
        start = match.end()
    parts.extend(value[start:])
    return list(dict.fromkeys(parts))


@dataclass(frozen=True)
class DelimiterPattern:
    regex: re.Pattern[str]
    wrapped: frozenset[str]

    def spans(self, text: str) -> Iterator[tuple[int, int]]:
        """Keep runs of bare punctuation with their text and drop explicit separators."""
        start = end = 0
        has_text = False

        def span(stop: int) -> tuple[int, int]:
            # Advancing past start means this span contains bare delimiters.
            # Preserve them even when they are spaces, tabs or line breaks.
            if not self.wrapped or end != start:
                return start, stop
            segment = text[start:stop]
            return start + len(segment) - len(segment.lstrip()), start + len(segment.rstrip())

        for match in self.regex.finditer(text):
            if match.start() > end and text[end : match.start()].strip():
                if has_text:
                    yield start, end
                    start = end
                has_text = True
            if match[0] in self.wrapped:
                if has_text:
                    yield span(match.start())
                start = match.end()
                has_text = False
            end = match.end()
        if text[end:].strip():
            if has_text:
                yield start, end
                start = end
            has_text = True
        if has_text:
            yield span(len(text))


def compile_delimiter_pattern(value: str | Sequence[str]) -> DelimiterPattern | None:
    # A canvas item such as "END" is one literal. Never pair backticks across items.
    items = (
        parse_delimiter_field(value)
        if isinstance(value, str)
        else [token for raw in value if raw for token in (parse_delimiter_field(raw) if _WRAPPED.search(raw) else [normalize_text_newlines(raw)])]
    )
    wrapped: set[str] = set()
    literals: dict[str, None] = {}
    for item in items:
        if match := _WRAPPED.fullmatch(item):
            item = match[1]
            wrapped.add(item)
        literals[item] = None
    if not literals:
        return None
    ordered = sorted(literals, key=len, reverse=True)
    return DelimiterPattern(re.compile("|".join(map(re.escape, ordered))), frozenset(wrapped))
