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
