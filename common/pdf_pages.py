"""One-based, inclusive page ranges in a Parser file-family setup."""

import sys


def _page(value: object) -> int:
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= sys.maxsize:
        raise ValueError("pages must contain positive integer page numbers")
    return value


def normalize_pdf_pages(raw: object) -> list[list[int]]:
    """Validate the entire selection before sorting and merging a fresh copy."""
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError("pages must be a list of [from, to] ranges")
    ranges: list[list[int]] = []
    for pair in raw:
        if not isinstance(pair, list) or len(pair) != 2:
            raise ValueError("pages must contain [from, to] ranges")
        first, last = map(_page, pair)
        if first > last:
            raise ValueError("pages must have from <= to")
        ranges.append([first, last])

    merged: list[list[int]] = []
    for start, end in sorted(ranges):
        if merged and start <= merged[-1][1] + 1:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return merged


def pdf_page_windows(pages: object, first: int, stop: int) -> list[tuple[int, int]]:
    """Intersect the inclusive selection with a zero-based, half-open worker slice."""
    ranges = normalize_pdf_pages(pages)
    if first >= stop:
        return []
    if not ranges:
        return [(first, stop)]
    return [(max(first, start - 1), min(stop, end)) for start, end in ranges if end > first and start <= stop]
