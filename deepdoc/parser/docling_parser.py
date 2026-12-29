#
#  Copyright 2025 The InfiniFlow Authors. All Rights Reserved.
#
#  Licensed under the Apache License, Version 2.0 (the "License");
#  you may not use this file except in compliance with the License.
#  You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
#  Unless required by applicable law or agreed to in writing, software
#  distributed under the License is distributed on an "AS IS" BASIS,
#  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#  See the License for the specific language governing permissions and
#  limitations under the License.
#
from __future__ import annotations

import base64
import logging
import os
import re
import tempfile
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from enum import Enum
from io import BytesIO
from os import PathLike
from pathlib import Path
from typing import Any

import pdfplumber
import requests
from PIL import Image

from common import model_http
from common.constants import MAXIMUM_PAGE_NUMBER

try:
    from docling.datamodel.base_models import InputFormat
    from docling.datamodel.pipeline_options import PdfPipelineOptions
    from docling.document_converter import DocumentConverter, PdfFormatOption
except Exception:
    DocumentConverter = InputFormat = PdfFormatOption = PdfPipelineOptions = None

try:
    from deepdoc.parser.pdf_parser import RAGFlowPdfParser
except Exception:

    class RAGFlowPdfParser:
        pass


from deepdoc.parser.utils import extract_pdf_outlines, slice_pdf_pages


class DoclingContentType(str, Enum):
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


def _extract_bbox_from_prov(item: Any, prov_attr: str = "prov") -> _BBox | None:
    prov = getattr(item, prov_attr, None)
    if not prov:
        return None

    prov_item = prov[0] if isinstance(prov, list) else prov
    pn = getattr(prov_item, "page_no", None)
    bb = getattr(prov_item, "bbox", None)
    if pn is None or bb is None:
        return None

    coords = [getattr(bb, attr) for attr in ("l", "t", "r", "b")]
    if None in coords:
        return None

    return _BBox(page_no=int(pn), x0=float(coords[0]), y0=float(coords[1]), x1=float(coords[2]), y1=float(coords[3]))


