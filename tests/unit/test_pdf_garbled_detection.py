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
#

"""Unit tests for PDF garbled text detection and layout garbage filtering.

Tests cover:
- RAGFlowPdfParser static methods: _is_garbled_char, _is_garbled_text,
  _has_subset_font_prefix, _is_garbled_by_font_encoding
- layout_recognizer.__is_garbage: CID pattern filtering
"""

import asyncio
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import numpy as np
import pytest

from deepdoc.parser import pdf_parser
from tests.pdf_bbox_support import make_parser, make_pdf

_Parser = pdf_parser.RAGFlowPdfParser
is_garbled_char = _Parser._is_garbled_char
is_garbled_text = _Parser._is_garbled_text
has_subset_font_prefix = _Parser._has_subset_font_prefix
is_garbled_by_font_encoding = _Parser._is_garbled_by_font_encoding


# ---------------------------------------------------------------------------
# Tests for is_garbled_char
# ---------------------------------------------------------------------------


class TestIsGarbledChar:
    """Tests for the is_garbled_char function."""

    def test_normal_ascii_chars(self):
        for ch in "Hello World 123 !@#":
            assert is_garbled_char(ch) is False

    def test_normal_chinese_chars(self):
        for ch in "中文测试你好世界":
            assert is_garbled_char(ch) is False

    def test_normal_japanese_chars(self):
        for ch in "日本語テスト":
            assert is_garbled_char(ch) is False

    def test_normal_korean_chars(self):
        for ch in "한국어테스트":
            assert is_garbled_char(ch) is False

    def test_common_whitespace_not_garbled(self):
        assert is_garbled_char("\t") is False
        assert is_garbled_char("\n") is False
        assert is_garbled_char("\r") is False
        assert is_garbled_char(" ") is False

    def test_pua_chars_are_garbled(self):
        assert is_garbled_char("\ue000") is True
        assert is_garbled_char("\uf000") is True
        assert is_garbled_char("\uf8ff") is True

    def test_supplementary_pua_a(self):
        assert is_garbled_char(chr(0xF0000)) is True
        assert is_garbled_char(chr(0xFFFFF)) is True

    def test_supplementary_pua_b(self):
        assert is_garbled_char(chr(0x100000)) is True
        assert is_garbled_char(chr(0x10FFFF)) is True

    def test_replacement_char(self):
        assert is_garbled_char("\ufffd") is True

    def test_c0_control_chars(self):
        assert is_garbled_char("\x00") is True
        assert is_garbled_char("\x01") is True
        assert is_garbled_char("\x1f") is True

    def test_c1_control_chars(self):
        assert is_garbled_char("\x80") is True
        assert is_garbled_char("\x8f") is True
        assert is_garbled_char("\x9f") is True

    def test_empty_string(self):
        assert is_garbled_char("") is False

    def test_common_punctuation(self):
        for ch in ".,;:!?()[]{}\"'-/\\@#$%^&*+=<>~`|":
            assert is_garbled_char(ch) is False

    def test_unicode_symbols(self):
        for ch in "©®™°±²³µ¶·¹º»¼½¾":
            assert is_garbled_char(ch) is False


# ---------------------------------------------------------------------------
# Tests for is_garbled_text
# ---------------------------------------------------------------------------


class TestIsGarbledText:
    """Tests for the is_garbled_text function."""

    def test_normal_chinese_text(self):
        assert is_garbled_text("这是一段正常的中文文本") is False

    def test_normal_english_text(self):
        assert is_garbled_text("This is normal English text.") is False

    def test_mixed_normal_text(self):
        assert is_garbled_text("Hello 你好 World 世界 123") is False

    def test_empty_text(self):
        assert is_garbled_text("") is False
        assert is_garbled_text("   ") is False

    def test_none_text(self):
        assert is_garbled_text(None) is False

    def test_all_pua_chars(self):
        text = "\ue000\ue001\ue002\ue003\ue004"
        assert is_garbled_text(text) is True

    def test_mostly_garbled(self):
        text = "\ue000\ue001\ue002好"
        assert is_garbled_text(text, threshold=0.5) is True

    def test_few_garbled_below_threshold(self):
        text = "这是正常文本\ue000"
        assert is_garbled_text(text, threshold=0.5) is False

    def test_cid_pattern_detected(self):
        assert is_garbled_text("Hello (cid:123) World") is True
        assert is_garbled_text("(cid : 45)") is True
        assert is_garbled_text("(cid:0)") is True

    def test_cid_like_but_not_matching(self):
        assert is_garbled_text("This is a valid cid reference") is False

    def test_whitespace_only_text(self):
        assert is_garbled_text("   \t\n  ") is False

    def test_custom_threshold(self):
        text = "\ue000正常"
        assert is_garbled_text(text, threshold=0.3) is True
        assert is_garbled_text(text, threshold=0.5) is False

    def test_replacement_chars_in_text(self):
        text = "文档\ufffd\ufffd解析"
        assert is_garbled_text(text, threshold=0.5) is False
        assert is_garbled_text(text, threshold=0.3) is True

    def test_real_world_garbled_pattern(self):
        text = "\ue000\ue001\ue002\ue003\ue004\ue005\ue006\ue007"
        assert is_garbled_text(text) is True

    def test_mixed_garbled_and_normal_at_boundary(self):
        text = "AB\ue000\ue001"
        assert is_garbled_text(text, threshold=0.5) is True
        text2 = "ABC\ue000"
        assert is_garbled_text(text2, threshold=0.5) is False


