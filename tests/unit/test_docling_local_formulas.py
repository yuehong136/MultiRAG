from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from deepdoc.parser import docling_parser


@pytest.mark.parametrize(("setting", "enabled"), [(None, False), ("YeS", True), ("0", False)])
def test_local_docling_formula_sections(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, setting: str | None, enabled: bool) -> None:
    monkeypatch.delenv("DOCLING_SERVER_URL", raising=False)
    monkeypatch.delenv("DOCLING_FORMULA_ENRICHMENT", raising=False)
    if setting:
        monkeypatch.setenv("DOCLING_FORMULA_ENRICHMENT", setting)
    parent = SimpleNamespace(cref="#/body")
    prov = SimpleNamespace(page_no=2, bbox=SimpleNamespace(l=1, t=2, r=3, b=4))
    doc = SimpleNamespace(
        texts=[
            SimpleNamespace(parent=parent, label="text", text="First"),
            SimpleNamespace(label="formula", text="", orig=" x+y ", prov=[prov]),
            SimpleNamespace(label="formula", text="  ", orig=""),
            SimpleNamespace(label="formula", text="x²", orig="unused"),
            SimpleNamespace(parent=parent, label="text", text="Last"),
        ]
    )
    options = []

    def converter(**kwargs: Any) -> SimpleNamespace:
        if kwargs:
            options.append(kwargs["format_options"]["pdf"].pipeline_options.do_formula_enrichment)
        return SimpleNamespace(convert=lambda path: SimpleNamespace(document=doc))

    monkeypatch.setattr(docling_parser, "DocumentConverter", converter)
    monkeypatch.setattr(docling_parser, "InputFormat", SimpleNamespace(PDF="pdf"))
    monkeypatch.setattr(docling_parser, "PdfPipelineOptions", SimpleNamespace)
    monkeypatch.setattr(docling_parser, "PdfFormatOption", SimpleNamespace)
    monkeypatch.setattr(docling_parser, "extract_pdf_outlines", lambda *_: [])
    parser = docling_parser.DoclingParser()
    monkeypatch.setattr(parser, "__images__", lambda *_args, **_kwargs: None)
    sections, tables = parser.parse_pdf("formulas.pdf", binary=b"pdf", output_dir=str(tmp_path), parse_method="pipeline")
    assert options == [enabled]
    assert sections == [("First", "text", ""), ("x+y", "equation", "@@2\t1.0\t3.0\t2.0\t4.0##"), ("x²", "equation", ""), ("Last", "text", "")]
    assert tables == []
    assert not list(tmp_path.iterdir())
