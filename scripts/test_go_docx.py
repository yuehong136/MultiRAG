# /// script
# requires-python = ">=3.13"
# dependencies = ["python-docx==1.2.0", "pillow==13.0.0"]
# ///
"""Run the native DOCX parity suite with disposable python-docx fixtures."""

import json
import os
import subprocess
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from docx import Document
from docx.document import Document as WordDocument
from docx.table import Table
from PIL import Image


def write_case(root: Path, name: str, doc: WordDocument) -> None:
    path = root / f"{name}.docx"
    doc.save(str(path))
    blocks: list[dict[str, Any]] = []
    for block in Document(str(path)).iter_inner_content():
        if isinstance(block, Table):
            blocks.append({"type": "table", "rows": [[cell.text for cell in row.cells] for row in block.rows]})
        else:
            blocks.append({"type": "paragraph", "text": block.text, "style": block.style.name if block.style else ""})
    (root / f"{name}_blocks.json").write_text(json.dumps(blocks, ensure_ascii=False), encoding="utf-8")


def make_fixtures(root: Path) -> None:
    write_case(root, "empty", Document())
    doc = Document()
    doc.add_paragraph("First line.").add_run(" 第二句。")
    doc.add_paragraph("Last line.")
    write_case(root, "simple_text", doc)
    doc = Document()
    for index, title in enumerate(("Chapter 1", "Section 1.1", "Chapter 2")):
        doc.add_heading(title, level=2 if index == 1 else 1)
        doc.add_paragraph(title + " content.")
    doc.add_paragraph("End.")
    write_case(root, "multi_section", doc)
    doc = Document()
    for level in range(1, 6):
        doc.add_heading(f"Heading {level}", level=level)
    write_case(root, "nested_headings", doc)
    for caption in (True, False):
        doc = Document()
        doc.add_paragraph("Figure 1" if caption else "Products", style="Caption" if caption else "Normal")
        doc.add_paragraph("Table below")
        rows = [["A", "B"], ["1", "2"]] if caption else [["Product", "Count"], ["Tea", "1"], ["Coffee", "2"]]
        table = doc.add_table(rows=len(rows), cols=2)
        for row, values in zip(table.rows, rows, strict=True):
            for cell, text in zip(row.cells, values, strict=True):
                cell.text = text
        doc.add_paragraph("Table 1" if caption else "End.", style="Caption" if caption else "Normal")
        write_case(root, "with_caption" if caption else "with_table", doc)
    doc = Document()
    doc.add_paragraph("Before the image.")
    png = BytesIO()
    Image.new("RGB", (8, 4), "navy").save(png, format="PNG")
    doc.add_picture(png)
    doc.add_paragraph("After the image.")
    write_case(root, "with_image", doc)


def main() -> None:
    with TemporaryDirectory(prefix="multirag-docx-") as folder:
        make_fixtures(Path(folder))
        subprocess.run(
            ["bash", "build.sh", "--test-integration", "--", "-race", "-v", "./internal/deepdoc/parser/docx"],
            cwd=Path(__file__).resolve().parents[1],
            env={**os.environ, "MULTIRAG_GO_BUILD_TAGS": "office_oxide", "MULTIRAG_DOCX_FIXTURES": folder},
            check=True,
        )


if __name__ == "__main__":
    main()
