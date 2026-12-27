from io import BytesIO
from unittest.mock import Mock

import pytest
from pptx import Presentation

from core.flow.parser import parser as flow


def slide_parser(method: str) -> flow.Parser:
    parser = flow.Parser.__new__(flow.Parser)
    parser._param = flow.ParserParam()
    parser._param.setups["slides"].update(parse_method=method, output_format="json")
    parser._id = "slides"
    parser.callback = Mock()
    return parser


@pytest.mark.parametrize(("name", "format_hint"), [("deck.ppt", "PPT"), ("DECK.PPT", "PPT"), ("deck.pptx", "PPTX"), ("deck.PPTX", "PPTX")])
def test_slides_send_the_actual_container_to_tcadp(monkeypatch: pytest.MonkeyPatch, name: str, format_hint: str) -> None:
    remote = Mock()
    remote.check_installation.return_value = True
    remote.parse_pdf.return_value = ([("title", "")], ["table"])
    monkeypatch.setattr(flow, "TCADPParser", Mock(return_value=remote))
    parser = slide_parser("tcadp parser")
    parser._slides(name, b"slides")
    remote.parse_pdf.assert_called_once_with(filepath=name, binary=b"slides", callback=parser.callback, file_type=format_hint, file_start_page=1, file_end_page=1000)
    assert parser.output("json") == [{"text": "title", "doc_type_kwd": "text"}, {"text": "table", "doc_type_kwd": "table"}]


def test_builtin_slides_keep_slide_order_and_embedded_separators() -> None:
    deck = Presentation()
    for title in ("A --- B", "第二页"):
        slide = deck.slides.add_slide(deck.slide_layouts[0])
        slide.shapes.title.text = title
    data = BytesIO()
    deck.save(data)
    parser = slide_parser("deepdoc")
    parser._slides("sample.pptx", data.getvalue())
    assert parser.output("json") == [{"text": "A --- B", "doc_type_kwd": "text"}, {"text": "第二页", "doc_type_kwd": "text"}]
