"""The detector and OCR return rotated crop pixels. Verify the real page mapping."""

from typing import Any

import pytest
from PIL import Image

from deepdoc.parser.pdf_parser import RAGFlowPdfParser
from deepdoc.vision.recognizer import Recognizer


@pytest.mark.parametrize(("top", "bottom"), [(50, 90), (990, 1050), (1080, 1100), (1055, 1055)])
def test_table_column_must_overlap_the_cell_vertically(top: int, bottom: int) -> None:
    # Page coordinates are cumulative but each page starts again at table-0.
    cell = {"layoutno": "table-0", "x0": 100, "x1": 200, "top": 1050, "bottom": 1080}
    wrong_span = {**cell, "top": top, "bottom": bottom}
    other_table = {**cell, "layoutno": "table-1"}
    assert Recognizer.find_horizontally_tightest_fit(cell, [wrong_span, other_table]) is None

    wider = {**cell, "x0": 70, "x1": 170}
    closest = {**cell, "x0": 103, "x1": 204, "top": 1079}
    assert Recognizer.find_horizontally_tightest_fit(cell, [wrong_span, other_table, wider, closest]) == 3


@pytest.mark.parametrize("angle", [0, 90, 180, 270])
@pytest.mark.parametrize("zoom", [1, 2, 3])
def test_table_transformer_aligns_ocr_and_structure_on_later_page(angle: int, zoom: int) -> None:
    parser = RAGFlowPdfParser.__new__(RAGFlowPdfParser)
    parser.page_from = 8
    parser.page_images = [Image.new("RGB", (400 * zoom, 500 * zoom)) for _ in range(2)]
    parser.page_cum_height = [0, 500, 1000]
    layout = {"type": "table", "x0": 100, "x1": 220, "top": 200, "bottom": 270}
    parser.page_layout = [[layout], [layout]]
    parser.boxes = [
        {"text": name, "layout_type": "table", "layoutno": "table-0", "page_number": page, "x0": x0, "x1": x1, "top": y + 500 * (page - 1), "bottom": y + 15 + 500 * (page - 1)}
        for page in (1, 2)
        for name, x0, x1, y in (("A1", 105, 145, 210), ("B2", 170, 215, 240))
    ]

    # Both tables share a page-local ID. Only the second has the exact
    # column boundaries of the OCR text. A cross-page match would select it.
    def point(x: int, y: int) -> tuple[int, int]:
        rx, ry = {0: (x, y), 90: (90 - y, x), 180: (140 - x, 90 - y), 270: (y, 140 - x)}[angle]
        return rx * zoom, ry * zoom

    def component(role: str, x0: int, y0: int, x1: int, y1: int) -> dict[str, Any]:
        left, top = point(x0, y0)
        right, bottom = point(x1, y1)
        return {"label": role, "x0": min(left, right), "x1": max(left, right), "top": min(top, bottom), "bottom": max(top, bottom)}

    def detect(images: list[Image.Image]) -> list[list[dict[str, Any]]]:
        expected = (140 * zoom, 90 * zoom)
        assert [im.size for im in images] == [expected[::-1] if angle in {90, 270} else expected] * 2
        return [
            [component("table row", 15, 20, 125, 35), component("table row", 15, 50, 125, 65), component("table column", start, 20, 55, 65), component("table column", 80, 20, 125, 65)]
            for start in (12, 15)
        ]

    parser._evaluate_table_orientation = lambda img: (angle, img.rotate(-angle, expand=True), {})
    parser.tbl_det = detect
    parser.ocr = lambda _: [([point(x, y), point(r, y), point(r, y + 15), point(x, y + 15)], (name, 0.99)) for name, x, r, y in (("A1", 15, 55, 20), ("B2", 80, 125, 50))]
    parser._table_transformer_job(zoom, auto_rotate=bool(angle))
    assert [(b["page_number"], b["text"], b["layoutno"]) for b in parser.boxes] == [(page, name, "table-0") for page in (1, 2) for name in ("A1", "B2")]
    assert [(b["x0"], b["top"], b["x1"], b["bottom"]) for b in parser.boxes] == [(105, 210, 145, 225), (170, 240, 215, 255), (105, 710, 145, 725), (170, 740, 215, 755)]
    assert [b["R_top"] for b in parser.boxes] == [210, 240, 710, 740]
    assert [b["C_left"] for b in parser.boxes] == [102, 170, 105, 170]
    assert [b["C"] for b in parser.boxes] == [0, 1, 0, 1]


def test_empty_table_is_skipped_and_unusable_ocr_keeps_original_text() -> None:
    parser = RAGFlowPdfParser.__new__(RAGFlowPdfParser)
    parser.page_cum_height = [0, 200]
    parser.page_images = [Image.new("RGB", (200, 200))]
    parser.page_layout = [[{"type": "table", "x0": 1, "x1": 1, "top": 2, "bottom": 10}, {"type": "table", "x0": 2, "x1": 82, "top": 4, "bottom": 35}]]
    parser.boxes = [{"page_number": 1, "layout_type": "table", "layoutno": "table-1", "text": "original", "x0": 5, "x1": 45, "top": 12, "bottom": 20}]
    parser._evaluate_table_orientation = lambda img: (180, img.rotate(180), {})
    parser.tbl_det = lambda _: [[{"label": "table row", "x0": 47, "x1": 87, "top": 25, "bottom": 33}]]
    parser.ocr = lambda _: [([], ("unreliable", 0.2))]
    parser._table_transformer_job(1)
    assert parser.table_rotations[0]["original_pos"] == (0, 0, 92, 45)
    assert len(parser.tb_cpns) == 1 and parser.tb_cpns[0]["layoutno"] == "table-1"
    assert parser.boxes[0]["text"] == "original"
    assert parser.boxes[0]["R_top"] == 12
