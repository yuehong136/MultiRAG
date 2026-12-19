from collections.abc import Sequence
from io import BytesIO
from os import PathLike, fspath
from typing import Any

from pypdf import PdfReader as pdf2_read
from pypdf import PdfWriter
from pypdf.generic import Destination

from core.nlp import find_codec


def get_text(fnm: str, binary=None) -> str:
    txt = ""
    if binary is not None:
        encoding = find_codec(binary)
        txt = binary.decode(encoding, errors="ignore")
    else:
        with open(fnm, encoding="utf-8") as f:
            while True:
                line = f.readline()
                if not line:
                    break
                txt += line

    if not txt.strip():
        raise ValueError("File content is empty")

    return txt


def _pdf_input(source: str | PathLike[str] | bytes | BytesIO) -> str | BytesIO:
    if isinstance(source, bytes):
        return BytesIO(source)
    return source if isinstance(source, BytesIO) else fspath(source)


def extract_pdf_outlines(source: str | PathLike[str] | bytes | BytesIO) -> list[tuple[str, int, int]]:
    try:
        with pdf2_read(_pdf_input(source)) as pdf:
            outlines: list[tuple[str, int, int]] = []

            def dfs(nodes: Sequence[Destination | list[Any]], depth: int) -> None:
                for node in nodes:
                    if isinstance(node, list):
                        dfs(node, depth + 1)
                    else:
                        # A grouping bookmark may have no destination. Match PDFium's
                        # first-page fallback and keep its children and siblings.
                        page_index = pdf.get_destination_page_number(node)
                        page = page_index + 1 if page_index is not None and page_index >= 0 else 1
                        outlines.append((str(node["/Title"]), depth, page))

            dfs(pdf.outline, 0)
            return outlines
    except Exception:
        return []


def slice_pdf_pages(source: str | PathLike[str] | bytes | BytesIO, page_from: int, page_to: int) -> bytes | None:
    """Return the selected PDF bytes, or None when the source already covers the range."""
    with pdf2_read(_pdf_input(source)) as reader:
        stop = min(page_to, len(reader.pages))
        if not 0 <= page_from < stop:
            raise ValueError(f"Empty or invalid PDF page range: {page_from}:{page_to}")
        if page_from == 0 and stop == len(reader.pages):
            return None
        with PdfWriter() as writer, BytesIO() as buffer:
            writer.append(reader, pages=(page_from, stop), import_outline=False)
            writer.write(buffer)
            return buffer.getvalue()
