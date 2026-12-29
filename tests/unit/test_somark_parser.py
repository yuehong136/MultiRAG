import json
from io import BytesIO
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from PIL import Image

from core.llm.ocr_model import SoMarkOcrModel
from deepdoc.parser import somark_parser as m


def _make_parser(**feature_kwargs: Any) -> m.SoMarkParser:
    """Build a SoMarkParser instance without triggering any network call.
    __init__ only sets attributes; check_installation() is what hits the network."""
    return m.SoMarkParser(
        base_url="https://example.invalid/api/v1",
        api_key="",
        **feature_kwargs,
    )


def _sample_pages() -> list[dict[str, Any]]:
    """A minimal pages payload mixing text, title, figure, equation, table,
    toc (discarded), and an image block with no bbox (must be skipped)."""
    return [
        {
            "page_num": 0,
            "page_size": {"w": 600, "h": 800},
            "blocks": [
                {"type": "text", "content": "hello world", "bbox": [10, 20, 100, 40]},
                {"type": "title", "content": "Chapter 1", "title_level": 1, "bbox": [10, 5, 200, 18]},
                {"type": "figure", "content": "Figure caption from understanding", "bbox": [50, 50, 300, 300]},
                {"type": "table", "content": "<table><tr><td>a</td></tr></table>", "bbox": [10, 400, 500, 600]},
                {"type": "equation", "content": "E=mc^2", "bbox": [10, 650, 200, 680]},
                {"type": "cate_item", "content": "should be discarded", "bbox": [0, 0, 10, 10]},
                {"type": "figure", "content": "no bbox -> skip"},  # no bbox at all
            ],
        }
    ]


# ---------------------------------------------------------------------
# Type-mapping integrity (regression guard)
# ---------------------------------------------------------------------


def test_type_mapping_covers_every_non_discarded_block_type() -> None:
    """Every SoMark block type that is not in ALWAYS_DISCARDED and is not a
    header/footer (which obey keep_header_footer) must have a mapping in
    SOMARK_TYPE_TO_RAGFLOW. A new SoMark type added to the enum without a
    mapping would silently fall back to "text"; this guard makes that
    omission explicit at test time."""
    header_footer = {m.SoMarkBlockType.HEADER, m.SoMarkBlockType.FOOTER}
    for btype in m.SoMarkBlockType:
        if btype in m.ALWAYS_DISCARDED or btype in header_footer:
            continue
        assert btype in m.SOMARK_TYPE_TO_RAGFLOW, f"{btype} missing from SOMARK_TYPE_TO_RAGFLOW"


def test_mapping_values_are_known_internal_layout_types() -> None:
    """Mapping values must be one of the layout types that downstream
    rag/flow consumers (and chunking) understand."""
    allowed = {"text", "image", "table", "code", "equation"}
    for btype, internal in m.SOMARK_TYPE_TO_RAGFLOW.items():
        assert internal in allowed, f"{btype} -> {internal!r} is not a known internal type"


def test_always_discarded_contains_toc_and_blank() -> None:
    """Table-of-contents items must be discarded; if they leaked through the
    knowledge base would be polluted with chapter titles repeated as chunks."""
    assert m.SoMarkBlockType.CATE in m.ALWAYS_DISCARDED
    assert m.SoMarkBlockType.CATE_ITEM in m.ALWAYS_DISCARDED
    assert m.SoMarkBlockType.BLANK in m.ALWAYS_DISCARDED


# ---------------------------------------------------------------------
# _resolve_internal_type — all branches
# ---------------------------------------------------------------------


def test_resolve_internal_type_discards_toc_and_blank() -> None:
    p = _make_parser()
    assert p._resolve_internal_type(m.SoMarkBlockType.CATE) is None
    assert p._resolve_internal_type(m.SoMarkBlockType.CATE_ITEM) is None
    assert p._resolve_internal_type(m.SoMarkBlockType.BLANK) is None


def test_resolve_internal_type_header_footer_dropped_by_default() -> None:
    p = _make_parser()  # keep_header_footer=False (default)
    assert p._resolve_internal_type(m.SoMarkBlockType.HEADER) is None
    assert p._resolve_internal_type(m.SoMarkBlockType.FOOTER) is None


