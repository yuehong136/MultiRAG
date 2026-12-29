from __future__ import annotations

import html
import json
import logging
import math
import os
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from enum import Enum
from io import BytesIO
from os import PathLike
from pathlib import Path
from typing import Any

import pdfplumber
from PIL import Image

from common import model_http
from common.constants import MAXIMUM_PAGE_NUMBER

try:
    from deepdoc.parser.pdf_parser import RAGFlowPdfParser
except Exception:

    class RAGFlowPdfParser:
        pass


from deepdoc.parser.utils import extract_pdf_outlines, slice_pdf_pages


class OpenDataLoaderContentType(str, Enum):
    IMAGE = "image"
    TABLE = "table"
    TEXT = "text"
    EQUATION = "equation"


@dataclass
class _BBox:
    page_no: int
    x0: float
    y0: float
    x1: float
    y1: float


_TEXT_TYPES = {"heading", "title", "paragraph", "text", "list", "list_item", "caption"}
_TABLE_TYPES = {"table"}
_IMAGE_TYPES = {"image", "picture", "figure"}
_FORMULA_TYPES = {"formula", "equation"}

Position = tuple[list[int], float, float, float, float]
CropPosition = tuple[int, float, float, float, float]
Section = tuple[str, ...]
TablePayload = tuple[tuple[Image.Image | None, str | list[str]], list[CropPosition] | str]
ParseResult = tuple[list[Section], list[TablePayload]]


def _as_float(value: Any) -> float | None:
    try:
        parsed = float(value)
        return parsed if math.isfinite(parsed) else None
    except (TypeError, ValueError, OverflowError):
        return None


def _bbox_from_element(el: dict[str, Any]) -> _BBox | None:
    bb = el.get("bounding box") or el.get("bounding_box") or el.get("bbox")
    pn = el.get("page number")
    if pn is None:
        pn = el.get("page_number")
    if pn is None:
        pn = el.get("page")
    if bb is None or pn is None:
        return None
    if not isinstance(bb, (list, tuple)) or len(bb) < 4:
        return None
    coords = [_as_float(x) for x in bb[:4]]
    if any(c is None for c in coords):
        return None
    try:
        page_no = int(pn)
    except Exception:
        return None
    # OpenDataLoader emits [left, bottom, right, top] in PDF points.
    left, bottom, right, top = coords
    x0, x1 = min(left, right), max(left, right)
    y0, y1 = min(bottom, top), max(bottom, top)
    return _BBox(page_no=page_no, x0=x0, y0=y0, x1=x1, y1=y1)


def _iter_elements(node: Any) -> Iterable[dict[str, Any]]:
    if isinstance(node, dict):
        if "type" in node and any(key in node for key in ("content", "text", "cells", "table_cells", "html", "html_content")):
            yield node
        for v in node.values():
            yield from _iter_elements(v)
    elif isinstance(node, list):
        for item in node:
            yield from _iter_elements(item)


def _element_text(el: dict[str, Any]) -> str:
    content = el.get("content")
    if isinstance(content, str):
        return content
    text = el.get("text")
    if isinstance(text, str):
        return text
    # tables may expose cells; join row-wise if needed
    cells = el.get("cells")
    if isinstance(cells, list):
        rows: dict[int, list[str]] = {}
        for c in cells:
            if not isinstance(c, dict):
                continue
            raw_row = c.get("row")
            if raw_row is None:
                raw_row = c.get("row_index")
            try:
                row = int(raw_row) if raw_row is not None else 0
            except (TypeError, ValueError, OverflowError):
                row = 0
            rows.setdefault(row, []).append(str(c.get("content") or c.get("text") or ""))
        return "\n".join(" | ".join(v) for _, v in sorted(rows.items()))
    return ""


