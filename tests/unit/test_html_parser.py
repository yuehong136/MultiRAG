"""Oversized HTML blocks must preserve the source rather than normalized tokens."""

import pytest

from common import settings
from deepdoc.parser.html_parser import RAGFlowHtmlParser as HtmlParser


@pytest.mark.parametrize(
    "text",
    [
        "Hello World FOO Bar Baz Qux Lazy Dogs",
        "你好世界这是一个测试用例需要被切分",
        "Hello   小明\tSAVED\nOriginal   Quotes，中文。",
        "Version-1.0/alpha/BETA+abc:def:ghi:jkl!",
    ],
)
def test_oversize_preserves_source(text: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "DOC_ENGINE_INFINITY", False)
    pieces = HtmlParser.chunk_block([text], 3)
    assert "".join(pieces) == text
    assert len(pieces) > 1
    assert all(piece and HtmlParser._token_count(piece) <= 3 for piece in pieces)


def test_split_keeps_neighboring_blocks_and_tables(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "DOC_ENGINE_INFINITY", False)
    source = "Cats Are Running Over BIG Hills"
    html = f"Intro<p>{source}</p><p>Last</p><table><tr><td>Index</td></tr></table>"
    chunks = HtmlParser()("document.html", html.encode(), chunk_token_num=2)
    assert chunks[0] == "Intro"
    assert "".join(chunks[1:-2]) == source
    assert chunks[-2] == "Last"
    assert chunks[-1].startswith("<table>") and "Index" in chunks[-1]
    assert HtmlParser.chunk_block(["Small", "Blocks"]) == ["Small\nBlocks"]


@pytest.mark.parametrize("budget", [0, -1])
def test_invalid_chunk_budget_cannot_loop(budget: int) -> None:
    with pytest.raises(ValueError, match="positive"):
        HtmlParser.chunk_block(["text"], budget)


@pytest.mark.parametrize("preamble", ["Preamble", "<span>Preamble</span>"])
def test_preamble_between_and_tail_are_kept_once(preamble: str) -> None:
    text = "\n".join(HtmlParser.parser_txt(f"<body>{preamble}<h1>Title</h1>between<p>Body</p>tail</body>", chunk_token_num=512))
    markers = ["Preamble", "# Title", "between", "Body", "tail"]
    assert all(text.count(marker) == 1 for marker in markers)
    assert [text.index(marker) for marker in markers] == sorted(text.index(marker) for marker in markers)


def test_html_ignores_head_and_invisible_text_in_body_order() -> None:
    raw = b"<!doctype html><html><head><title>secret</title></head><body>Intro<h1>Heading</h1>Middle<div>Body<noscript>Fallback</noscript><script>evil()</script><style>css</style></div>Tail</body></html>"
    chunks = HtmlParser()("doc.html", raw)
    assert "".join("".join(chunks).split()) == "Intro#HeadingMiddleBodyTail"
