"""Pipeline nodes load saved families without exposing the old envelope on the wire."""

from copy import deepcopy
from typing import Any

import pytest

from core.flow.parser.parser import ParserParam, _pdf_method


def test_top_level_family_replaces_saved_setup_without_mutating_graph() -> None:
    config: dict[str, Any] = {
        "setups": {"pdf": {"parse_method": "old", "lang": "English", "remove_toc": True}, "audio": {"llm_id": "east"}},
        "pdf": {"output_format": "markdown", "remove_toc": False, "suffix": ["pdf"]},
        "video": {"llm_id": "vision", "prompt": "description"},
        "outputs": {"json": {"type": "Array<Object>"}},
    }
    original = deepcopy(config)
    param = ParserParam().update(config)
    param.check()
    pdf = param.setups["pdf"]
    assert pdf["parse_method"] == "deepdoc" and pdf["lang"] == "Chinese"
    assert pdf["remove_toc"] is False and pdf["output_format"] == "markdown"
    assert param.setups["audio"]["vlm"] == {"llm_id": "east"}
    assert param.setups["video"]["vlm"] == {"llm_id": "vision"}
    assert param.setups["video"]["prompt"] == "description"
    assert "outputs" not in param.setups
    wire = param.as_dict()
    assert "setups" not in wire
    assert wire["pdf"] == pdf
    restored = ParserParam().update(wire)
    restored.check()
    assert restored.setups == param.setups
    pdf["suffix"].append("private")
    assert original == config
    assert ParserParam().setups["pdf"]["suffix"] == ["pdf"]


@pytest.mark.parametrize(("layout", "expected"), [(" mInERu ", "mineru"), ("MinerU-v2", "mineru"), ("scan@MINERU:remote", "mineru"), ("Plain Text", "plain_text"), ("tenant-vision", "tenant-vision")])
def test_pdf_layout_does_not_inherit_a_conflicting_default_method(layout: str, expected: str) -> None:
    param = ParserParam().update({"pdf": {"layout_recognizer": layout}})
    param.check()
    assert _pdf_method(param.setups["pdf"]) == expected


@pytest.mark.parametrize("conf", [{"pdf": "plain"}, {"setups": False}, {"setups": {"docx": None}}, {"pdf": {"output_format": "bad"}}])
def test_invalid_parser_families_rejected(conf: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        ParserParam().update(conf).check()


def test_spreadsheet_tsv_default_and_explicit_suffix() -> None:
    assert "tsv" in ParserParam().setups["spreadsheet"]["suffix"]
    assert ParserParam().update({"spreadsheet": {"suffix": ["xlsx"]}}).setups["spreadsheet"]["suffix"] == ["xlsx"]


@pytest.mark.parametrize("method", ["DeepDoc", "PLAIN_TEXT", "Plain Text", "MinerU", "Docling", "OpenDataLoader", "tcadp", "TCADP Parser", "PaddleOCR", "SoMark"])
def test_named_pdf_and_image_ocr_do_not_need_vision_language(method: str) -> None:
    param = ParserParam().update({"pdf": {"parse_method": method, "lang": ""}, "image": {"parse_method": "ocr", "lang": ""}})
    param.check()
    ParserParam().update(param.as_dict()).check()


@pytest.mark.parametrize(
    ("config", "message"),
    [
        ({"pdf": {"parse_method": ""}}, "parse method abnormal. does not support empty value"),
        ({"pdf": {"parse_method": 42}}, "parse method abnormal. expected a string"),
        ({"pdf": {"layout_recognizer": True}}, "parse method abnormal. expected a string"),
        ({"pdf": {"parse_method": "private-model", "lang": "  "}}, "PDF VLM language does not support empty value"),
        ({"setups": {"pdf": {"layout_recognizer": "private-model", "lang": ""}}}, "PDF VLM language does not support empty value"),
        ({"pdf": {"parse_method": "private-model", "lang": {"value": "en"}}}, "PDF VLM language does not support empty value"),
        ({"image": {"parse_method": "private-model", "lang": " "}}, "image VLM language does not support empty value"),
        ({"image": {"parse_method": "private-model", "lang": 1}}, "image VLM language does not support empty value"),
    ],
)
def test_merged_parser_settings_reject_invalid_methods_and_languages(config: dict[str, Any], message: str) -> None:
    with pytest.raises(ValueError) as exc_info:
        ParserParam().update(config).check()
    assert str(exc_info.value) == message
    assert "private-model" not in str(exc_info.value)
