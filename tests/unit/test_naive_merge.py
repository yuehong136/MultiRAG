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

"""Regression tests for ``naive_merge`` / ``naive_merge_with_images``.

Guards against the regression introduced by commit db0f6840d (#11434) where the
default (non-custom-delimiter) path stopped splitting oversized sections at
sentence boundaries, and the overlap prefix was not counted toward a chunk's
token budget.
"""

import re

import pytest

import core.nlp as nlp
from core.nlp import naive_merge, naive_merge_with_images

DEFAULT_DELIMITER = "\n!?。；！？"


@pytest.fixture(autouse=True)
def word_count_tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    """Count tokens as whitespace-delimited words (ignoring ``@@..`` position tags).

    Deterministic and tokenizer-independent so chunk-size assertions are exact.
    """

    def fake_num_tokens(s: str) -> int:
        s = re.sub(r"@@[0-9]+\t[^\t\n]*", "", s or "")
        return len(s.split())

    monkeypatch.setattr(nlp, "num_tokens_from_string", fake_num_tokens)


def _tok(s: str) -> int:
    return len(re.sub(r"@@[0-9]+\t[^\t\n]*", "", s or "").split())


def _nonempty(chunks: list[str]) -> list[str]:
    return [c for c in chunks if c.strip()]


# --------------------------------------------------------------------------- #
# naive_merge — text path
# --------------------------------------------------------------------------- #


def test_oversized_section_is_split_at_sentence_boundaries() -> None:
    # One section far larger than chunk_token_num, sentences separated by '\n'.
    sentence = " ".join(["word"] * 10)  # 10 tokens
    section = "\n".join([sentence] * 20)  # 200 tokens, single section
    assert _tok(section) == 200

    chunks = _nonempty(naive_merge([section], chunk_token_num=50, delimiter=DEFAULT_DELIMITER))

    # Pre-regression behaviour: the section is broken into several chunks
    # instead of a single oversized one.
    assert len(chunks) > 1
    assert all(_tok(c) <= 50 for c in chunks)
    # Content is preserved.
    assert "".join(chunks).count("word") == 200


def test_zero_budget_keeps_every_parser_block_whole() -> None:
    # Layout parsers (MinerU, Docling, PaddleOCR...) set 0: one block, one chunk. A figure keeps its caption, footnote and description together.
    figure = "Figure caption\nFigure footnote\nVisible revenue rises. It then falls!"
    images = [object(), object()]
    assert [chunk.strip() for chunk in _nonempty(naive_merge([figure, "Next paragraph."], chunk_token_num=0))] == [figure, "Next paragraph."]
    chunks, kept = naive_merge_with_images([figure, "Next paragraph."], images, chunk_token_num=0)
    assert [(chunk.strip(), image) for chunk, image in zip(chunks, kept, strict=True) if chunk.strip()] == [(figure, images[0]), ("Next paragraph.", images[1])]


def test_small_sections_are_merged_not_oversplit() -> None:
    sentences = ["alpha beta gamma delta" for _ in range(8)]  # 4 tokens each
    chunks = _nonempty(naive_merge(sentences, chunk_token_num=50, delimiter=DEFAULT_DELIMITER))
    # All 32 tokens comfortably fit one chunk.
    assert len(chunks) == 1
    assert _tok(chunks[0]) == 32


def test_default_delimiters_are_honored_without_backticks() -> None:
    # Sentences delimited by '?' and '!' (part of the default set) must split.
    section = ("q " * 10).strip() + "?" + ("r " * 10).strip() + "!" + ("s " * 10).strip()
    chunks = _nonempty(naive_merge([section], chunk_token_num=12, delimiter=DEFAULT_DELIMITER))
    assert len(chunks) >= 2


def test_empty_delimiter_falls_back_to_token_size_merge() -> None:
    # token_chunker.py calls naive_merge with delimiter="" as a size-only fallback.
    sections = [f"sentence number {i} here" for i in range(30)]  # 4 tokens each
    chunks = _nonempty(naive_merge(sections, chunk_token_num=20, delimiter=""))
    assert len(chunks) >= 1
    # Must not crash and must not explode into per-character chunks.
    assert len(chunks) < len(sections)


def test_overlap_prefix_is_counted_in_token_budget() -> None:
    # With overlap, each chunk = overlap-prefix + new content. The fix recomputes
    # the chunk's token count after prepending the prefix, so chunks stay bounded.
    # Pre-fix, the prefix tokens were not counted, so the per-chunk budget check
    # fired late and chunks systematically overshot chunk_token_num.
    sentences = [" ".join(["w"] * 10) for _ in range(30)]
    chunks = _nonempty(naive_merge(sentences, chunk_token_num=50, delimiter=DEFAULT_DELIMITER, overlapped_percent=20))
    assert len(chunks) > 1
    # Each 10-token sentence divides chunk_token_num evenly, so a correct
    # accounting yields chunks of exactly the budget. The buggy version
    # overshot (observed up to 63).
    assert all(_tok(c) <= 50 for c in chunks)


# --------------------------------------------------------------------------- #
# Custom-delimiter path (intended #11434 behaviour must be preserved)
# --------------------------------------------------------------------------- #


def test_custom_delimiter_ignores_chunk_size() -> None:
    text = "partA##partB##partC"
    # Backtick-wrapped custom delimiter -> every segment is its own chunk,
    # regardless of chunk_token_num.
    chunks = [c.strip() for c in naive_merge([text], chunk_token_num=1000, delimiter="\n。`##`")]
    assert chunks == ["partA", "partB", "partC"]


