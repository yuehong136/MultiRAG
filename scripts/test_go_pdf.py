# /// script
# requires-python = ">=3.12"
# dependencies = ["pypdfium2==5.11.0", "pypdf==6.21.4", "pdfplumber==0.10.4", "reportlab==4.4.7"]
# ///
"""Run the native Go PDF suite against locally generated, non-customer documents."""

import json
import os
import shlex
import subprocess
import sys
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory

import pdfplumber
import pypdfium2_raw
from pypdf import PdfReader, PdfWriter
from pypdf.generic import RectangleObject
from reportlab.lib.pagesizes import A4, letter
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.pdfgen.canvas import Canvas

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "internal/deepdoc/parser/pdf"


def fixtures(directory: Path) -> None:
    pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
    documents = {
        "01_english_simple": [0],
        "02_chinese_simple": [0],
        "03_multipage": [0, 0, 0],
        "06_table_content": [0],
        "07_mixed_content": [0],
        "multi_rotate": [0, 90, 270],
        "17_garbage_layout": [0],
        "18_table_caption": [0],
        "19_multipage_chunk": [0] * 11,
        "scanned": [0],
        "letter_rotate": [90],
        "cropbox_rotate": [90],
        **{f"rotate_{angle}": [angle] for angle in (0, 90, 180, 270)},
    }
    snapshots = directory / "snapshots"
    snapshots.mkdir()
    for name, rotations in documents.items():
        writer = PdfWriter()
        for index, rotation in enumerate(rotations):
            buffer = BytesIO()
            page = Canvas(buffer, pagesize=letter if name == "letter_rotate" else A4, invariant=1)
            if name == "02_chinese_simple":
                page.setFont("STSong-Light", 16)
                page.drawString(72, 750, "中文文档解析测试")
                page.drawString(72, 710, "第一个段落包含文字和数字 123")
                page.drawString(72, 640, "更多内容和第二段文字")
                page.drawString(72, 570, "最后一段用于测试文档布局")
            else:
                page.setFont("Helvetica", 16)
                page.drawString(72, 750, f"Document parsing example {index + 1}")
                page.drawString(72, 710, "This is a test of text extraction and page rendering.")
                page.drawString(72, 670, "The quick brown fox jumps over the lazy dog.")
            if name == "17_garbage_layout":
                page.drawString(72, 580, "(cid:125)(cid:195)(cid:248)(cid:211)")
            if name == "18_table_caption":
                page.drawString(82, 612, "Table 1: Fruits")
            if name in ("06_table_content", "07_mixed_content", "18_table_caption"):
                page.grid([72, 272, 472], [400, 450, 500, 550, 600])
                for row, (label, count) in enumerate([("Name", "Quantity"), ("Apple", "15"), ("Pear", "42"), ("Orange", "18")]):
                    page.drawString(90, 565 - row * 50, label)
                    page.drawString(290, 565 - row * 50, count)
            page.save()
            if name == "scanned":
                import pypdfium2
                from reportlab.lib.utils import ImageReader

                with pypdfium2.PdfDocument(buffer.getvalue()) as pdf:
                    raster = pdf[0].render(scale=2).to_pil().copy()
                buffer = BytesIO()
                page = Canvas(buffer, pagesize=A4, invariant=1)
                page.drawImage(ImageReader(raster), 0, 0, width=A4[0], height=A4[1])
                page.save()
            output = writer.add_page(PdfReader(buffer).pages[0])
            if name == "cropbox_rotate":
                output.cropbox = RectangleObject([30, 20, 575, 832])
            output.rotate(rotation)
        if name == "03_multipage":
            chapter = writer.add_outline_item(title="第一章", page_number=None)
            writer.add_outline_item(title="Details", page_number=1, parent=chapter)
            writer.add_outline_item(title="Appendix", page_number=2)
        path = directory / f"{name}.pdf"
        writer.write(path)
        with pdfplumber.open(path) as pdf:
            chars = [[{key: char[key] for key in ("text", "fontname", "size", "x0", "x1", "top", "bottom", "page_number")} for char in page.chars] for page in pdf.pages]
            (snapshots / f"{name}.json").write_text(json.dumps({"stages": {"__images__": {"page_chars": chars}}}))


def main() -> None:
    os.chdir(ROOT)
    tags = "pdf_native"
    if sys.argv[1:2] == ["--integration"]:
        sys.argv.pop(1)
        tags += ",integration"
        if not os.environ.get("OSSDEEPDOC_URL"):
            raise RuntimeError("Set OSSDEEPDOC_URL to the test service")
        os.environ["DEEPDOC_URL"] = os.environ["OSSDEEPDOC_URL"]
    lib = Path(pypdfium2_raw.__file__).parent
    if not any(lib.glob("libpdfium.*")):
        raise RuntimeError("Native PDF tests require a Linux or macOS pypdfium2 wheel")
    # Use the installer from go.mod. Never evaluate its shell output.
    command = ["go", "run", "github.com/yfedoseev/pdf_oxide/go/cmd/install", "-version", "0.3.67"]
    if directory := os.environ.get("PDF_OXIDE_DIR"):
        command.extend(["-dir", directory])
    install = subprocess.check_output(command, text=True)
    flags = next(line for line in install.splitlines() if line.startswith("export CGO_LDFLAGS="))
    linker = shlex.split(flags)[1].removeprefix("CGO_LDFLAGS=")
    env = dict(os.environ, CGO_ENABLED="1", CGO_LDFLAGS=f"{linker} -L{lib} -lpdfium -Wl,-rpath,{lib}")
    wrapper: list[str] = []
    if sys.platform == "darwin":
        wrapper = ["-exec", f"env DYLD_LIBRARY_PATH={lib}"]
    target = ROOT / PACKAGE / "testdata" / "pdfs"
    target.parent.mkdir(exist_ok=True)
    with TemporaryDirectory() as tmp:
        fixtures(Path(tmp))
        target.symlink_to(tmp, target_is_directory=True)
        try:
            subprocess.run(["go", "test", "-race", "-count=1", "-tags", tags, *wrapper, *sys.argv[1:], f"./{PACKAGE}/..."], check=True, env=env)
        finally:
            target.unlink()


if __name__ == "__main__":
    main()