def _element_html(el: dict[str, Any]) -> str:
    for key in ("html", "html_content"):
        value = el.get(key)
        if isinstance(value, str) and value.strip():
            return value
    cells = el.get("table_cells")
    if not isinstance(cells, list) or not cells:
        return ""
    try:
        rows, cols = int(el["num_rows"]), int(el["num_cols"])
    except (KeyError, TypeError, ValueError, OverflowError):
        return ""
    # Index only actual cells. Remote dimensions and spans must never control
    # a dense allocation or a walk over empty coordinates.
    grid: dict[int, dict[int, tuple[int, int, str]]] = {}
    for cell in cells:
        if not isinstance(cell, dict):
            continue
        try:
            row = int(cell.get("start_row_offset_idx") or 0)
            col = int(cell.get("start_col_offset_idx") or 0)
            row_span = max(1, int(cell.get("row_span") or 1))
            col_span = max(1, int(cell.get("col_span") or 1))
        except (TypeError, ValueError, OverflowError):
            continue
        if 0 <= row < rows and 0 <= col < cols:
            value = cell.get("text")
            text = html.escape(str(value) if value is not None else "")
            grid.setdefault(row, {})[col] = (min(rows - row, row_span), min(cols - col, col_span), text)
    if not grid:
        return ""
    rendered = []
    occupied: list[tuple[int, int, int]] = []
    for row, items in sorted(grid.items()):
        occupied = [span for span in occupied if row < span[0]]
        parts = []
        next_col = 0
        for col, (row_span, col_span, text) in sorted(items.items()):
            if col < next_col or any(left <= col < right for _, left, right in occupied):
                continue
            attrs = ""
            if row_span > 1:
                attrs += f' rowspan="{row_span}"'
                occupied.append((row + row_span, col, col + col_span))
            if col_span > 1:
                attrs += f' colspan="{col_span}"'
            next_col = col + col_span
            parts.append(f"<td{attrs}>{text}</td>")
        rendered.append("<tr>" + "".join(parts) + "</tr>")
    return "<table>" + "".join(rendered) + "</table>"


def _extract_docling_prov(item: dict[str, Any], page_heights: dict[int, float] | None = None) -> tuple[int | None, list[float] | None]:
    prov = item.get("prov")
    if not isinstance(prov, list) or not prov or not isinstance(prov[0], dict):
        return None, None
    box = prov[0].get("bbox")
    page = _as_float(prov[0].get("page_no"))
    if not isinstance(box, dict) or page is None or page < 1 or not page.is_integer():
        return None, None
    left, top, right, bottom = (_as_float(box.get(key)) for key in ("l", "t", "r", "b"))
    if left is None or top is None or right is None or bottom is None:
        return None, None
    page_no = int(page)
    height = (page_heights or {}).get(page_no)
    if height is not None and str(box.get("coord_origin", "TOPLEFT")).upper() != "BOTTOMLEFT":
        top, bottom = height - top, height - bottom
    return page_no, [left, bottom, right, top]


def _normalize_docling_response(doc: dict[str, Any], page_heights: dict[int, float] | None = None) -> list[dict[str, Any]]:
    """Adapt the structured conversion result to the existing element/crop path."""
    elements = []
    for collection in ("texts", "tables", "pictures"):
        items = doc.get(collection)
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            data = item.get("data")
            if not isinstance(data, dict):
                data = item
            if collection == "texts":
                label = str(item.get("label") or "text").lower()
                if label in {"page_header", "page_footer"}:
                    continue
                element: dict[str, Any] = {"type": label, "text": item.get("text", "")}
            elif collection == "tables":
                element = {"type": "table"}
                for key in ("table_cells", "num_rows", "num_cols", "html", "html_content", "cells", "text"):
                    if key in data or key in item:
                        element[key] = data.get(key, item.get(key))
            else:
                element = {"type": "picture", "content": data.get("description") or item.get("caption", "")}
            page_no, bounds = _extract_docling_prov(item, page_heights)
            if page_no is not None and bounds is not None:
                element.update(page_number=page_no, bounding_box=bounds)
            elements.append(element)
    return elements