class DoclingParser(RAGFlowPdfParser):
    def __init__(self, docling_server_url: str = "", request_timeout: int = 600):
        self.logger = logging.getLogger(self.__class__.__name__)
        self.page_images: list[Image.Image] = []
        self.page_from = 0
        self.page_to = 10_000
        self.outlines = []
        self.docling_server_url = (docling_server_url or "").rstrip("/")
        self.request_timeout = request_timeout

    def _effective_server_url(self, docling_server_url: str | None = None) -> str:
        return (docling_server_url or self.docling_server_url or "").rstrip("/") or (os.environ.get("DOCLING_SERVER_URL", "").rstrip("/"))

    @staticmethod
    def _is_http_endpoint_valid(url: str, timeout: int = 5, *, allow_private: bool = False) -> bool:
        try:
            response = model_http.head(url, timeout=timeout, allow_private=allow_private)
            return 200 <= response.status_code < 300
        except Exception:
            try:
                response = model_http.get(url, timeout=timeout, allow_private=allow_private)
                return 200 <= response.status_code < 300
            except Exception:
                return False

    def check_installation(self, docling_server_url: str | None = None) -> bool:
        server_url = self._effective_server_url(docling_server_url)
        if server_url:
            for path in ("/openapi.json", "/docs", "/v1/convert/source"):
                if self._is_http_endpoint_valid(f"{server_url}{path}", timeout=5, allow_private=model_http.configured_endpoint(server_url, os.getenv("DOCLING_SERVER_URL"))):
                    return True
            self.logger.warning("[Docling] external server not reachable")
            return False

        if DocumentConverter is None:
            self.logger.warning("[Docling] 'docling' is not importable, please: pip install docling")
            return False
        try:
            _ = DocumentConverter()
            return True
        except Exception as e:
            self.logger.error(f"[Docling] init DocumentConverter failed: {e}")
            return False

    def __images__(
        self,
        fnm: str | bytes | PathLike[str],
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
                bytes_io = BytesIO(fnm)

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
        x0, x1, top, bott = bbox.x0, bbox.x1, bbox.y0, bbox.y1
        if hasattr(self, "page_images") and self.page_images and len(self.page_images) >= bbox.page_no:
            _, page_height = self.page_images[bbox.page_no - 1].size
            top, bott = page_height - top, page_height - bott
        return f"@@{bbox.page_no}\t{x0:.1f}\t{x1:.1f}\t{top:.1f}\t{bott:.1f}##"

    @staticmethod
    def extract_positions(txt: str) -> list[tuple[list[int], float, float, float, float]]:
        poss = []
        for tag in re.findall(r"@@[0-9-]+\t[0-9.\t]+##", txt):
            pn, left, right, top, bottom = tag.strip("#").strip("@").split("\t")
            left, right, top, bottom = float(left), float(right), float(top), float(bottom)
            poss.append(([int(p) - 1 for p in pn.split("-")], left, right, top, bottom))
        return poss

    def crop(self, text: str, ZM: int = 1, need_position: bool = False) -> Image.Image | tuple[Image.Image | None, list[tuple[int, float, float, float, float]] | None] | None:
        imgs = []
        poss = self.extract_positions(text)
        if not poss:
            return (None, None) if need_position else None

        # Remote text conversion does not render pages; invalid page tags must
        # not turn usable text into a failed document conversion.
        page_count = len(self.page_images)
        poss = [pos for pos in poss if pos[0] and all(0 <= pn < page_count for pn in pos[0])]
        if not poss:
            return (None, None) if need_position else None

        GAP = 6
        pos = poss[0]
        poss.insert(0, ([pos[0][0]], pos[1], pos[2], max(0, pos[3] - 120), max(pos[3] - GAP, 0)))
        pos = poss[-1]
        poss.append(([pos[0][-1]], pos[1], pos[2], min(self.page_images[pos[0][-1]].size[1], pos[4] + GAP), min(self.page_images[pos[0][-1]].size[1], pos[4] + 120)))
        positions = []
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

    def _iter_doc_items(self, doc: Any) -> Iterable[tuple[str, Any, _BBox | None]]:
        for t in getattr(doc, "texts", []):
            label = getattr(t, "label", "")
            if label in ("formula", "FORMULA"):
                text = (getattr(t, "text", "") or "").strip() or getattr(t, "orig", "") or ""
                yield DoclingContentType.EQUATION.value, text, _extract_bbox_from_prov(t)
                continue
            parent = getattr(t, "parent", "")
            ref = getattr(parent, "cref", "")
            if (label in ("section_header", "text") and ref in ("#/body",)) or label in ("list_item",):
                text = getattr(t, "text", "") or ""
                bbox = _extract_bbox_from_prov(t)
                yield (DoclingContentType.TEXT.value, text, bbox)

    def _transfer_to_sections(self, doc: Any, parse_method: str) -> list[tuple[str, ...]]:
        sections: list[tuple[str, ...]] = []
        for typ, payload, bbox in self._iter_doc_items(doc):
            section = payload.strip()
            if not section:
                continue

            tag = self._make_line_tag(bbox) if isinstance(bbox, _BBox) else ""
            if parse_method in {"manual", "pipeline"}:
                sections.append((section, typ, tag))
            elif parse_method == "paper":
                sections.append((section + tag, typ))
            else:
                sections.append((section, tag))
        return sections

    def cropout_docling_table(self, page_no: int, bbox: tuple[float, float, float, float], zoomin: int = 1):
        if not getattr(self, "page_images", None):
            return None, ""

        idx = page_no - 1
        if idx < 0 or idx >= len(self.page_images):
            return None, ""

        page_img = self.page_images[idx]
        W, H = page_img.size
        left, top, right, bott = bbox

        x0 = float(left)
        y0 = float(H - top)
        x1 = float(right)
        y1 = float(H - bott)

        x0, y0 = max(0.0, min(x0, W - 1)), max(0.0, min(y0, H - 1))
        x1, y1 = max(x0 + 1.0, min(x1, W)), max(y0 + 1.0, min(y1, H))

        try:
            crop = page_img.crop((int(x0), int(y0), int(x1), int(y1))).convert("RGB")
        except Exception:
            return None, ""

        pos = (self.page_from + idx, x0, x1, y0, y1)
        return crop, [pos]

    def _transfer_to_tables(self, doc):
        tables = []
        for tab in getattr(doc, "tables", []):
            img = None
            positions = ""
            bbox = _extract_bbox_from_prov(tab)
            if bbox:
                img, positions = self.cropout_docling_table(bbox.page_no, (bbox.x0, bbox.y0, bbox.x1, bbox.y1))
            html = ""
            try:
                html = tab.export_to_html(doc=doc)
            except Exception:
                pass
            tables.append(((img, html), positions if positions else ""))
        for pic in getattr(doc, "pictures", []):
            img = None
            positions = ""
            bbox = _extract_bbox_from_prov(pic)
            if bbox:
                img, positions = self.cropout_docling_table(bbox.page_no, (bbox.x0, bbox.y0, bbox.x1, bbox.y1))
            captions = ""
            try:
                captions = pic.caption_text(doc=doc)
            except Exception:
                pass
            tables.append(((img, [captions]), positions if positions else ""))
        return tables

    @staticmethod
    def _sections_from_remote_text(text: str, parse_method: str) -> list[tuple[str, ...]]:
        txt = (text or "").strip()
        if not txt:
            return []
        if parse_method in {"manual", "pipeline"}:
            return [(txt, DoclingContentType.TEXT.value, "")]
        if parse_method == "paper":
            return [(txt, DoclingContentType.TEXT.value)]
        return [(txt, "")]

    @staticmethod
    def _extract_remote_document_entries(payload: Any) -> list[dict[str, Any]]:
        if not isinstance(payload, dict):
            return []
        if isinstance(payload.get("document"), dict):
            return [payload["document"]]
        if isinstance(payload.get("documents"), list):
            return [d for d in payload["documents"] if isinstance(d, dict)]
        if isinstance(payload.get("results"), list):
            docs = []
            for it in payload["results"]:
                if isinstance(it, dict):
                    if isinstance(it.get("document"), dict):
                        docs.append(it["document"])
                    elif isinstance(it.get("result"), dict):
                        docs.append(it["result"])
                    else:
                        docs.append(it)
            return docs
        return []

    @staticmethod
    def _extract_remote_chunk_texts(payload: Any) -> list[str]:
        """Accept usable native chunks from the response, regardless of request flags."""
        if isinstance(payload, list):
            containers = [payload]
        elif isinstance(payload, dict):
            containers = [payload[key] for key in ("results", "chunks") if isinstance(payload.get(key), list)]
        else:
            return []

        for chunks in containers:
            texts = []
            for chunk in chunks:
                if not isinstance(chunk, dict):
                    continue
                text = chunk.get("text")
                if not isinstance(text, str) or not text.strip():
                    nested = chunk.get("chunk")
                    text = nested.get("text") if isinstance(nested, dict) else None
                if isinstance(text, str) and text.strip():
                    texts.append(text)
            if texts:
                return texts
        return []

    def _parse_pdf_remote(
        self,
        filepath: str | PathLike[str],
        binary: BytesIO | bytes | None = None,
        callback: Callable[[float, str], Any] | None = None,
        *,
        parse_method: str = "raw",
        docling_server_url: str | None = None,
        request_timeout: int | None = None,
    ) -> tuple[list[tuple[str, ...]], list[Any]]:
        """Request chunking first, then parse the actual native or standard response."""

        server_url = self._effective_server_url(docling_server_url)
        if not server_url:
            raise RuntimeError("[Docling] DOCLING_SERVER_URL is not configured.")

        timeout = request_timeout or self.request_timeout
        if binary is not None:
            if isinstance(binary, (bytes, bytearray)):
                pdf_bytes = bytes(binary)
            else:
                pdf_bytes = bytes(binary.getbuffer())
        else:
            src_path = Path(filepath)
            if not src_path.exists():
                raise FileNotFoundError(f"PDF not found: {src_path}")
            with open(src_path, "rb") as f:
                pdf_bytes = f.read()

        if callback:
            callback(0.2, f"[Docling] Requesting external server: {server_url}")

        filename = Path(filepath).name or "input.pdf"
        b64 = base64.b64encode(pdf_bytes).decode("ascii")
        v1_payload_standard = {
            "options": {
                "from_formats": ["pdf"],
                "to_formats": ["json", "md", "text"],
            },
            "sources": [
                {
                    "kind": "file",
                    "filename": filename,
                    "base64_string": b64,
                }
            ],
        }
        v1alpha_payload_standard = {
            "options": {
                "from_formats": ["pdf"],
                "to_formats": ["json", "md", "text"],
            },
            "file_sources": [
                {
                    "filename": filename,
                    "base64_string": b64,
                }
            ],
        }

        chunking_options = {
            "from_formats": ["pdf"],
            "to_formats": ["json", "md", "text"],
            "do_chunking": True,
            "chunking_options": {
                "max_tokens": 512,
                "overlap": 50,
                "tokenizer": "sentencepiece",
            },
        }
        v1_payload_chunked = {
            "options": chunking_options,
            "sources": [
                {
                    "kind": "file",
                    "filename": filename,
                    "base64_string": b64,
                }
            ],
        }
        v1alpha_payload_chunked = {
            "options": chunking_options,
            "file_sources": [
                {
                    "filename": filename,
                    "base64_string": b64,
                }
            ],
        }

        request_options: dict[str, Any] = {}
        if server_url == os.getenv("DOCLING_SERVER_URL", "").rstrip("/") and (api_key := os.getenv("DOCLING_API_KEY", "").strip()):
            request_options = {"headers": {"Authorization": f"Bearer {api_key}"}, "allow_redirects": False}
        errors: list[str] = []
        response_json: Any = None
        response_received = False
        chunk_texts: list[str] = []
        for endpoint, payload, chunked in (
            ("/v1/convert/source", v1_payload_chunked, True),
            ("/v1alpha/convert/source", v1alpha_payload_chunked, True),
            ("/v1/convert/source", v1_payload_standard, False),
            ("/v1alpha/convert/source", v1alpha_payload_standard, False),
        ):
            try:
                resp = model_http.post(
                    f"{server_url}{endpoint}",
                    allow_private=model_http.configured_endpoint(server_url, os.getenv("DOCLING_SERVER_URL")),
                    json=payload,
                    timeout=timeout,
                    **request_options,
                )
                if resp.status_code < 300:
                    response_json = resp.json()
                    response_received = True
                    chunk_texts = self._extract_remote_chunk_texts(response_json)
                    if chunk_texts:
                        self.logger.info(f"[Docling] Successfully used native chunking on: {endpoint}")
                    elif chunked:
                        self.logger.warning(f"[Docling] No usable native chunks on {endpoint}; trying standard response parsing.")
                    else:
                        self.logger.info(f"[Docling] Chunking unavailable, fell back to standard: {endpoint}")
                    break
                if chunked:
                    self.logger.warning(f"[Docling] Server rejected chunking parameters: HTTP {resp.status_code}")
                    continue
                errors.append(f"{endpoint}: HTTP {resp.status_code}")
            except Exception as exc:
                self.logger.error("[Docling] Request error on %s: %s", endpoint, type(exc).__name__)
                detail = "read timed out" if isinstance(exc, requests.Timeout) else type(exc).__name__
                errors.append(f"{endpoint}: {detail}")

        if not response_received:
            raise RuntimeError("[Docling] remote convert failed: " + " | ".join(errors))

        sections: list[tuple[str, ...]] = []
        tables: list[Any] = []

        if chunk_texts:
            for chunk_text in chunk_texts:
                sections.extend(self._sections_from_remote_text(chunk_text, parse_method=parse_method))

            if callback:
                callback(0.95, f"[Docling] Native chunks received: {len(sections)}")
            return sections, tables

        docs = self._extract_remote_document_entries(response_json)
        if not docs:
            raise RuntimeError("[Docling] remote response does not contain parsed documents.")

        for doc in docs:
            md = doc.get("md_content")
            txt = doc.get("text_content")
            json_content = doc.get("json_content")
            md_fallback = json_content.get("md_content") if isinstance(json_content, dict) else None
            if isinstance(md, str) and md.strip():
                sections.extend(self._sections_from_remote_text(md, parse_method=parse_method))
            elif isinstance(txt, str) and txt.strip():
                sections.extend(self._sections_from_remote_text(txt, parse_method=parse_method))
            elif isinstance(md_fallback, str) and md_fallback.strip():
                sections.extend(self._sections_from_remote_text(md_fallback, parse_method=parse_method))

        if not sections:
            raise RuntimeError("[Docling] remote response does not contain usable text or Markdown.")

        if callback:
            callback(0.95, f"[Docling] Remote sections: {len(sections)}")
        return sections, tables

    def parse_pdf(
        self,
        filepath: str | PathLike[str],
        binary: BytesIO | bytes | None = None,
        callback: Callable | None = None,
        *,
        output_dir: str | None = None,
        lang: str | None = None,
        method: str = "auto",
        delete_output: bool = True,
        parse_method: str = "raw",
        docling_server_url: str | None = None,
        request_timeout: int | None = None,
        page_from: int = 0,
        page_to: int = MAXIMUM_PAGE_NUMBER,
    ) -> tuple[list[tuple[str, ...]], list[Any]]:
        source = binary if binary is not None else filepath
        self.outlines = extract_pdf_outlines(source)
        if page_from or page_to != MAXIMUM_PAGE_NUMBER:
            selected_pdf = slice_pdf_pages(source, page_from, page_to)
            if selected_pdf is not None:
                binary = selected_pdf
        self.page_from = page_from

        if not self.check_installation(docling_server_url=docling_server_url):
            raise RuntimeError("Docling not available, please install `docling`")

        server_url = self._effective_server_url(docling_server_url)
        if server_url:
            return self._parse_pdf_remote(
                filepath=filepath,
                binary=binary,
                callback=callback,
                parse_method=parse_method,
                docling_server_url=server_url,
                request_timeout=request_timeout,
            )

        if binary is not None:
            tmpdir = Path(output_dir) if output_dir else Path.cwd() / ".docling_tmp"
            tmpdir.mkdir(parents=True, exist_ok=True)
            name = Path(filepath).name or "input.pdf"
            with tempfile.NamedTemporaryFile(prefix=f"{Path(name).stem}-", suffix=".pdf", dir=tmpdir, delete=False) as temporary:
                tmp_pdf = Path(temporary.name)
            with open(tmp_pdf, "wb") as f:
                if isinstance(binary, (bytes, bytearray)):
                    f.write(binary)
                else:
                    f.write(binary.getbuffer())
            src_path = tmp_pdf
        else:
            src_path = Path(filepath)
            if not src_path.exists():
                raise FileNotFoundError(f"PDF not found: {src_path}")

        try:
            if callback:
                callback(0.1, f"[Docling] Converting: {src_path}")
            self.__images__(str(src_path), zoomin=1)
            self.page_from = page_from

            pipeline_options = PdfPipelineOptions()
            pipeline_options.do_formula_enrichment = os.environ.get("DOCLING_FORMULA_ENRICHMENT", "0").strip().lower() in {"1", "true", "yes", "on"}
            self.logger.info("[Docling] Local conversion (formula_enrichment=%s)", pipeline_options.do_formula_enrichment)
            conv = DocumentConverter(format_options={InputFormat.PDF: PdfFormatOption(pipeline_options=pipeline_options)})
            doc = conv.convert(str(src_path)).document
            if callback:
                callback(0.7, f"[Docling] Parsed doc: {getattr(doc, 'num_pages', 'n/a')} pages")

            sections = self._transfer_to_sections(doc, parse_method=parse_method)
            tables = self._transfer_to_tables(doc)
            if callback:
                callback(1.0, f"[Docling] Done. Sections: {len(sections)}, Tables: {len(tables)}")
            return sections, tables
        finally:
            if binary is not None and delete_output:
                src_path.unlink(missing_ok=True)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    parser = DoclingParser()
    print("Docling available:", parser.check_installation())
    sections, tables = parser.parse_pdf(filepath="test_docling/toc.pdf", binary=None)
    print(len(sections), len(tables))