def test_resolve_internal_type_header_footer_kept_when_flagged() -> None:
    p = _make_parser(keep_header_footer=True)
    assert p._resolve_internal_type(m.SoMarkBlockType.HEADER) == "text"
    assert p._resolve_internal_type(m.SoMarkBlockType.FOOTER) == "text"


def test_resolve_internal_type_unknown_falls_back_to_text() -> None:
    """If SoMark introduces a new block type before the mapping is updated,
    we should fall back to ``text`` (silent loss is worse than a wrong layout
    label)."""
    p = _make_parser()
    assert p._resolve_internal_type("some_brand_new_type") == "text"


def test_resolve_internal_type_image_blocks() -> None:
    """figure/cs/qrcode/stamp must all resolve to 'image' so they share the
    crop() recovery path; otherwise figures would be lost on the naive path."""
    p = _make_parser()
    for btype in (m.SoMarkBlockType.FIGURE, m.SoMarkBlockType.CS, m.SoMarkBlockType.QRCODE, m.SoMarkBlockType.STAMP):
        assert p._resolve_internal_type(btype) == "image", btype


# ---------------------------------------------------------------------
# _block_text
# ---------------------------------------------------------------------


def test_block_text_image_returns_empty_string() -> None:
    """Image-typed blocks contribute no text via _block_text; the figure is
    later recovered from the rendered page by crop()."""
    block = {"type": m.SoMarkBlockType.FIGURE.value, "content": "ignored"}
    assert m.SoMarkParser._block_text(block, "image") == ""


def test_block_text_title_prepends_markdown_hashes() -> None:
    block = {"type": m.SoMarkBlockType.TITLE.value, "content": "Hello", "title_level": 2}
    assert m.SoMarkParser._block_text(block, "text") == "## Hello"


def test_block_text_title_without_level_returns_plain_content() -> None:
    block = {"type": m.SoMarkBlockType.TITLE.value, "content": "Hello"}  # no title_level
    assert m.SoMarkParser._block_text(block, "text") == "Hello"


def test_block_text_text_strips_whitespace() -> None:
    block = {"type": m.SoMarkBlockType.TEXT.value, "content": "  hi  "}
    assert m.SoMarkParser._block_text(block, "text") == "hi"


# ---------------------------------------------------------------------
# _transfer_to_sections — tuple shape contract
# ---------------------------------------------------------------------


def test_transfer_to_sections_naive_path_returns_2_tuples() -> None:
    """parse_method=None (or anything not in {manual, pipeline}) — naive.py
    consumer — must receive 2-tuples (text, line_tag)."""
    p = _make_parser()

    secs = p._transfer_to_sections(_sample_pages())

    assert all(isinstance(s, tuple) and len(s) == 2 for s in secs), "naive path must emit (text, line_tag) 2-tuples"
    # 7 blocks - 1 cate_item discarded - 1 no-bbox figure skipped = 5 valid
    assert len(secs) == 5


def test_transfer_to_sections_pipeline_path_returns_3_tuples() -> None:
    """parse_method='pipeline' — rag/flow consumer — must receive typed
    3-tuples (text, layout_type, line_tag), mirroring MinerU's contract."""
    p = _make_parser()

    secs = p._transfer_to_sections(_sample_pages(), parse_method="pipeline")

    assert all(isinstance(s, tuple) and len(s) == 3 for s in secs), "pipeline path must emit (text, layout_type, line_tag) 3-tuples"
    # Layout types must reflect block diversity, not collapse to all "text"
    layout_types = {s[1] for s in secs}
    assert layout_types >= {"text", "image", "table", "equation"}, f"expected diverse layout types, got {layout_types}"


def test_transfer_to_sections_naive_image_carries_caption_and_tag() -> None:
    """Image sections on the naive path must carry a unique caption in the
    text field (to avoid chunk-id hash collision across figures) AND embed
    the position tag so tokenize_chunks()->crop() can still recover the
    figure. The pos field is empty by design."""
    p = _make_parser()

    secs = p._transfer_to_sections(_sample_pages())
    image_secs = [s for s in secs if s[1] == ""]

    assert len(image_secs) == 1
    text = image_secs[0][0]
    assert "Figure caption from understanding" in text, "caption must be in text"
    assert "@@" in text and "##" in text, "position tag must be embedded in text"