def test_custom_delimiter_does_not_size_merge() -> None:
    parts = [f"seg{i}" for i in range(5)]
    text = "##".join(parts)
    chunks = [c.strip() for c in naive_merge([text], chunk_token_num=1000, delimiter="`##`")]
    assert chunks == parts


# --------------------------------------------------------------------------- #
# naive_merge_with_images — image path
# --------------------------------------------------------------------------- #


def test_images_oversized_section_is_split() -> None:
    sentence = " ".join(["word"] * 10)
    section = "\n".join([sentence] * 20)  # 200 tokens
    texts = [(section, "")]
    images = [None]

    chunks, imgs = naive_merge_with_images(texts, images, chunk_token_num=50, delimiter=DEFAULT_DELIMITER)
    nonempty = _nonempty(chunks)
    assert len(nonempty) > 1
    # Returned lists stay aligned.
    assert len(chunks) == len(imgs)
    assert all(_tok(c) <= 50 for c in nonempty)


def test_images_custom_delimiter_preserved() -> None:
    chunks, imgs = naive_merge_with_images([("x##y##z", "")], [None], chunk_token_num=1000, delimiter="`##`")
    assert [c.strip() for c in chunks] == ["x", "y", "z"]
    assert len(chunks) == len(imgs)


def test_images_plain_string_input() -> None:
    # texts may be plain strings (not tuples).
    sentence = " ".join(["word"] * 10)
    section = "\n".join([sentence] * 20)
    chunks, imgs = naive_merge_with_images([section], [None], chunk_token_num=50, delimiter=DEFAULT_DELIMITER)
    assert len(_nonempty(chunks)) > 1
    assert len(chunks) == len(imgs)


def test_images_mismatched_lengths_returns_empty() -> None:
    assert naive_merge_with_images(["a"], [], chunk_token_num=50) == ([], [])


def test_images_shared_lazyimage_not_stacked_across_split_sentences() -> None:
    # A single section carries one LazyImage. After splitting into sentences that
    # merge back into one chunk, the shared image must NOT be duplicated/stacked
    # (concat_img would otherwise concatenate the blob list with itself).
    from core.utils.lazy_image import LazyImage

    image = LazyImage([b"FAKEBLOB"])
    section = "\n".join([" ".join(["word"] * 10)] * 20)

    _, imgs = naive_merge_with_images([(section, "")], [image], chunk_token_num=50, delimiter=DEFAULT_DELIMITER)
    for im in imgs:
        if isinstance(im, LazyImage):
            assert len(im._blobs) == 1  # never grows beyond the single source blob


def test_images_distinct_lazyimages_are_concatenated() -> None:
    # Two different sections (small enough to land in one chunk) with distinct
    # images must still be merged together.
    from core.utils.lazy_image import LazyImage

    a = LazyImage([b"BLOB_A"])
    b = LazyImage([b"BLOB_B"])
    texts = [("alpha beta gamma", ""), ("delta epsilon zeta", "")]
    _, imgs = naive_merge_with_images(texts, [a, b], chunk_token_num=100, delimiter=DEFAULT_DELIMITER)
    nonempty_imgs = [im for im in imgs if im is not None]
    assert len(nonempty_imgs) == 1
    merged = nonempty_imgs[0]
    assert isinstance(merged, LazyImage)
    assert merged._blobs == [b"BLOB_A", b"BLOB_B"]


def test_sentence_split_keeps_original_punctuation_and_positions() -> None:
    sentence = "one two three four five six seven eight？！"
    tag = "@@1\t1\t2\t3\t4##"
    chunks = _nonempty(naive_merge([(sentence * 4, tag)], chunk_token_num=9))
    assert len(chunks) >= 2
    assert all(chunk.count(tag) == 1 for chunk in chunks)
    assert "".join(chunks).replace(tag, "").strip() == sentence * 4


@pytest.mark.parametrize("delimiter", ["\n", "`\n`"])
def test_mixed_windows_lines_match_lf_for_text_positions_and_images(delimiter: str) -> None:
    raw = "one two three four five six seven eight\r\nnext paragraph\rlast paragraph"
    normalized = raw.replace("\r\n", "\n").replace("\r", "\n")
    tag = "@@1\t0\t0\t0\t0##"
    image = object()
    assert naive_merge(raw, 3, delimiter) == naive_merge(normalized, 3, delimiter)
    actual = naive_merge_with_images([(raw, tag)], [image], 3, delimiter)
    assert actual == naive_merge_with_images([(normalized, tag)], [image], 3, delimiter)
    assert tag in "".join(actual[0]) and image in actual[1] and "\r" not in "".join(actual[0])


def test_running_sum_and_actual_cost_both_bound_a_merge(monkeypatch: pytest.MonkeyPatch) -> None:
    from core import nlp

    def count(text: str) -> int:
        return {"A": 2, "B": 1, "C": 1, "A\nB": 2, "A\nB\nC": 3, "B\nC": 4}.get(text, 1)

    monkeypatch.setattr(nlp, "_count_tokens", count)
    assert naive_merge(["A", "B", "C"], 3) == ["A\nB", "C"]
    assert naive_merge(["B", "C"], 3) == ["B", "C"]