# ---------------------------------------------------------------------------
# Tests for has_subset_font_prefix
# ---------------------------------------------------------------------------


class TestHasSubsetFontPrefix:
    """Tests for the has_subset_font_prefix function."""

    def test_standard_subset_prefix(self):
        assert has_subset_font_prefix("ABCDEF+Arial") is True
        assert has_subset_font_prefix("XYZABC+TimesNewRoman") is True

    def test_short_subset_prefix(self):
        assert has_subset_font_prefix("DY1+ZLQDm1-1") is True
        assert has_subset_font_prefix("AB+Font") is True

    def test_alphanumeric_prefix(self):
        assert has_subset_font_prefix("DY2+ZLQDnC-2") is True
        assert has_subset_font_prefix("A1B2C3+MyFont") is True

    def test_no_prefix(self):
        assert has_subset_font_prefix("Arial") is False
        assert has_subset_font_prefix("TimesNewRoman") is False

    def test_empty_or_none(self):
        assert has_subset_font_prefix("") is False
        assert has_subset_font_prefix(None) is False

    def test_plus_in_middle_not_prefix(self):
        assert has_subset_font_prefix("Font+Name") is False

    def test_lowercase_not_prefix(self):
        assert has_subset_font_prefix("abc+Font") is False


# ---------------------------------------------------------------------------
# Tests for is_garbled_by_font_encoding
# ---------------------------------------------------------------------------


def _make_chars(texts, fontname="DY1+ZLQDm1-1"):
    """Helper to create a list of pdfplumber-like char dicts."""
    return [{"text": t, "fontname": fontname} for t in texts]


class TestIsGarbledByFontEncoding:
    """Tests for font-encoding garbled text detection."""

    def test_ascii_punct_from_subset_font_is_garbled(self):
        chars = _make_chars(
            list("!\"#$%&'('&)'\"*$!\"#$%&''()*+,$-"),
            fontname="DY1+ZLQDm1-1",
        )
        assert is_garbled_by_font_encoding(chars) is True

    def test_normal_cjk_text_not_garbled(self):
        chars = _make_chars(
            list("这是一段正常的中文文本用于测试的示例内容没有问题"),
            fontname="ABCDEF+SimSun",
        )
        assert is_garbled_by_font_encoding(chars) is False

    def test_mixed_cjk_and_ascii_not_garbled(self):
        chars = _make_chars(
            list("GB18067-2000居住区大气中酚卫生标准"),
            fontname="DY1+ZLQDm1-1",
        )
        assert is_garbled_by_font_encoding(chars) is False

    def test_non_subset_font_not_flagged(self):
        chars = _make_chars(
            list("!\"#$%&'()*+,-./!\"#$%&'()*+,-./"),
            fontname="Arial",
        )
        assert is_garbled_by_font_encoding(chars) is False

    def test_too_few_chars_not_flagged(self):
        chars = _make_chars(list('!"#$'), fontname="DY1+ZLQDm1-1")
        assert is_garbled_by_font_encoding(chars) is False

    def test_mostly_digits_not_garbled(self):
        chars = _make_chars(
            list("1234567890" * 3),
            fontname="DY1+ZLQDm1-1",
        )
        assert is_garbled_by_font_encoding(chars) is False

    def test_english_letters_not_garbled(self):
        chars = _make_chars(
            list("The quick brown fox jumps over the lazy dog"),
            fontname="ABCDEF+Arial",
        )
        assert is_garbled_by_font_encoding(chars) is False

    def test_real_world_gb18067_page1(self):
        page_text = "!\"#$%&'('&)'\"*$!\"#$%&''()*+,$-"
        chars = _make_chars(list(page_text), fontname="DY1+ZLQDm1-1")
        assert is_garbled_by_font_encoding(chars) is True

    def test_real_world_gb18067_page3(self):
        page_text = "!\"#$%&'()*+,-.*+/0+123456789:;<"
        chars = _make_chars(list(page_text), fontname="DY1+ZLQDnC-1")
        assert is_garbled_by_font_encoding(chars) is True

    def test_empty_chars(self):
        assert is_garbled_by_font_encoding([]) is False
        assert is_garbled_by_font_encoding(None) is False

    def test_only_spaces(self):
        chars = _make_chars([" "] * 30, fontname="DY1+ZLQDm1-1")
        assert is_garbled_by_font_encoding(chars) is False

    def test_small_min_chars_threshold(self):
        chars = _make_chars(list('!"#$%&'), fontname="DY1+ZLQDm1-1")
        assert is_garbled_by_font_encoding(chars, min_chars=5) is True
        assert is_garbled_by_font_encoding(chars, min_chars=20) is False

    def test_boundary_cjk_ratio(self):
        chars = _make_chars(list("!\"#$%&'()*+,-./!@#$%^&*"), fontname="DY1+Font")
        chars.append({"text": "中", "fontname": "DY1+Font"})
        assert is_garbled_by_font_encoding(chars, min_chars=5) is True

    def test_boundary_above_cjk_threshold(self):
        chars = _make_chars(list("!\"#$%&'()*+,-./!@#$"), fontname="DY1+Font")
        for ch in "中文字":
            chars.append({"text": ch, "fontname": "DY1+Font"})
        assert is_garbled_by_font_encoding(chars, min_chars=5) is False

    def test_low_subset_ratio_not_flagged(self):
        chars = _make_chars(list('!"#$%'), fontname="DY1+Font")
        chars.extend(_make_chars(list("!\"#$%&'()*+,-./!@#$%"), fontname="Arial"))
        assert is_garbled_by_font_encoding(chars, min_chars=5) is False

    def test_high_subset_ratio_flagged(self):
        chars = _make_chars(
            list("!\"#$%&'()*+,-./!@#$%^&*()[]{}"),
            fontname="BCDGEE+R0015",
        )
        assert is_garbled_by_font_encoding(chars) is True