def test_transfer_to_sections_pipeline_image_keeps_caption_and_typed_position() -> None:
    """On the pipeline path the image block keeps its caption text for semantic
    retrieval and a real (separate) line_tag for crop(poss)."""
    p = _make_parser()

    secs = p._transfer_to_sections(_sample_pages(), parse_method="pipeline")
    image_secs = [s for s in secs if s[1] == "image"]

    assert len(image_secs) == 1
    text, layout, line_tag = image_secs[0]
    assert text == "Figure caption from understanding"
    assert layout == "image"
    assert line_tag.startswith("@@") and line_tag.endswith("##")


def test_transfer_to_sections_discards_cate_item_in_both_modes() -> None:
    p = _make_parser()
    for mode in (None, "pipeline"):
        secs = p._transfer_to_sections(_sample_pages(), parse_method=mode)
        leaked = [s for s in secs if "should be discarded" in (s[0] or "")]
        assert leaked == [], f"cate_item leaked in mode={mode}: {leaked}"


def test_transfer_to_sections_skips_image_block_without_bbox() -> None:
    """No bbox means crop() can't recover anything; emitting an empty section
    would only pollute the chunk stream."""
    p = _make_parser()
    pages = [
        {
            "page_num": 0,
            "page_size": {"w": 600, "h": 800},
            "blocks": [{"type": "figure", "content": "no bbox"}],
        }
    ]
    assert p._transfer_to_sections(pages) == []


def test_transfer_to_sections_keeps_header_footer_when_flagged() -> None:
    """With keep_header_footer=True, header/footer blocks should pass through
    as text sections."""
    p = _make_parser(keep_header_footer=True)
    pages = [
        {
            "page_num": 0,
            "page_size": {"w": 600, "h": 800},
            "blocks": [
                {"type": "header", "content": "doc title", "bbox": [0, 0, 100, 10]},
                {"type": "footer", "content": "page 1", "bbox": [0, 790, 100, 800]},
            ],
        }
    ]
    secs = p._transfer_to_sections(pages)
    texts = [s[0] for s in secs]
    assert any("doc title" in t for t in texts)
    assert any("page 1" in t for t in texts)


# ---------------------------------------------------------------------
# _line_tag format
# ---------------------------------------------------------------------


def test_line_tag_format() -> None:
    """Tag format ``@@<page1based>\\t<x0>\\t<x1>\\t<y0>\\t<y1>##`` is the
    contract that downstream extract_positions() / crop() parse."""
    p = _make_parser()
    bx = {
        "page_idx": 0,
        "bbox": [10, 20, 100, 40],
        "page_size": {"w": 600, "h": 800},
    }
    tag = p._line_tag(bx)

    assert tag.startswith("@@1\t"), "page index must be 1-based"
    assert tag.endswith("##")
    parts = tag.strip("@").strip("#").split("\t")
    assert len(parts) == 5, f"expected 5 tab-separated parts, got {parts}"
    # Absent page_images, _line_tag uses raw bbox coords
    assert float(parts[1]) == 10.0  # x0
    assert float(parts[2]) == 100.0  # x1
    assert float(parts[3]) == 20.0  # y0 (top)
    assert float(parts[4]) == 40.0  # y1 (bottom)


