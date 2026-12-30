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
"""Turn Mistral OCR pages into ordinary or typed PDF sections."""

import base64
import logging
import math
import os
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from io import BytesIO
from os import PathLike
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pdfplumber
import requests
from PIL import Image

from common import model_http
from common.constants import MAXIMUM_PAGE_NUMBER
from common.pdf_pages import pdf_page_windows
from common.ssrf_guard import assert_url_is_safe, pin_dns
from deepdoc.parser.pdf_parser import RAGFlowPdfParser
from deepdoc.parser.utils import extract_pdf_outlines

_DEFAULT_URL = "https://api.mistral.ai/v1"
_LOG = logging.getLogger(__name__)


def _valid_url(url: str, *, signed: bool = False) -> bool:
    try:
        parts = urlsplit(url)
        return (
            parts.scheme in ("http", "https")
            and bool(parts.hostname)
            and parts.username is None
            and not parts.fragment
            and (signed or not parts.query)
            and not any(ord(c) < 33 for c in url)
            and "\\" not in url
        )
    except ValueError:
        return False


class MistralParser(RAGFlowPdfParser):
    """Page indices are absolute, even when the caller selects a worker slice."""

    def __init__(
        self,
        base_url: str = _DEFAULT_URL,
        api_key: str = "",
        *,
        model: str = "mistral-ocr-latest",
        table_format: str = "html",
        keep_header_footer: bool = False,
        timeout: int = 600,
        inline_max_bytes: int = 20 * 1024 * 1024,
    ) -> None:
        self.base_url = (base_url or _DEFAULT_URL).strip().rstrip("/")
        self.api_key = api_key.strip()
        self.model = model.strip()
        self.table_format = (table_format or "html").strip().lower()
        self.keep_header_footer = keep_header_footer
        self.timeout = timeout
        self.inline_max_bytes = inline_max_bytes
        self.outlines: list[tuple[str, int, int]] = []
        self._images: dict[int, Image.Image] = {}
        self.page_from = 0

    @contextmanager
    def _destination(self) -> Iterator[requests.Session]:
        if not self.api_key or not self.model:
            raise RuntimeError("Mistral OCR requires a model and API key")
        if not _valid_url(self.base_url):
            raise RuntimeError("Invalid Mistral OCR endpoint")
        local = model_http.configured_endpoint(self.base_url, os.getenv("MISTRAL_OCR_BASE_URL"))
        pin = nullcontext() if local else pin_dns(*assert_url_is_safe(self.base_url))
        with pin, requests.Session() as session:
            session.trust_env = False
            yield session

    def _request(self, method: str, path: str, action: str, **kwargs: Any) -> dict[str, Any]:
        try:
            with self._destination() as session:
                resp = session.request(
                    method,
                    self.base_url + path,
                    headers={"Authorization": f"Bearer {self.api_key}"},
                    timeout=min(self.timeout, 10) if path == "/models" or method == "DELETE" else self.timeout,
                    allow_redirects=False,
                    **kwargs,
                )
            if not 200 <= resp.status_code < 300 or (path == "/models" and resp.status_code != 200):
                raise RuntimeError(f"Mistral OCR {action} failed (HTTP {resp.status_code})")
            if method == "DELETE" and not resp.content:
                return {}
            body = resp.json()
        except (requests.RequestException, ValueError, OSError):
            raise RuntimeError(f"Mistral OCR {action} failed") from None
        if not isinstance(body, dict):
            raise RuntimeError(f"Invalid Mistral OCR {action} response")
        return body

    def check_installation(self) -> tuple[bool, str]:
        """Probe credentials without submitting the user's file."""
        try:
            self._request("GET", "/models", "model probe")
        except RuntimeError as exc:
            return False, str(exc)
        return True, ""

    def _call_ocr(self, data: bytes, filename: str, pages: list[int] | None, callback: Callable[..., Any] | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {"model": self.model, "table_format": self.table_format, "include_blocks": True, "include_image_base64": False}
        if pages is not None:
            payload["pages"] = pages
        uploaded = ""
        success = False
        try:
            if len(data) <= self.inline_max_bytes:
                url = "data:application/pdf;base64," + base64.b64encode(data).decode("ascii")
            else:
                result = self._request("POST", "/files", "upload", files={"file": (filename, data, "application/pdf")}, data={"purpose": "ocr"})
                file_id = result.get("id")
                if not isinstance(file_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", file_id):
                    raise RuntimeError("Invalid Mistral OCR file ID")
                uploaded = "/files/" + file_id
                if callback:
                    callback(0.25, "Mistral OCR uploaded document")
                url = self._request("GET", uploaded + "/url", "signed URL", params={"expiry": 24}).get("url")
                if not isinstance(url, str) or not _valid_url(url, signed=True):
                    raise RuntimeError("Invalid Mistral OCR signed URL")
                if callback:
                    callback(0.35, "Mistral OCR preparing recognition")
            payload["document"] = {"type": "document_url", "document_url": url}
            response = self._request("POST", "/ocr", "recognition", json=payload)
            success = True
            return response
        finally:
            if uploaded:
                try:
                    deletion = self._request("DELETE", uploaded, "file cleanup")
                    if deletion.get("deleted", True) is not True:
                        raise RuntimeError("Mistral OCR file cleanup failed")
                except RuntimeError:
                    if success:
                        raise
                    _LOG.warning("Mistral OCR file cleanup failed after a previous error")

    def crop(self, text: str, ZM: int | float = 1, need_position: bool = False) -> Any:
        # Tags use native PDF points. Rendering at 72 dpi makes a second zoom
        # (possibly supplied by a legacy chunker) unnecessary.
        crops: list[Image.Image] = []
        positions: list[tuple[int, int, int, int, int]] = []
        for pages, left, right, top, bottom in self.extract_positions(text):
            for page in pages:
                source = self._images.get(page)
                if source is None:
                    continue
                x0, x1 = max(0, int(left)), min(source.width, math.ceil(right))
                y0, y1 = max(0, int(top)), min(source.height, math.ceil(bottom))
                if x0 < x1 and y0 < y1:
                    crops.append(source.crop((x0, y0, x1, y1)))
                    positions.append((page, x0, x1, y0, y1))
        if not crops:
            return (None, None) if need_position else None
        preview = Image.new("RGB", (max(img.width for img in crops), sum(img.height for img in crops)), "white")
        offset = 0
        for img in crops:
            preview.paste(img, (0, offset))
            offset += img.height
        return (preview, positions) if need_position else preview

    @staticmethod
    def _number(value: Any) -> bool:
        return type(value) in (int, float) and math.isfinite(value)

    def _tag(self, index: int, dimensions: dict[str, Any], block: dict[str, Any]) -> str:
        image = self._images[index]
        values = [block.get(key) for key in ("top_left_x", "top_left_y", "bottom_right_x", "bottom_right_y")]
        w, h = dimensions.get("width"), dimensions.get("height")
        if not all(self._number(v) for v in [*values, w, h]) or w <= 0 or h <= 0:
            return ""
        left, top, right, bottom = values
        left, right = sorted(min(image.width, max(0, x / w * image.width)) for x in (left, right))
        top, bottom = sorted(min(image.height, max(0, y / h * image.height)) for y in (top, bottom))
        if left == right or top == bottom:
            return ""
        return f"@@{index + 1}\t{left:.1f}\t{right:.1f}\t{top:.1f}\t{bottom:.1f}##"

    def _describe(self, tag: str, model: Any) -> str:
        if model is None:
            return ""
        from core.app.picture import vision_llm_chunk
        from core.prompts.generator import vision_llm_figure_describe_prompt

        try:
            image = self.crop(tag)
            if image:
                return (vision_llm_chunk(binary=image, vision_model=model, prompt=vision_llm_figure_describe_prompt()) or "").strip()
        except Exception:
            _LOG.info("Mistral OCR optional image description unavailable")
        return ""

    def _sections(self, response: dict[str, Any], typed: bool, vision_model: Any) -> list[tuple]:
        pages = response.get("pages")
        if not isinstance(pages, list) or not pages:
            raise RuntimeError("Empty Mistral OCR response")
        by_index: dict[int, dict[str, Any]] = {}
        for page in pages:
            index = page.get("index") if isinstance(page, dict) else None
            if type(index) is not int or index not in self._images or index in by_index:
                raise RuntimeError("Invalid Mistral OCR page index")
            by_index[index] = page
        sections: list[tuple] = []
        seq = 0
        for index in sorted(by_index):
            page = by_index[index]
            dimensions = page.get("dimensions") or {}
            blocks = page.get("blocks") or []
            if not isinstance(blocks, list) or not isinstance(dimensions, dict):
                raise RuntimeError("Invalid Mistral OCR page layout")
            if not blocks and page.get("markdown"):
                blocks = [{"type": "text", "content": page["markdown"]}]
            for block in blocks:
                if not isinstance(block, dict) or not isinstance(block.get("content") or "", str):
                    raise RuntimeError("Invalid Mistral OCR block")
                kind = block.get("type")
                if kind in ("header", "footer") and not self.keep_header_footer:
                    continue
                if kind not in ("table", "equation", "code", "image"):
                    kind = "text"
                text = (block.get("content") or "").strip()
                tag = self._tag(index, dimensions, block)
                if kind == "image":
                    if not tag:
                        continue
                    seq += 1
                    text = self._describe(tag, vision_model) or text or f"image {seq}"
                if text:
                    if typed:
                        sections.append((text, kind, tag))
                    elif kind == "image":
                        sections.append((text + tag, ""))
                    else:
                        sections.append((text, tag))
        return sections

    def parse_pdf(
        self,
        filepath: str | PathLike[str],
        binary: bytes | BytesIO | bytearray | None = None,
        callback: Callable[..., Any] | None = None,
        parse_method: str | None = "raw",
        from_page: int = 0,
        to_page: int = MAXIMUM_PAGE_NUMBER,
        *,
        pages: list[list[int]] | None = None,
        **kwargs: Any,
    ) -> tuple[list[tuple], list[Any]]:
        data = Path(filepath).read_bytes() if binary is None else binary.getvalue() if isinstance(binary, BytesIO) else bytes(binary)
        self._images.clear()
        self.outlines = extract_pdf_outlines(data)
        with pdfplumber.open(BytesIO(data)) as pdf:
            total = len(pdf.pages)
            windows = pdf_page_windows(pages, max(from_page, 0), min(to_page, total))
            selected = [i for lo, hi in windows for i in range(lo, hi)]
            if not selected:
                return [], []
            for index in selected:
                self._images[index] = pdf.pages[index].to_image(resolution=72, antialias=True).original
        if callback:
            callback(0.15, "Mistral OCR submitting document")
        response = self._call_ocr(data, Path(filepath).name, None if len(selected) == total else selected, callback)
        if callback:
            callback(0.75, "Mistral OCR processing layout")
        return self._sections(response, parse_method in ("pipeline", "manual"), kwargs.get("vision_model")), []