# ---------------------------------------------------------------------------
# Tests for layout_recognizer.__is_garbage
# ---------------------------------------------------------------------------


def _is_garbage(b):
    """Reproduce LayoutRecognizer.__is_garbage for unit testing."""
    patt = [r"\(cid\s*:\s*\d+\s*\)"]
    return any(re.search(p, b.get("text", "")) for p in patt)


class TestLayoutRecognizerIsGarbage:
    """Tests for the layout_recognizer __is_garbage function."""

    def test_cid_pattern_simple(self):
        assert _is_garbage({"text": "(cid:123)"}) is True

    def test_cid_pattern_with_spaces(self):
        assert _is_garbage({"text": "(cid : 45)"}) is True
        assert _is_garbage({"text": "(cid :  0)"}) is True

    def test_cid_pattern_embedded_in_text(self):
        assert _is_garbage({"text": "Hello (cid:99) World"}) is True

    def test_cid_pattern_multiple(self):
        assert _is_garbage({"text": "(cid:1)(cid:2)(cid:3)"}) is True

    def test_normal_text_not_garbage(self):
        assert _is_garbage({"text": "This is normal text."}) is False

    def test_chinese_text_not_garbage(self):
        assert _is_garbage({"text": "这是正常的中文内容"}) is False

    def test_empty_text_not_garbage(self):
        assert _is_garbage({"text": ""}) is False

    def test_missing_text_key_not_garbage(self):
        assert _is_garbage({}) is False

    def test_parentheses_without_cid_not_garbage(self):
        assert _is_garbage({"text": "(hello:123)"}) is False
        assert _is_garbage({"text": "cid:123"}) is False

    def test_partial_cid_not_garbage(self):
        assert _is_garbage({"text": "(cid:)"}) is False
        assert _is_garbage({"text": "(cid)"}) is False

    def test_cid_with_zero(self):
        assert _is_garbage({"text": "(cid:0)"}) is True

    def test_cid_with_large_number(self):
        assert _is_garbage({"text": "(cid:99999)"}) is True


@pytest.mark.parametrize(
    ("text", "expected"),
    [("Minimum edit distance", True), ("О книге как-то иначе", False), ("", True), (" \t", True)],
)
def test_ocr_can_represent(monkeypatch: pytest.MonkeyPatch, text: str, expected: bool) -> None:
    monkeypatch.setattr(_Parser, "_OCR_ALPHABET", set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789 .,-"))
    assert _Parser._ocr_can_represent(text) is expected


def test_ocr_alphabet_loading_and_coverage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_Parser, "_OCR_ALPHABET", None)
    monkeypatch.setattr(pdf_parser, "get_project_base_directory", lambda: str(tmp_path))
    assert _Parser._ocr_can_represent("О книге")
    path = tmp_path / "core/res/deepdoc/ocr.res"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"\xff")
    monkeypatch.setattr(_Parser, "_OCR_ALPHABET", None)
    assert _Parser._ocr_can_represent("О книге")
    path.write_text("a\nb\nc\nd", encoding="utf-8")
    monkeypatch.setattr(_Parser, "_OCR_ALPHABET", None)
    assert _Parser._ocr_can_represent("a b c d x")
    path.unlink()
    assert not _Parser._ocr_can_represent("abcxx")


