from io import BytesIO
from os import PathLike

from pypdf import PdfReader as pdf2_read
from pypdf import PdfWriter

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


def extract_pdf_outlines(source):
    try:
        with pdf2_read(source if isinstance(source, str) else BytesIO(source)) as pdf:
            outlines = []

            def dfs(nodes, depth):
                for node in nodes:
                    if isinstance(node, list):
                        dfs(node, depth + 1)
                    else:
                        outlines.append((node["/Title"], depth, pdf.get_destination_page_number(node) + 1))

            dfs(pdf.outline, 0)
            return outlines
    except Exception:
        return []


def slice_pdf_pages(source: str | PathLike[str] | bytes | BytesIO, page_from: int, page_to: int) -> bytes | None:
    """Return the selected PDF bytes, or None when the source already covers the range."""
    with pdf2_read(BytesIO(source) if isinstance(source, bytes) else source) as reader:
        stop = min(page_to, len(reader.pages))
        if not 0 <= page_from < stop:
            raise ValueError(f"Empty or invalid PDF page range: {page_from}:{page_to}")
        if page_from == 0 and stop == len(reader.pages):
            return None
        with PdfWriter() as writer, BytesIO() as buffer:
            writer.append(reader, pages=(page_from, stop), import_outline=False)
            writer.write(buffer)
            return buffer.getvalue()
