"""Pipeline PDF pages are 1-based inclusive ranges, separate from task slices."""

import sys
from copy import deepcopy
from typing import Any

import pytest

from common.pdf_pages import normalize_pdf_pages


def test_normalized_pdf_pages_are_idempotent_and_independent() -> None:
    raw = [[4, 4], [2, 2.0], [1, 2], [1, 1]]
    before = deepcopy(raw)
    normalized = normalize_pdf_pages(raw)
    assert normalized == [[1, 2], [4, 4]]
    assert raw == before
    assert normalize_pdf_pages(normalized) == normalized
    assert normalize_pdf_pages([[2, 3], [1, 1], [4, sys.maxsize]]) == [[1, sys.maxsize]]
    assert normalize_pdf_pages(None) == normalize_pdf_pages([]) == []


@pytest.mark.parametrize("value", ["1-2", 1, [None], [[]], [[1]], [[1, 2, 3]], [[2, 1]], [[1, 2], [0, 1]]])
def test_invalid_pdf_ranges_fail_as_a_unit(value: Any) -> None:
    with pytest.raises(ValueError, match="pages"):
        normalize_pdf_pages(value)


@pytest.mark.parametrize("end", [0, -1, True, "2", 2.1, None, float("inf"), float("nan"), sys.maxsize + 1])
def test_invalid_pdf_page_number(end: Any) -> None:
    with pytest.raises(ValueError, match="pages"):
        normalize_pdf_pages([[1, end]])
