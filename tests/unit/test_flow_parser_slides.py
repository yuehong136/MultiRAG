import json
from io import BytesIO
from pathlib import Path
from typing import Any
from unittest.mock import Mock
from zipfile import ZipFile

import pytest
from pptx import Presentation

from core.flow.parser import parser as flow
from deepdoc.parser import tcadp_parser as tcadp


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
    remote.parse_pdf.assert_called_once_with(filepath=name, binary=b"slides", callback=parser.callback, file_type=format_hint, file_start_page=1, file_end_page=1000, parse_method="pipeline")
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


@pytest.mark.parametrize("filename", ["deck.pptx", "deck.ppt"])
def test_tcadp_pipeline_unpacks_pages_once(monkeypatch: pytest.MonkeyPatch, filename: str) -> None:
    monkeypatch.setattr(tcadp, "get_base_config", lambda *_: {"secret_id": "fixture", "secret_key": "private"})
    submitted = Mock(return_value={"DocumentRecognizeResultUrl": "package?signature=private"})

    def download(_url: str, output_dir: str) -> str:
        path = Path(output_dir) / "package.zip"
        with ZipFile(path, "w") as archive:
            archive.writestr(
                "blocks.json",
                json.dumps(
                    [
                        {"type": "text", "content": "intro", "page": 1},
                        {"type": "image", "caption": "figure", "page_number": 7},
                        {"type": "table", "table_data": {"rows": [["A", "B"]]}, "page_idx": 7},
                        {"type": "equation", "content": "x", "page_no": 7},
                        {"type": "text", "content": "unknown", "page_number": 2.5},
                    ]
                ),
            )
        return str(path)

    client = Mock(reconstruct_document_sse=submitted, download_result_file=download)
    monkeypatch.setattr(tcadp, "TencentCloudAPIClient", Mock(return_value=client))
    parser = slide_parser("tcadp parser")
    parser._param.setups["slides"].update(table_result_type="2", markdown_image_response_type="0")
    parser._slides(filename, b"deck")
    assert submitted.call_args.kwargs["file_type"] == filename.split(".")[1].upper()
    assert submitted.call_args.kwargs["config"] == {"TableResultType": "2", "MarkdownImageResponseType": "0"}
    assert "private" not in repr(parser.callback.call_args_list)
    rows = parser.output("json")
    assert [(r["text"], r["doc_type_kwd"]) for r in rows] == [("intro", "text"), ("figure", "image"), ("A | B", "table"), ("$$x$$", "text"), ("unknown", "text")]
    assert [r.get("page_number") for r in rows] == [1, 7, 7, 7, None]
    assert [r.get("positions") for r in rows] == [[[n, 0, 0, 0, 0]] for n in (1, 7, 7, 7)] + [None]


def test_tcadp_pipeline_rejects_invalid_positions_and_keeps_legacy_shape(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tcadp, "get_base_config", lambda *_: {"secret_id": "fixture", "secret_key": "private"})
    parser = tcadp.TCADPParser()
    for key in ("page_number", "page_num", "page_no", "page_index", "page_idx", "page"):
        for value in (7, 7.0, 0, -1, True, 2.5, "invalid"):
            block: dict[str, Any] = {"type": "text", "content": "body", key: value}
            tag = "@@7\t0\t0\t0\t0##" if value == 7 else ""
            assert parser._parse_content_to_sections([block], "pipeline") == [("body", "text", tag)]
            assert parser._parse_content_to_sections([block], "manual") == [("body", "text", "")]
            assert parser._parse_content_to_sections([block]) == [("body", "")]
