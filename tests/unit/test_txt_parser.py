from email.message import EmailMessage

import pytest

from common.token_utils import encoder, num_tokens_from_string
from core.app import email, naive
from core.nlp import naive_merge, naive_merge_with_images
from deepdoc.parser.txt_parser import RAGFlowTxtParser


@pytest.mark.parametrize("text", ["hello world " * 70, "汉字🧪。" * 120, "ABCDEFGHIJK" * 350, "<|endoftext|>" * 200, "line\r\n\r\nline！" * 40])
@pytest.mark.parametrize("budget", [4, 9, 31])
def test_txt_hard_cap_and_preservation(text: str, budget: int) -> None:
    rows = RAGFlowTxtParser()("doc.txt", text.encode(), budget)
    expected = text.replace("\r\n", "\n")
    assert "".join(row[0] for row in rows) == expected
    assert len(rows) > 1
    assert all(len(encoder.encode_ordinary(row[0])) <= budget for row in rows)


def test_txt_explicit_records_and_tiny_budget() -> None:
    parser = RAGFlowTxtParser()
    assert parser.parser_txt("before endENDafter", 1, "`END`") == [["before end", ""], ["after", ""]]
    assert parser.parser_txt("甲🧪x", 1) == [["甲", ""], ["🧪", ""], ["x", ""]]
    assert parser.parser_txt("") == []
    assert parser.parser_txt("x\r\ny\rz", 0) == [["x\ny\nz", ""]]
    text = "abc " * 40
    assert naive_merge(text, num_tokens_from_string(text)) == [text]


def test_long_pdf_piece_scopes_overlap_and_positions() -> None:
    text = "one two three four five six seven eight " * 120
    tags = ["@@" + f"{i}\t1\t2\t3\t4##" for i in range(1, 8)]
    image = object()
    chunks, images = naive_merge_with_images([(text, "".join(tags))], [image], 30, "", 25)
    assert len(chunks) > 20 and images == [image] * len(chunks)
    for body in chunks:
        assert 0 < num_tokens_from_string(body.split("@@")[0]) <= 30, repr(body)
    assert all(any(tag in body for tag in tags) for body in chunks)
    assert tags[0] in chunks[0] and tags[-1] not in chunks[0]
    assert tags[-1] in chunks[-1] and tags[0] not in chunks[-1]


@pytest.mark.parametrize("kind", ["plain", "html", "txt"])
def test_real_text_and_email_respect_parser_settings(kind: str) -> None:
    body = "hello 世界 " * 80
    if kind == "txt":
        parse, name, payload = naive.chunk, "source.txt", body.encode()
    else:
        message = EmailMessage()
        message["Subject"] = "sample"
        message.set_content(f"<p>{body}</p>" if kind == "html" else body, subtype=kind)
        parse, name, payload = email.chunk, "source.eml", message.as_bytes()
    rows = parse(name, binary=payload, parser_config={"chunk_token_num": 14, "delimiter": "\n"}, callback=lambda *args, **kwargs: None)
    texts = [row["content_with_weight"] for row in rows]
    assert len(texts) > 5
    assert all(num_tokens_from_string(text) <= 14 for text in texts)
    assert "".join(texts).count("hello") == 80


@pytest.mark.parametrize("raw", ["ENDaENDbENDENDc", "a\r\n\r\nb", "END", "a。！？b", "🧪ENDend" * 90])
def test_pipeline_parser_keeps_exact_markers_under_a_hard_limit(raw: str) -> None:
    sections = RAGFlowTxtParser.parser_txt(raw, 4, "`END`\n。！？", keep_delimiters=True)
    assert "".join(row[0] for row in sections) == raw.replace("\r\n", "\n")
    assert all(num_tokens_from_string(row[0]) <= 4 for row in sections)