def _line(words: list[str], width: float = 5.0, gap: float = 2.0, kern: float = 0.0) -> list[dict[str, Any]]:
    chars: list[dict[str, Any]] = []
    x = 0.0
    for index, word in enumerate(words):
        if index:
            x += gap
        for i, ch in enumerate(word):
            if i:
                x += kern
            chars.append({"text": ch, "x0": x, "x1": x + width, "width": width, "top": 1.0, "bottom": 12.0, "height": 11.0, "fontname": "DY1+Font"})
            x += width
    return chars


@pytest.mark.parametrize(
    ("words", "expected"),
    [
        (["Окниге", "както"], "Окниге както"),
        (["Hello,", "World"], "Hello, World"),
        (["乙", "丙"], "乙丙"),
        (["乙", "A"], "乙A"),
        (["ア", "イ"], "アイ"),
        (["한", "글"], "한글"),
        (["А ", "Б"], "А Б"),
    ],
)
def test_insert_word_spaces(words: list[str], expected: str) -> None:
    chars = _line(words, kern=0.3)
    for _ in range(2):
        _Parser._insert_word_spaces(chars)
        assert "".join(c["text"] for c in chars) == expected


def test_word_spacing_threshold_and_empty_lines() -> None:
    for width in (0.0, 8.0):
        chars = _line(["О", "к"], width=width, gap=2.0)
        _Parser._insert_word_spaces(chars)
        assert "".join(c["text"] for c in chars) == "Ок"
    _Parser._insert_word_spaces([])


@pytest.mark.parametrize(
    ("text", "fallback"),
    [("Я!!Я!", False), ("A!!B!", True), ("\ue001\ue002Ж", True), ("(cid:42)Ж", True), ("", True)],
)
def test_ocr_fallback_preserves_unsupported_clean_text(monkeypatch: pytest.MonkeyPatch, text: str, fallback: bool) -> None:
    # Use the real overlap, glyph merge, fallback and crop decision, without loading model weights.
    monkeypatch.setattr(_Parser, "_OCR_ALPHABET", set("AB!"))
    parser = _Parser.__new__(_Parser)
    parser.mean_height = [11]
    parser.ocr = Mock()
    image = np.zeros((16, 96, 3), dtype=np.uint8)
    parser.ocr.detect.return_value = [(np.array([[0, 0], [90, 0], [90, 14], [0, 14]], dtype=np.float32), ("", 0))]
    parser.ocr.recognize_batch.return_value = ["Recovered"] if fallback else []
    boxes, unused = parser._recognize_page(1, image, _line([text]), 1, None)
    assert not unused
    assert [box["text"] for box in boxes] == (["Recovered"] if fallback else [text])
    assert parser.ocr.get_rotate_crop_image.call_count == int(fallback)
    assert len(parser.ocr.recognize_batch.call_args.args[0]) == int(fallback)


@pytest.mark.parametrize("parallel", [False, True])
def test_mixed_pdf_keeps_unrecognizable_page_through_dispatch(monkeypatch: pytest.MonkeyPatch, parallel: bool) -> None:
    # Render real PDF pages. Substitute the embedded font mapping and OCR model output.
    monkeypatch.setattr(_Parser, "_OCR_ALPHABET", set("AB!"))
    pages = [["AB" * 16], ["Я!!Я!" * 3, "Я!!Я!"], ["AB" * 16], ["A!!B!" * 5], ["AB" * 16]]
    monkeypatch.setattr(pdf_parser.pdfplumber.page.Page, "dedupe_chars", lambda page: SimpleNamespace(chars=_line(pages[page.page_number - 1])))
    parser = make_parser()
    if parallel:
        parser.parallel_limiter = [asyncio.Semaphore(1), asyncio.Semaphore(1)]
    parser.ocr = Mock()
    parser.ocr.detect.return_value = [(np.array([[0, 0], [250, 0], [250, 14], [0, 14]], dtype=np.float32), ("", 0))]
    parser.ocr.recognize_batch.side_effect = lambda images, *args, **kwargs: ["Recovered"] * len(images)
    try:
        parser.__images__(make_pdf(len(pages)), zoomin=1)
        assert parser.is_english
        assert parser.page_chars[3] == []  # Representable punctuation-heavy subset font.
        assert [boxes[0]["text"] for boxes in parser.boxes] == ["Recovered", " ".join(pages[1]), "Recovered", "Recovered", "Recovered"]
        assert parser.ocr.get_rotate_crop_image.call_count == 4
    finally:
        parser._release_loaded_window()