def test_credential_scope_and_quota(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SOMARK_API_KEY", "operator-only")
    model = SoMarkOcrModel({"somark_table_format": "html", "somark_keep_header_footer": "0"}, "test", base_url="https://somark.ai/api/v1")
    assert not model._auth_field()
    assert not model.check_available()[0]
    assert not model.feature_config["keep_header_footer"]
    monkeypatch.setattr(m, "assert_url_is_safe", lambda url: ("somark.ai", "8.8.8.8"))
    response = MagicMock(status_code=200)
    post = MagicMock(return_value=response)
    monkeypatch.setattr(m.requests.Session, "post", staticmethod(post))
    model.api_key = "test"
    response.json.return_value = {"code": 1107, "message": "private-key"}
    assert model.check_available() == (False, "[SoMark] Invalid API key")
    response.json.return_value = {"code": 0, "data": {"remaining_paid_pages": 0}}
    assert not model.check_available()[0]
    response.json.return_value = {"code": 0, "data": {"remaining_free_pages_this_month": 1}}
    assert model.check_available()[0]
    assert post.call_args.kwargs["data"] == {"api_key": "test"}
    assert not post.call_args.kwargs["allow_redirects"]


def test_private_deployment_requires_operator_configuration(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SOMARK_BASE_URL", raising=False)
    parser = m.SoMarkParser("http://127.0.0.1:8100")
    head = MagicMock(return_value=MagicMock(status_code=200))
    monkeypatch.setattr(m.requests.Session, "head", staticmethod(head))
    assert not parser.check_installation()[0] and not head.called
    monkeypatch.setenv("SOMARK_BASE_URL", parser.base_url)
    assert parser.check_installation()[0] and not head.call_args.kwargs["allow_redirects"]


@pytest.mark.parametrize("failure", [False, True])
def test_async_pdf_roundtrip_and_cleanup(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, failure: bool) -> None:
    monkeypatch.setattr(m.tempfile, "tempdir", str(tmp_path))
    model = SoMarkOcrModel({"somark_base_url": "http://localhost:8888"}, "example")
    monkeypatch.setenv("SOMARK_BASE_URL", model.base_url)
    monkeypatch.setattr(m.requests.Session, "head", lambda *args, **kwargs: MagicMock(status_code=200))
    monkeypatch.setattr(m.time, "sleep", lambda _: None)
    sequence = iter(
        [
            {"code": 1124},
            {"code": 0, "data": {"task_id": "a"}},
            {"code": 0, "data": {"status": "RUNNING"}},
            {"code": 0, "data": {"status": "FAILED" if failure else "SUCCESS", "result": {"outputs": {"json": {"pages": _sample_pages()}}}}},
        ]
    )

    def post(url: str, **kwargs: Any) -> Any:
        assert not kwargs["allow_redirects"]
        if url.endswith("/async"):
            assert kwargs["files"]["file"][1].read().startswith(b"%PDF")
            assert "api_key" not in dict(kwargs["data"])
        else:
            assert kwargs["data"] == {"task_id": "a"}
        response = m.requests.Response()
        response.status_code = 200
        response._content = json.dumps(next(sequence)).encode()
        return response

    monkeypatch.setattr(m.requests.Session, "post", staticmethod(post))
    buf = BytesIO()
    Image.new("RGB", (300, 400), "white").save(buf, format="PDF", save_all=True, append_images=[Image.new("RGB", (300, 400), "blue")])
    if failure:
        with pytest.raises(m.SoMarkAPIError, match="FAILED"):
            model.parse_pdf("name.pdf", binary=buf)
    else:
        sections, _ = model.parse_pdf("name.pdf", binary=buf, parse_method="pipeline", from_page=1, to_page=2)
        _, kind, tag = sections[2]
        assert kind == "image" and model.crop(tag) is not None
        assert model.extract_positions(tag)[0][0] == [0]
        assert len(model.page_images) == 1 and model.crop(tag, need_position=True)[1][0][0] == 1
    assert not list(tmp_path.iterdir())


def test_probe_deadline_bounds_polling_and_submission(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    parser = _make_parser()
    post = MagicMock()
    monkeypatch.setattr(m.requests.Session, "post", staticmethod(post))
    with pytest.raises(m.SoMarkAPIError, match="timed out"):
        parser._poll_task("id", stop_at=m.time.monotonic() + 0.5)
    with pytest.raises(m.SoMarkAPIError, match="timed out"):
        parser._submit_task(tmp_path / "unopened.pdf", stop_at=0.0)
    assert not post.called


def test_somark_accepts_verification_and_saved_credentials_with_options() -> None:
    import json

    fields = {"api_key": "key", "somark_base_url": "https://example.invalid", "somark_table_format": "latex"}
    for key in (fields, json.dumps(fields), {"api_key": {"somark_api_key": "key", "somark_table_format": "latex"}}):
        model = SoMarkOcrModel(key, "test", base_url="https://endpoint.invalid")
        assert model.api_key == "key"
        assert model.base_url == "https://endpoint.invalid"
        assert model.element_formats["table"] == "latex"
