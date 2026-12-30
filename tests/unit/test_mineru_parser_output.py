"""MinerU 3.x 输出发现与 API 契约钉板。

MinerU v3 起把 content_list.json 写进按解析方法命名的子目录（pipeline→<method>、
hybrid→hybrid_<method>、vlm→vlm），旧的「顶层 / 同名嵌套目录」三连找不到它，
整篇文档会以 FileNotFoundError 收场。

另一条契约是 API 只认 zip：非 zip 响应必须当场报错，而不是记条 warning 后继续，
让失败推迟到后面「找不到输出文件」的迷惑现场。
"""

import json
from io import BytesIO
from pathlib import Path
from typing import Any

import pytest
import requests
from PIL import Image

from deepdoc.parser.mineru_parser import MinerUParser

_STEM = "report"
_CONTENT = [{"type": "text", "text": "hello", "img_path": "images/a.png"}]


@pytest.fixture
def parser():
    return MinerUParser(mineru_api="http://mineru.local")


def _write_content_list(directory, stem=_STEM, payload=None):
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / f"{stem}_content_list.json"
    target.write_text(json.dumps(payload if payload is not None else _CONTENT), encoding="utf-8")
    return target


def test_read_output_prefers_top_level_file(parser, tmp_path):
    _write_content_list(tmp_path)

    data = parser._read_output(tmp_path, _STEM)

    assert [item["text"] for item in data] == ["hello"]
    assert data[0]["img_path"] == str((tmp_path / "images/a.png").resolve())


@pytest.mark.parametrize(
    ("backend", "method", "subdir"),
    [
        ("pipeline", "auto", "auto"),
        ("pipeline", "ocr", "ocr"),
        ("hybrid", "auto", "hybrid_auto"),
        ("vlm-transformers", "auto", "vlm"),
        ("vlm-vllm-engine", "txt", "vlm"),
    ],
)
def test_read_output_falls_back_to_parse_method_subdir(parser, tmp_path, backend, method, subdir):
    """v3 把输出放进解析方法子目录，且可能再嵌一层文档名目录。"""
    nested = tmp_path / _STEM / subdir
    _write_content_list(nested)

    data = parser._read_output(tmp_path, _STEM, method=method, backend=backend)

    assert [item["text"] for item in data] == ["hello"]
    # 图片路径相对 json 所在目录解析，落在解析方法子目录里
    assert data[0]["img_path"] == str((nested / "images/a.png").resolve())


def test_read_output_falls_back_with_sanitized_stem(parser, tmp_path):
    """文件名被 MinerU 净化过时，子目录回退同样要能命中。"""
    raw_stem = "quarterly report (final)"
    safe_stem = "quarterly_report__final_"
    nested = tmp_path / "auto"
    _write_content_list(nested, stem=safe_stem)

    data = parser._read_output(tmp_path, raw_stem, method="auto", backend="pipeline")

    assert [item["text"] for item in data] == ["hello"]


def test_read_output_reports_every_attempted_path(parser, tmp_path):
    with pytest.raises(FileNotFoundError) as excinfo:
        parser._read_output(tmp_path, _STEM, method="auto", backend="pipeline")

    message = str(excinfo.value)
    assert f"{_STEM}_content_list.json" in message