class OpenDataLoaderParser(RAGFlowPdfParser):
    def __init__(self) -> None:
        self.logger = logging.getLogger(self.__class__.__name__)
        self.page_images: list[Image.Image] = []
        self.page_from = 0
        self.page_to = 10_000
        self.outlines = []
        self.api_url = os.environ.get("OPENDATALOADER_APISERVER", "").rstrip("/")
        self.api_key = os.environ.get("OPENDATALOADER_API_KEY", "").strip()
        try:
            self.timeout = int(os.environ.get("OPENDATALOADER_TIMEOUT", "600") or "600")
        except ValueError:
            self.logger.warning("[OpenDataLoader] Invalid OPENDATALOADER_TIMEOUT, falling back to 600s")
            self.timeout = 600

    def check_installation(self) -> bool:
        """Return True when the OpenDataLoader service is reachable."""
        if not self.api_url:
            self.logger.warning("[OpenDataLoader] OPENDATALOADER_APISERVER is not set. Start the opendataloader service and set the env var.")
            return False
        try:
            headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
            resp = model_http.get(f"{self.api_url}/health", allow_private=model_http.configured_endpoint(self.api_url, os.getenv("OPENDATALOADER_APISERVER")), timeout=5, headers=headers)
            if resp.status_code == 200:
                return True
            self.logger.warning("[OpenDataLoader] Health check returned %s", resp.status_code)
            return False
        except Exception as exc:
            self.logger.warning("[OpenDataLoader] Health check failed: %s", type(exc).__name__)
            return False

    def __images__(
        self,
        fnm: str | PathLike[str] | BytesIO | bytes,
        zoomin: int = 1,
        page_from: int = 0,
        page_to: int = MAXIMUM_PAGE_NUMBER,
        callback: Callable[..., Any] | None = None,
    ) -> None:
        self.page_from = page_from
        self.page_to = page_to
        bytes_io = None
        try:
            if not isinstance(fnm, (str, PathLike)):
                bytes_io = fnm if isinstance(fnm, BytesIO) else BytesIO(fnm)
            opener = pdfplumber.open(fnm) if isinstance(fnm, (str, PathLike)) else pdfplumber.open(bytes_io)
            with opener as pdf:
                pages = pdf.pages[page_from:page_to]
                self.page_images = [p.to_image(resolution=72 * zoomin, antialias=True).original for p in pages]
        except Exception as e:
            self.page_images = []
            self.logger.exception(e)
        finally:
            if bytes_io:
                bytes_io.close()

    def _make_line_tag(self, bbox: _BBox) -> str:
        if bbox is None:
            return ""
        # Guard: only emit a crop tag when the page was actually rendered.
        if not self.page_images or bbox.page_no <= 0 or len(self.page_images) < bbox.page_no:
            return ""
        width, page_height = self.page_images[bbox.page_no - 1].size
        x0, x1 = max(0.0, bbox.x0), min(width, bbox.x1)
        top = max(0.0, page_height - bbox.y1)
        bott = min(page_height, page_height - bbox.y0)
        if x1 <= x0 or bott <= top:
            return ""
        return f"@@{bbox.page_no}\t{x0:.1f}\t{x1:.1f}\t{top:.1f}\t{bott:.1f}##"

    @staticmethod
    def extract_positions(txt: str) -> list[Position]:
        poss: list[Position] = []
        for tag in re.findall(r"@@[0-9-]+\t[0-9.\t]+##", txt):
            pn, left, right, top, bottom = tag.strip("#").strip("@").split("\t")
            left, right, top, bottom = float(left), float(right), float(top), float(bottom)
            poss.append(([int(p) - 1 for p in pn.split("-")], left, right, top, bottom))
        return poss

    def crop(
        self,
        text: str,
        ZM: int = 1,
        need_position: bool = False,
    ) -> Image.Image | tuple[Image.Image | None, list[CropPosition] | None] | None:
        if not self.page_images:
            return (None, None) if need_position else None
        imgs = []
        poss = self.extract_positions(text)
        if not poss:
            return (None, None) if need_position else None
        # Drop positions whose page indices fall outside the rendered range.
        max_page = len(self.page_images) - 1
        poss = [p for p in poss if all(0 <= pn <= max_page for pn in p[0])]
        if not poss:
            return (None, None) if need_position else None
        GAP = 6
        pos = poss[0]
        poss.insert(0, ([pos[0][0]], pos[1], pos[2], max(0, pos[3] - 120), max(pos[3] - GAP, 0)))
        pos = poss[-1]
        poss.append(([pos[0][-1]], pos[1], pos[2], min(self.page_images[pos[0][-1]].size[1], pos[4] + GAP), min(self.page_images[pos[0][-1]].size[1], pos[4] + 120)))
        positions: list[CropPosition] = []
        for ii, (pns, left, right, top, bottom) in enumerate(poss):
            if bottom <= top:
                bottom = top + 4
            img0 = self.page_images[pns[0]]
            x0, y0, x1, y1 = int(left), int(top), int(right), int(min(bottom, img0.size[1]))
            crop0 = img0.crop((x0, y0, x1, y1))
            imgs.append(crop0)
            if 0 < ii < len(poss) - 1:
                positions.append((pns[0] + self.page_from, float(x0), float(x1), float(y0), float(y1)))
            remain_bottom = bottom - img0.size[1]
            for pn in pns[1:]:
                if remain_bottom <= 0:
                    break
                page = self.page_images[pn]
                x0, y0, x1, y1 = int(left), 0, int(right), int(min(remain_bottom, page.size[1]))
                cimgp = page.crop((x0, y0, x1, y1))
                imgs.append(cimgp)
                if 0 < ii < len(poss) - 1:
                    positions.append((pn + self.page_from, float(x0), float(x1), float(y0), float(y1)))
                remain_bottom -= page.size[1]
        if not imgs:
            return (None, None) if need_position else None
        height = sum(i.size[1] + GAP for i in imgs)
        width = max(i.size[0] for i in imgs)
        pic = Image.new("RGB", (width, int(height)), (245, 245, 245))
        h = 0
        for ii, img in enumerate(imgs):
            if ii == 0 or ii + 1 == len(imgs):
                img = img.convert("RGBA")
                overlay = Image.new("RGBA", img.size, (0, 0, 0, 0))
                overlay.putalpha(128)
                img = Image.alpha_composite(img, overlay).convert("RGB")
            pic.paste(img, (0, int(h)))
            h += img.size[1] + GAP
        return (pic, positions) if need_position else pic

    def _cropout_region(self, bbox: _BBox, zoomin: int = 1) -> tuple[Image.Image | None, list[CropPosition] | str]:
        if not self.page_images:
            return None, ""
        idx = bbox.page_no - 1
        if idx < 0 or idx >= len(self.page_images):
            return None, ""
        page_img = self.page_images[idx]
        W, H = page_img.size
        x0, y0 = max(0.0, bbox.x0), max(0.0, H - bbox.y1)
        x1, y1 = min(float(W), bbox.x1), min(float(H), H - bbox.y0)
        if int(x1) <= int(x0) or int(y1) <= int(y0):
            return None, ""
        try:
            crop = page_img.crop((int(x0), int(y0), int(x1), int(y1))).convert("RGB")
        except Exception:
            return None, ""
        pos = (self.page_from + idx, x0, x1, y0, y1)
        return crop, [pos]

    def _classify(self, el_type: str) -> str:
        t = (el_type or "").lower()
        if t in _TABLE_TYPES:
            return OpenDataLoaderContentType.TABLE.value
        if t in _IMAGE_TYPES:
            return OpenDataLoaderContentType.IMAGE.value
        if t in _FORMULA_TYPES:
            return OpenDataLoaderContentType.EQUATION.value
        # Preserve the original structural type (heading, title, paragraph,
        # list, caption, …) so downstream parsers can apply heading/title heuristics.
        return t if t else OpenDataLoaderContentType.TEXT.value

    def _transfer_from_json(self, root: Any, parse_method: str) -> ParseResult:
        sections: list[Section] = []
        tables: list[TablePayload] = []
        for el in _iter_elements(root):
            el_type = self._classify(el.get("type", ""))
            bbox = _bbox_from_element(el)
            tag = self._make_line_tag(bbox) if bbox else ""

            if el_type == OpenDataLoaderContentType.TABLE.value:
                html = _element_html(el) or _element_text(el)
                if not html.strip():
                    continue
                img = None
                positions = ""
                if bbox:
                    img, positions = self._cropout_region(bbox)
                tables.append(((img, html), positions if positions else ""))
                continue

            if el_type == OpenDataLoaderContentType.IMAGE.value:
                img = None
                positions = ""
                if bbox:
                    img, positions = self._cropout_region(bbox)
                caption = _element_text(el)
                tables.append(((img, [caption] if caption else [""]), positions if positions else ""))
                continue

            text = _element_text(el).strip()
            if not text:
                continue
            if parse_method in {"manual", "pipeline"}:
                sections.append((text, el_type, tag))
            elif parse_method == "paper":
                sections.append((text + tag, el_type))
            else:
                sections.append((text, tag))
        return sections, tables

    @staticmethod
    def _sections_from_markdown(md: str, parse_method: str) -> list[Section]:
        txt = (md or "").strip()
        if not txt:
            return []
        if parse_method in {"manual", "pipeline"}:
            return [(txt, OpenDataLoaderContentType.TEXT.value, "")]
        if parse_method == "paper":
            return [(txt, OpenDataLoaderContentType.TEXT.value)]
        return [(txt, "")]

    def parse_pdf(
        self,
        filepath: str | PathLike[str],
        binary: BytesIO | bytes | None = None,
        callback: Callable[..., Any] | None = None,
        *,
        parse_method: str = "raw",
        hybrid: str | None = None,
        image_output: str | None = None,
        sanitize: bool | None = None,
        page_from: int = 0,
        page_to: int = MAXIMUM_PAGE_NUMBER,
    ) -> ParseResult:
        if isinstance(binary, BytesIO):
            binary = binary.getvalue()
        source = binary if binary is not None else filepath
        self.outlines = extract_pdf_outlines(source)
        if page_from or page_to != MAXIMUM_PAGE_NUMBER:
            selected_pdf = slice_pdf_pages(source, page_from, page_to)
            if selected_pdf is not None:
                binary = selected_pdf

        if not self.api_url:
            raise RuntimeError("[OpenDataLoader] OPENDATALOADER_APISERVER is not configured. Please start the opendataloader service and set the env var.")

        # Render page images locally — used by _make_line_tag() and crop().
        # The image rendering stays on the RAGFlow host; only the Java conversion
        # runs inside the opendataloader service container.
        try:
            if binary is not None:
                self.__images__(binary, zoomin=1)
            else:
                self.__images__(str(filepath), zoomin=1)
        except Exception as e:
            self.logger.warning(f"[OpenDataLoader] render pages failed: {e}")

        self.page_from = page_from

        page_heights = {i + 1: float(img.size[1]) for i, img in enumerate(self.page_images) if img is not None}

        # Read PDF bytes for the multipart upload
        if binary is not None:
            pdf_bytes = binary
        else:
            with open(filepath, "rb") as fh:
                pdf_bytes = fh.read()

        filename = Path(str(filepath)).name or "input.pdf"

        if callback:
            callback(0.1, f"[OpenDataLoader] Sending '{filename}' to service")

        form_data: dict[str, str] = {"to_formats": '["json", "md"]'}
        if hybrid:
            form_data["hybrid"] = hybrid
        if image_output:
            form_data["image_output"] = image_output
        if sanitize is not None:
            form_data["sanitize"] = "true" if sanitize else "false"

        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        last_exc: Exception | None = None
        for attempt in range(1, 4):
            try:
                self.logger.info("[OpenDataLoader] POST /v1/convert/file (attempt %d)", attempt)
                resp = model_http.post(
                    url=f"{self.api_url}/v1/convert/file",
                    allow_private=model_http.configured_endpoint(self.api_url, os.getenv("OPENDATALOADER_APISERVER")),
                    files={"files": (filename, pdf_bytes, "application/pdf")},
                    data=form_data,
                    headers=headers,
                    timeout=self.timeout,
                )
                if 300 <= resp.status_code < 400:
                    raise ValueError("OpenDataLoader redirect rejected")
                resp.raise_for_status()
                result = resp.json()
                break
            except Exception as exc:
                last_exc = exc
                self.logger.warning("[OpenDataLoader] attempt %d failed: %s", attempt, type(exc).__name__)
        else:
            raise RuntimeError(f"[OpenDataLoader] service call failed after 3 attempts: {type(last_exc).__name__}") from None

        if callback:
            callback(0.7, "[OpenDataLoader] Processing response")

        json_doc = None
        md_text = None
        if isinstance(result, dict):
            if str(result.get("status", "")).lower() in {"failed", "failure", "error"}:
                raise RuntimeError("[OpenDataLoader] Document conversion failed")
            document = result.get("document")
            if not isinstance(document, dict):
                document = {}
            inner = document.get("json_content")
            if isinstance(inner, str):
                try:
                    inner = json.loads(inner)
                except ValueError:
                    self.logger.warning("[OpenDataLoader] Invalid json_content; checking fallback formats")
                    inner = None
            for candidate in (inner, document, result):
                if isinstance(candidate, dict) and any(isinstance(candidate.get(name), list) for name in ("texts", "tables", "pictures")):
                    json_doc = _normalize_docling_response(candidate, page_heights)
                    break
            if json_doc is None:
                json_doc = result.get("json_doc")
            md_text = document.get("md_content") or result.get("md_text")
        elif isinstance(result, str):
            md_text = result

        sections: list[Section] = []
        tables: list[TablePayload] = []
        if json_doc is not None:
            sections, tables = self._transfer_from_json(json_doc, parse_method=parse_method)
        if not sections and not tables and isinstance(md_text, str) and md_text.strip():
            sections = self._sections_from_markdown(md_text, parse_method=parse_method)

        if not sections and not tables:
            raise RuntimeError("[OpenDataLoader] No parsed content")
        if callback:
            callback(1.0, f"[OpenDataLoader] Done. Sections: {len(sections)}, Tables: {len(tables)}")

        return sections, tables


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    parser = OpenDataLoaderParser()
    print("OpenDataLoader service reachable:", parser.check_installation())
