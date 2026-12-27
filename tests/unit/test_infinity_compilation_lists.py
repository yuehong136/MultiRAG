from typing import Any

import pytest

from core.utils.infinity_conn import _read_compilation_list, _write_compilation_list


@pytest.mark.parametrize(
    ("stored", "expected"),
    [
        ('["a","b","a"]', ["a", "b", "a"]),
        (["甲", "乙"], ["甲", "乙"]),
        ("001###002", ["001", "002"]),
        ("[]", []),
        ("123", ["123"]),
        ("null", ["null"]),
        ("a###b###", ["a", "b"]),
        ("[legacy", ["[legacy"]),
        ("", []),
        (None, []),
    ],
)
def test_compilation_list_formats(stored: Any, expected: list[str]) -> None:
    assert _read_compilation_list(stored) == expected
    for kind in ("Json", "Varchar"):
        assert _read_compilation_list(_write_compilation_list("source_doc_ids", expected, {"source_doc_ids": (kind, None)})) == expected


@pytest.mark.parametrize("value", ["wrong", ["a", None], ["literal###item"], [1]])
def test_invalid_legacy_lists_are_never_silently_cleared(value: Any) -> None:
    with pytest.raises(ValueError):
        _write_compilation_list("source_doc_ids", value, {"source_doc_ids": ("Varchar", None)})