def test_run_mineru_api_rejects_non_zip_response(parser: MinerUParser, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """原始解析收到非 ZIP 响应时立即失败。"""
    from deepdoc.parser import mineru_parser as module

    pdf = tmp_path / "doc.pdf"
    pdf.write_bytes(b"%PDF-1.4")
    body = BytesIO(b"{}")

    def post(**kwargs: Any) -> requests.Response:
        assert kwargs["url"] == "http://mineru.local/file_parse"
        assert kwargs["allow_redirects"] is False and kwargs["stream"] is True
        response = requests.Response()
        response.status_code = 200
        response.headers["Content-Type"] = "application/json"
        response.raw = body
        return response

    monkeypatch.setattr(module.model_http, "post", post)

    with pytest.raises(RuntimeError, match="not zip returned from api"):
        parser._run_mineru_api(pdf, tmp_path, module.MinerUParseOptions())
    assert body.closed


def test_run_mineru_api_wraps_request_errors(parser: MinerUParser, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from deepdoc.parser import mineru_parser as module

    pdf = tmp_path / "doc.pdf"
    pdf.write_bytes(b"%PDF-1.4")

    def _boom(**kwargs: Any) -> requests.Response:
        raise requests.ConnectionError("connection refused")

    monkeypatch.setattr(module.model_http, "post", _boom)

    with pytest.raises(RuntimeError, match="api failed with exception"):
        parser._run_mineru_api(pdf, tmp_path, module.MinerUParseOptions())


@pytest.mark.parametrize(
    "text,expected",
    [
        ("&lt;table&gt;&lt;tr&gt;&lt;td&gt;Alpha&lt;/td&gt;&lt;td&gt;Beta&lt;/td&gt;&lt;/tr&gt;&lt;/table&gt;", "Alpha\tBeta"),
        ("x &lt; y and y &gt; z", "x < y and y > z"),
        (r"$a < b$ and $c > d$", r"$a < b$ and $c > d$"),
        ("<p>One<br>Two</p>", "One\nTwo"),
    ],
)
def test_mineru_html_cleanup_preserves_math_and_cell_boundaries(text: str, expected: str) -> None:
    assert MinerUParser._sanitize_section_text(text) == expected


def test_mineru_skips_empty_html_sections(parser: MinerUParser) -> None:
    outputs = [{"type": "table", "table_body": "&lt;td&gt;&lt;/td&gt;", "page_idx": 0, "bbox": [0, 0, 1, 1]}]
    assert parser._transfer_to_sections(outputs, "pipeline", table_enable=False) == []


@pytest.mark.parametrize("excluded", ["missing", "malformed", "unrelated", "duplicate", "independent", "out-of-range", "invalid-size", "broken-anchor", "non-table"])
def test_middle_json_keeps_single_page_when_match_is_unsafe(parser: MinerUParser, tmp_path: Path, excluded: str) -> None:
    output: dict[str, Any] = {"type": "table", "page_idx": 0, "bbox": [900, 900, 100, 100], "table_body": "<table><tr><td>first part</td><td>continued row</td></tr></table>"}
    anchor = {"type": "table", "bbox": [20, 40, 180, 360], "content": "first part"}
    later: dict[str, Any] = {"type": "table", "bbox": [0.1, 0, 0.9, 0.2], "content": "continued row"}
    outputs = [output]
    if excluded == "duplicate":
        later["content"] = "first part"
    if excluded == "independent":
        outputs.append(dict(output, page_idx=1, bbox=[100, 0, 900, 200]))
    if excluded == "broken-anchor":
        anchor["bbox"] = [0, 0, 1]
    if excluded == "non-table":
        later["type"] = "text"
    if excluded == "invalid-size":
        later["bbox"] = [20, 0, 180, 80]
    pages = [{"page_idx": 0, "page_size": [200, 400], "para_blocks": [anchor]}, {"page_idx": 5 if excluded == "out-of-range" else 1, "page_size": [0, 400], "preproc_blocks": [later]}]
    _write_content_list(tmp_path, payload=outputs)
    if excluded != "missing":
        path = tmp_path / "report_middle.json"
        if excluded == "unrelated":
            path = tmp_path / "other" / "middle.json"
            path.parent.mkdir()
        path.write_text("{" if excluded == "malformed" else json.dumps({"pdf_info": pages}))
    parser.page_images = [Image.new("RGB", (200, 400)) for _ in range(2)]
    result = parser._read_output(tmp_path, _STEM)
    assert "_mineru_positions" not in result[0]
    assert parser.extract_positions(parser._line_tag(result[0])) == [([0], 20.0, 180.0, 40.0, 360.0)]
    assert parser._middle_positions_for_output(dict(output, bbox=[1, 2, 3]), []) == []


def test_middle_positions_deduplicate_and_keep_narrow_continuation(parser: MinerUParser, tmp_path: Path) -> None:
    parser.page_images = [Image.new("RGB", (200, 400)) for _ in range(3)]
    parser.page_from = 5
    outputs = [
        {"type": "table", "page_idx": 0, "bbox": [100, 100, 900, 900], "table_body": "first row second row third row"},
        {"type": "text", "page_idx": 0, "bbox": [100, 100, 900, 900], "text": "first row second row third row"},
    ]
    folder = tmp_path / "report" / "auto"
    _write_content_list(folder, payload=outputs)
    pages = []
    for i, text in enumerate(("first row", "second row", "third row")):
        bbox = [360, 720, 40, 80] if i == 0 else [0.25, 0.0, 0.75, 0.2]
        block = {"type": "table", "bbox": bbox, "blocks": [{"lines": [{"spans": [{"type": "table", "content": text}]}]}]}
        pages.append({"page_idx": i, "page_size": [400, 800], "para_blocks": [block], "preproc_blocks": [block]})
    (folder / "middle.json").write_text(json.dumps({"pdf_info": pages}))
    items = parser._read_output(tmp_path, _STEM)
    sections = parser._transfer_to_sections(items, parse_method="pipeline", table_enable=True)
    assert len(sections) == 2 and len(parser.extract_positions(sections[1][2])) == 1
    positions = [(5, 20, 180, 40, 360), (6, 50, 150, 0, 80), (7, 50, 150, 0, 80)]
    image, crops = parser.crop(sections[0][2], need_position=True)
    assert image is not None and crops == positions
    assert parser._transfer_to_tables(items)[0][1] == positions
    selected = parser._select_configured_pages(items, [(6, 8)], 5)
    assert parser._transfer_to_tables(selected)[0][1] == positions[:2]
    assert parser._select_configured_pages(items, [(7, 9)], 5) == []
