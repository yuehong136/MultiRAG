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
import html
import json
import logging
import math
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import zipfile
from collections import defaultdict
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from enum import StrEnum
from io import BytesIO
from os import PathLike
from pathlib import Path
from typing import Any

import numpy as np
import pdfplumber
import requests
from PIL import Image

from common import model_http
from common.constants import MAXIMUM_PAGE_NUMBER
from deepdoc.parser.pdf_parser import RAGFlowPdfParser
from deepdoc.parser.utils import extract_pdf_outlines

LOCK_KEY_pdfplumber = "global_shared_lock_pdfplumber"
if LOCK_KEY_pdfplumber not in sys.modules:
    sys.modules[LOCK_KEY_pdfplumber] = threading.Lock()


_MinerUBBox = tuple[float, float, float, float]


class MinerUContentType(StrEnum):
    IMAGE = "image"
    TABLE = "table"
    TEXT = "text"
    EQUATION = "equation"
    CODE = "code"
    LIST = "list"
    HEADER = "header"
    FOOTER = "footer"
    PAGE_NUMBER = "page_number"
    DISCARDED = "discarded"


# Mapping from language names to MinerU language codes
LANGUAGE_TO_MINERU_MAP = {
    "English": "en",
    "Chinese": "ch",
    "Traditional Chinese": "chinese_cht",
    "Russian": "east_slavic",
    "Ukrainian": "east_slavic",
    "Indonesian": "latin",
    "Spanish": "latin",
    "Vietnamese": "latin",
    "Japanese": "japan",
    "Korean": "korean",
    "Portuguese BR": "latin",
    "German": "latin",
    "French": "latin",
    "Italian": "latin",
    "Tamil": "ta",
    "Telugu": "te",
    "Kannada": "ka",
    "Thai": "th",
    "Greek": "el",
    "Hindi": "devanagari",
    "Bulgarian": "cyrillic",
    "Turkish": "latin",
}


class MinerUBackend(StrEnum):
    """MinerU processing backend options."""

    PIPELINE = "pipeline"  # Traditional multimodel pipeline (default)
    VLM_TRANSFORMERS = "vlm-transformers"  # Vision-language model using HuggingFace Transformers
    VLM_MLX_ENGINE = "vlm-mlx-engine"  # Faster, requires Apple Silicon and macOS 13.5+
    VLM_VLLM_ENGINE = "vlm-vllm-engine"  # Local vLLM engine, requires local GPU
    VLM_VLLM_ASYNC_ENGINE = "vlm-vllm-async-engine"  # Asynchronous vLLM engine, new in MinerU API
    VLM_LMDEPLOY_ENGINE = "vlm-lmdeploy-engine"  # LMDeploy engine
    VLM_HTTP_CLIENT = "vlm-http-client"  # HTTP client for remote vLLM server (CPU only)


class MinerULanguage(StrEnum):
    """MinerU supported languages for OCR (pipeline backend only)."""

    CH = "ch"  # Chinese
    CH_SERVER = "ch_server"  # Chinese (server)
    CH_LITE = "ch_lite"  # Chinese (lite)
    EN = "en"  # English
    KOREAN = "korean"  # Korean
    JAPAN = "japan"  # Japanese
    CHINESE_CHT = "chinese_cht"  # Chinese Traditional
    TA = "ta"  # Tamil
    TE = "te"  # Telugu
    KA = "ka"  # Kannada
    TH = "th"  # Thai
    EL = "el"  # Greek
    LATIN = "latin"  # Latin
    ARABIC = "arabic"  # Arabic
    EAST_SLAVIC = "east_slavic"  # East Slavic
    CYRILLIC = "cyrillic"  # Cyrillic
    DEVANAGARI = "devanagari"  # Devanagari


class MinerUParseMethod(StrEnum):
    """MinerU PDF parsing methods (pipeline backend only)."""

    AUTO = "auto"  # Automatically determine the method based on the file type
    TXT = "txt"  # Use text extraction method
    OCR = "ocr"  # Use OCR method for image-based PDFs


@dataclass
class MinerUParseOptions:
    """Options for MinerU PDF parsing."""

    backend: MinerUBackend = MinerUBackend.PIPELINE
    lang: MinerULanguage | None = None  # language for OCR (pipeline backend only)
    method: MinerUParseMethod = MinerUParseMethod.AUTO
    server_url: str | None = None
    delete_output: bool = True
    parse_method: str = "raw"
    formula_enable: bool = True
    table_enable: bool = True
    request_timeout: float = 1800.0


class MinerUParser(RAGFlowPdfParser):
    def __init__(self, mineru_path: str = "mineru", mineru_api: str = "", mineru_server_url: str = ""):
        self.mineru_api = mineru_api.rstrip("/")
        self.mineru_server_url = mineru_server_url.rstrip("/")
        self.outlines = []
        self.page_from = 0
        self.logger = logging.getLogger(self.__class__.__name__)

    @staticmethod
    def _is_zipinfo_symlink(member: zipfile.ZipInfo) -> bool:
        return (member.external_attr >> 16) & 0o170000 == 0o120000

    def _extract_zip_no_root(self, zip_path, extract_to, root_dir):
        self.logger.info(f"[MinerU] Extract zip: zip_path={zip_path}, extract_to={extract_to}, root_hint={root_dir}")
        base_dir = Path(extract_to).resolve()
        with zipfile.ZipFile(zip_path, "r") as zip_ref:
            members = zip_ref.infolist()
            if not root_dir:
                if members and members[0].filename.endswith("/"):
                    root_dir = members[0].filename
                else:
                    root_dir = None
            if root_dir:
                root_dir = root_dir.replace("\\", "/")
                if not root_dir.endswith("/"):
                    root_dir += "/"

            for member in members:
                if member.flag_bits & 0x1:
                    raise RuntimeError(f"[MinerU] Encrypted zip entry not supported: {member.filename}")
                if self._is_zipinfo_symlink(member):
                    raise RuntimeError(f"[MinerU] Symlink zip entry not supported: {member.filename}")

                name = member.filename.replace("\\", "/")
                if root_dir and name == root_dir:
                    self.logger.info("[MinerU] Ignore root folder...")
                    continue
                if root_dir and name.startswith(root_dir):
                    name = name[len(root_dir) :]
                if not name:
                    continue
                if name.startswith("/") or name.startswith("//") or re.match(r"^[A-Za-z]:", name):
                    raise RuntimeError(f"[MinerU] Unsafe zip path (absolute): {member.filename}")

                parts = [p for p in name.split("/") if p not in ("", ".")]
                if any(p == ".." for p in parts):
                    raise RuntimeError(f"[MinerU] Unsafe zip path (traversal): {member.filename}")

                rel_path = os.path.join(*parts) if parts else ""
                dest_path = (Path(extract_to) / rel_path).resolve(strict=False)
                if dest_path != base_dir and base_dir not in dest_path.parents:
                    raise RuntimeError(f"[MinerU] Unsafe zip path (escape): {member.filename}")

                if member.is_dir():
                    os.makedirs(dest_path, exist_ok=True)
                    continue

                os.makedirs(dest_path.parent, exist_ok=True)
                with zip_ref.open(member) as src, open(dest_path, "wb") as dst:
                    shutil.copyfileobj(src, dst)

    @staticmethod
    def _is_http_endpoint_valid(url: str, timeout: float = 5, *, allow_private: bool = False) -> bool:
        try:
            response = model_http.head(url, timeout=timeout, allow_private=allow_private)
            return 200 <= response.status_code < 300
        except Exception:
            return False

    def check_installation(self, backend: str = "pipeline", server_url: str | None = None) -> tuple[bool, str]:
        reason = ""

        valid_backends = ["pipeline", "vlm-http-client", "vlm-transformers", "vlm-vllm-engine", "vlm-mlx-engine", "vlm-vllm-async-engine", "vlm-lmdeploy-engine"]
        if backend not in valid_backends:
            reason = f"[MinerU] Invalid backend '{backend}'. Valid backends are: {valid_backends}"
            self.logger.warning(reason)
            return False, reason

        if not self.mineru_api:
            reason = "[MinerU] MINERU_APISERVER not configured."
            self.logger.warning(reason)
            return False, reason

        api_openapi = f"{self.mineru_api}/openapi.json"
        try:
            api_ok = self._is_http_endpoint_valid(api_openapi, allow_private=model_http.configured_endpoint(self.mineru_api, os.getenv("MINERU_APISERVER")))
            self.logger.info(f"[MinerU] API openapi.json reachable={api_ok} url={api_openapi}")
            if not api_ok:
                reason = f"[MinerU] MinerU API not accessible: {api_openapi}"
                return False, reason
        except Exception as exc:
            reason = f"[MinerU] MinerU API check failed: {exc}"
            self.logger.warning(reason)
            return False, reason

        if backend == "vlm-http-client":
            resolved_server = server_url or self.mineru_server_url
            if not resolved_server:
                reason = "[MinerU] MINERU_SERVER_URL required for vlm-http-client backend."
                self.logger.warning(reason)
                return False, reason
            try:
                server_ok = self._is_http_endpoint_valid(resolved_server, allow_private=model_http.configured_endpoint(resolved_server, os.getenv("MINERU_SERVER_URL")))
                self.logger.info(f"[MinerU] vlm-http-client server check reachable={server_ok} url={resolved_server}")
            except Exception as exc:
                self.logger.warning(f"[MinerU] vlm-http-client server probe failed: {resolved_server}: {exc}")

        return True, reason

    def _run_mineru(self, input_path: Path, output_dir: Path, options: MinerUParseOptions, callback: Callable | None = None, *, page_from: int = 0, page_to: int = MAXIMUM_PAGE_NUMBER) -> Path:
        return self._run_mineru_api(input_path, output_dir, options, callback, page_from=page_from, page_to=page_to)

    @staticmethod
    def _task_payload(response: requests.Response) -> dict[str, Any]:
        # Always bound the decompressed size and keep the provider body out of errors.
        raw = bytearray()
        for chunk in response.iter_content(64 * 1024):
            raw.extend(chunk)
            if len(raw) > 64 * 1024 * 1024:
                raise RuntimeError("[MinerU] task response too large")
        try:
            payload = json.loads(raw)
        except (UnicodeError, ValueError):
            raise RuntimeError("[MinerU] invalid task response") from None
        if not isinstance(payload, dict) or payload.get("error") or payload.get("code") not in (None, 0, 200, "0", "200"):
            raise RuntimeError("[MinerU] task rejected")
        return payload

    def _poll_markdown_task(self, response: requests.Response, headers: dict[str, str], deadline: float) -> str:
        payload = self._task_payload(response)
        data = payload.get("data")
        nested_id = data.get("task_id") if isinstance(data, dict) else None
        task_id = payload.get("task_id", nested_id)
        if not isinstance(task_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", task_id) or nested_id not in (None, task_id):
            raise RuntimeError("[MinerU] invalid task ID")
        endpoint = f"{self.mineru_api}/tasks/{task_id}/result"
        while (remaining := deadline - time.monotonic()) > 0:
            with model_http.get(
                endpoint, allow_private=model_http.configured_endpoint(self.mineru_api, os.getenv("MINERU_APISERVER")), headers=headers, timeout=remaining, allow_redirects=False, stream=True
            ) as result:
                if result.status_code not in (200, 202):
                    raise RuntimeError(f"[MinerU] task lookup HTTP {result.status_code}")
                payload = self._task_payload(result)
                state = payload.get("status", "pending" if result.status_code == 202 else "success")
            if payload.get("task_id", task_id) != task_id:
                raise RuntimeError("[MinerU] task ID mismatch")
            if state in ("pending", "processing", "running"):
                time.sleep(min(0.2, max(0, deadline - time.monotonic())))
                continue
            files = payload.get("results")
            if state != "success" or not isinstance(files, dict) or not files:
                raise RuntimeError("[MinerU] task failed")
            sections = []
            for key in sorted(files):
                entry = files[key]
                if not isinstance(entry, dict) or not isinstance(entry.get("md_content"), str) or not entry["md_content"].strip():
                    raise RuntimeError("[MinerU] empty task result")
                sections.append(entry["md_content"])
            return "\n\n".join(sections)
        raise TimeoutError("[MinerU] task timed out")

    def _run_mineru_api(self, input_path: Path, output_dir: Path, options: MinerUParseOptions, callback: Callable | None = None, *, page_from: int = 0, page_to: int = MAXIMUM_PAGE_NUMBER) -> Path:
        pdf_file_path = str(input_path)

        if not os.path.exists(pdf_file_path):
            raise RuntimeError(f"[MinerU] PDF file not exists: {pdf_file_path}")

        pdf_file_name = Path(pdf_file_path).stem.strip()
        output_path = tempfile.mkdtemp(prefix=f"{pdf_file_name}_{options.method}_", dir=str(output_dir))
        output_zip_path = os.path.join(str(output_dir), f"{Path(output_path).name}.zip")

        data = {
            "output_dir": "./output",
            "lang_list": options.lang,
            "backend": options.backend,
            "parse_method": options.method,
            "formula_enable": options.formula_enable,
            "table_enable": options.table_enable,
            "server_url": None,
            "return_md": True,
            "return_middle_json": True,
            "return_model_output": True,
            "return_content_list": True,
            "return_images": True,
            "response_format_zip": True,
            "start_page_id": page_from,
            # MinerU uses a zero-based inclusive end.
            "end_page_id": page_to - 1,
        }

        if options.server_url:
            data["server_url"] = options.server_url
        elif self.mineru_server_url:
            data["server_url"] = self.mineru_server_url

        self.logger.info(f"[MinerU] request {data=}")
        self.logger.info(f"[MinerU] request {options=}")

        headers = {"Accept": "application/json"}
        if self.mineru_api and self.mineru_api == os.getenv("MINERU_APISERVER", "").rstrip("/") and (api_key := os.getenv("MINERU_API_KEY", "").strip()):
            headers["Authorization"] = f"Bearer {api_key}"
        deadline = time.monotonic() + options.request_timeout
        try:
            self.logger.info(f"[MinerU] invoke api: {self.mineru_api}/file_parse backend={options.backend} server_url={data.get('server_url')}")
            if callback:
                callback(0.20, f"[MinerU] invoke api: {self.mineru_api}/file_parse")
            with open(pdf_file_path, "rb") as pdf_file:
                files = {"files": (pdf_file_name + ".pdf", pdf_file, "application/pdf")}
                with model_http.post(
                    url=f"{self.mineru_api}/file_parse",
                    allow_private=model_http.configured_endpoint(self.mineru_api, os.getenv("MINERU_APISERVER")),
                    files=files,
                    data=data,
                    headers=headers,
                    timeout=options.request_timeout,
                    allow_redirects=False,
                    stream=True,
                ) as response:
                    if 300 <= response.status_code < 400:
                        raise ValueError("MinerU redirect rejected")
                    response.raise_for_status()
                    content_type = response.headers.get("Content-Type", "")
                    if options.parse_method == "pipeline" and content_type.split(";", 1)[0].strip().lower() == "application/json":
                        if response.status_code not in (200, 202):
                            raise RuntimeError(f"[MinerU] task submit HTTP {response.status_code}")
                        markdown = self._poll_markdown_task(response, headers, deadline)
                        # Asynchronous servers supply Markdown only, without page coordinates.
                        dest = Path(output_path) / f"{pdf_file_name}_content_list.json"
                        dest.write_text(json.dumps([{"type": "text", "text": markdown}]), encoding="utf-8")
                        return Path(output_path)
                    if not content_type.startswith("application/zip"):
                        raise RuntimeError(f"[MinerU] not zip returned from api: {content_type}")
                    self.logger.info(f"[MinerU] zip file returned, saving to {output_zip_path}...")
                    if callback:
                        callback(0.30, f"[MinerU] zip file returned, saving to {output_zip_path}...")
                    with open(output_zip_path, "wb") as f:
                        response.raw.decode_content = True
                        shutil.copyfileobj(response.raw, f)
                    self.logger.info(f"[MinerU] Unzip to {output_path}...")
                    self._extract_zip_no_root(output_zip_path, output_path, pdf_file_name + "/")
                    if callback:
                        callback(0.40, f"[MinerU] Unzip to {output_path}...")
            self.logger.info("[MinerU] Api completed successfully.")
            return Path(output_path)
        except requests.RequestException as e:
            raise RuntimeError(f"[MinerU] api failed with exception {e}")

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
        try:
            with sys.modules[LOCK_KEY_pdfplumber]:
                with pdfplumber.open(fnm) if isinstance(fnm, (str, PathLike)) else pdfplumber.open(BytesIO(fnm)) as pdf:
                    self.page_images = [page.to_image(resolution=72 * zoomin, antialias=True).original for page in pdf.pages[page_from:page_to]]
        except Exception as e:
            self.page_images = None
            self.total_page = 0
            self.logger.exception(e)

    @staticmethod
    def _normalize_bbox(bbox: Any) -> _MinerUBBox | None:
        if not isinstance(bbox, (list, tuple)) or len(bbox) < 4:
            return None
        try:
            x0, top, x1, bottom = (float(value) for value in bbox[:4])
        except (ValueError, TypeError, OverflowError):
            return None
        if not all(map(math.isfinite, (x0, top, x1, bottom))):
            return None
        return min(x0, x1), min(top, bottom), max(x0, x1), max(top, bottom)

    def _content_bbox_to_page_space(self, page_idx: int, bbox: Any) -> _MinerUBBox | None:
        bounds = self._normalize_bbox(bbox)
        if not bounds or not getattr(self, "page_images", None):
            return bounds
        if not 0 <= page_idx < len(self.page_images):
            return None
        width, height = self.page_images[page_idx].size
        x0, top, x1, bottom = (max(0.0, min(v / 1000, 1.0)) for v in bounds)
        return x0 * width, top * height, x1 * width, bottom * height

    def _middle_bbox_to_page_space(self, page_idx: int, bbox: Any, page_size: Any = None) -> _MinerUBBox | None:
        bounds = self._normalize_bbox(bbox)
        if not bounds or not getattr(self, "page_images", None) or not 0 <= page_idx < len(self.page_images):
            return None
        width, height = self.page_images[page_idx].size
        if max(map(abs, bounds)) <= 1:
            source_w, source_h = 1.0, 1.0
        elif isinstance(page_size, (list, tuple)) and len(page_size) >= 2:
            try:
                source_w, source_h = float(page_size[0]), float(page_size[1])
            except (TypeError, ValueError, OverflowError):
                return None
            if not (0 < source_w < math.inf and 0 < source_h < math.inf):
                return None
        else:
            source_w, source_h = width, height
        x0, top, x1, bottom = bounds
        return (max(x0 / source_w, 0.0) * width, max(top / source_h, 0.0) * height, min(x1 / source_w, 1.0) * width, min(bottom / source_h, 1.0) * height)

    @staticmethod
    def _format_line_tag(page_idx: int, bbox: _MinerUBBox) -> str:
        x0, top, x1, bottom = bbox
        return f"@@{page_idx + 1}\t{x0:.1f}\t{x1:.1f}\t{top:.1f}\t{bottom:.1f}##"

    def _line_tag(self, bx: dict[str, Any]) -> str:
        if positions := bx.get("_mineru_positions"):
            return "".join(self._format_line_tag(pos["page_idx"], pos["bbox"]) for pos in positions)
        page_idx = bx.get("page_idx")
        if not isinstance(page_idx, int) or page_idx < 0:
            return ""
        bounds = self._content_bbox_to_page_space(page_idx, bx.get("bbox", (0, 0, 0, 0)))
        return self._format_line_tag(page_idx, bounds) if bounds else ""

    def crop(self, text: str, ZM: int | float = 1, need_position: bool = False) -> Image.Image | tuple[Image.Image | None, list[tuple[int, int, int, int, int]] | None] | None:
        imgs = []
        poss = self.extract_positions(text)
        if not poss:
            if need_position:
                return None, None
            return

        if not getattr(self, "page_images", None):
            self.logger.warning("[MinerU] crop called without page images; skipping image generation.")
            if need_position:
                return None, None
            return

        page_count = len(self.page_images)

        filtered_poss = []
        for pns, left, right, top, bottom in poss:
            if not pns:
                self.logger.warning("[MinerU] Empty page index list in crop; skipping this position.")
                continue
            valid_pns = [p for p in pns if 0 <= p < page_count]
            if not valid_pns:
                self.logger.warning(f"[MinerU] All page indices {pns} out of range for {page_count} pages; skipping.")
                continue
            filtered_poss.append((valid_pns, left, right, top, bottom))

        poss = filtered_poss
        if not poss:
            self.logger.warning("[MinerU] No valid positions after filtering; skip cropping.")
            if need_position:
                return None, None
            return

        GAP = 6
        pos = poss[0]
        first_page_idx = pos[0][0]
        poss.insert(0, ([first_page_idx], pos[1], pos[2], max(0, pos[3] - 120), max(pos[3] - GAP, 0)))
        pos = poss[-1]
        last_page_idx = pos[0][-1]
        if not (0 <= last_page_idx < page_count):
            self.logger.warning(f"[MinerU] Last page index {last_page_idx} out of range for {page_count} pages; skipping crop.")
            if need_position:
                return None, None
            return
        last_page_height = self.page_images[last_page_idx].size[1]
        poss.append(
            (
                [last_page_idx],
                pos[1],
                pos[2],
                min(last_page_height, pos[4] + GAP),
                min(last_page_height, pos[4] + 120),
            )
        )

        positions = []
        for ii, (pns, left, right, top, bottom) in enumerate(poss):
            if bottom <= top:
                bottom = top + 2

            for pn in pns[1:]:
                if 0 <= pn - 1 < page_count:
                    bottom += self.page_images[pn - 1].size[1]
                else:
                    self.logger.warning(f"[MinerU] Page index {pn}-1 out of range for {page_count} pages during crop; skipping height accumulation.")

            if not (0 <= pns[0] < page_count):
                self.logger.warning(f"[MinerU] Base page index {pns[0]} out of range for {page_count} pages during crop; skipping this segment.")
                continue

            img0 = self.page_images[pns[0]]
            x0, y0, x1, y1 = max(0, int(left)), max(0, int(top)), min(int(right), img0.size[0]), int(min(bottom, img0.size[1]))
            if x0 > x1:
                x0, x1 = x1, x0
            if y0 > y1:
                y0, y1 = y1, y0
            if x1 <= x0 or y1 <= y0:
                continue
            crop0 = img0.crop((x0, y0, x1, y1))
            imgs.append(crop0)
            if 0 < ii < len(poss) - 1:
                positions.append((pns[0] + self.page_from, x0, x1, y0, y1))

            bottom -= img0.size[1]
            for pn in pns[1:]:
                if not (0 <= pn < page_count):
                    self.logger.warning(f"[MinerU] Page index {pn} out of range for {page_count} pages during crop; skipping this page.")
                    continue
                page = self.page_images[pn]
                x0, y0, x1, y1 = max(0, int(left)), 0, min(int(right), page.size[0]), int(min(bottom, page.size[1]))
                if x0 > x1:
                    x0, x1 = x1, x0
                if y0 > y1:
                    y0, y1 = y1, y0
                if x1 <= x0 or y1 <= y0:
                    bottom -= page.size[1]
                    continue
                cimgp = page.crop((x0, y0, x1, y1))
                imgs.append(cimgp)
                if 0 < ii < len(poss) - 1:
                    positions.append((pn + self.page_from, x0, x1, y0, y1))
                bottom -= page.size[1]

        if not imgs:
            if need_position:
                return None, None
            return

        height = 0
        for img in imgs:
            height += img.size[1] + GAP
        height = int(height)
        width = int(np.max([i.size[0] for i in imgs]))
        pic = Image.new("RGB", (width, height), (245, 245, 245))
        height = 0
        for ii, img in enumerate(imgs):
            if ii == 0 or ii + 1 == len(imgs):
                img = img.convert("RGBA")
                overlay = Image.new("RGBA", img.size, (0, 0, 0, 0))
                overlay.putalpha(128)
                img = Image.alpha_composite(img, overlay).convert("RGB")
            pic.paste(img, (0, int(height)))
            height += img.size[1] + GAP

        if need_position:
            return pic, positions
        return pic

    @staticmethod
    def extract_positions(txt: str):
        poss = []
        for tag in re.findall(r"@@[0-9-]+\t[0-9.\t]+##", txt):
            pn, left, right, top, bottom = tag.strip("#").strip("@").split("\t")
            left, right, top, bottom = float(left), float(right), float(top), float(bottom)
            poss.append(([int(p) - 1 for p in pn.split("-")], left, right, top, bottom))
        return poss

    @staticmethod
    def _find_middle_json(output_dir: Path, subdir: Path, file_stem: str, safe_stem: str) -> Path | None:
        # Pair with the already selected content list. A recursive generic
        # middle.json can belong to another document in the same extraction.
        names = tuple(dict.fromkeys((f"{file_stem}_middle.json", f"{safe_stem}_middle.json")))
        for base in dict.fromkeys((subdir, output_dir)):
            candidates = [base / name for name in names if Path(name).name == name]
            if base == subdir and len(list(base.glob("*content_list.json"))) == 1:
                candidates.append(base / "middle.json")
            for candidate in candidates:
                if candidate.is_file() and candidate.resolve().is_relative_to(output_dir.resolve()):
                    return candidate
        return None

    @classmethod
    def _normalize_match_text(cls, text: str) -> str:
        return re.sub(r"\s+", "", cls._sanitize_section_text(text)).casefold()

    @classmethod
    def _table_match_text(cls, output: dict[str, Any]) -> str:
        text = str(output.get("table_body") or "")
        for key in ("table_caption", "table_footnote"):
            text += "".join(str(value) for value in output.get(key) or [])
        return cls._normalize_match_text(text)

    @classmethod
    def _middle_block_text(cls, value: Any) -> str:
        parts = []

        def collect(node: Any) -> None:
            if isinstance(node, str):
                parts.append(node)
            elif isinstance(node, list):
                for item in node:
                    collect(item)
            elif isinstance(node, dict):
                for key, child in node.items():
                    if key not in {"type", "bbox", "page_idx", "page_size", "img_path", "image_path"}:
                        collect(child)

        collect(value)
        return cls._normalize_match_text(" ".join(parts))

    def _iter_middle_blocks(self, middle_data: dict[str, Any]) -> Iterator[dict[str, Any]]:
        pages = middle_data.get("pdf_info")
        if not isinstance(pages, list):
            return
        for index, page in enumerate(pages):
            if not isinstance(page, dict):
                continue
            idx = page.get("page_idx", index)
            if not isinstance(idx, int) or idx < 0:
                continue
            for key in ("para_blocks", "preproc_blocks"):
                if not isinstance(page.get(key), list):
                    continue
                for block in page[key]:
                    if not isinstance(block, dict) or block.get("type") != "table":
                        continue
                    bbox = self._middle_bbox_to_page_space(idx, block.get("bbox"), page.get("page_size"))
                    if bbox and bbox[0] < bbox[2] and bbox[1] < bbox[3]:
                        yield {"type": "table", "page_idx": idx, "bbox": bbox, "text": self._middle_block_text(block)}

    @staticmethod
    def _overlap_ratio(a: _MinerUBBox, b: _MinerUBBox) -> float:
        left, top, right, bottom = a
        width = max(0.0, min(right, b[2]) - max(left, b[0]))
        height = max(0.0, min(bottom, b[3]) - max(top, b[1]))
        return width * height / max((right - left) * (bottom - top), 1.0)

    def _middle_positions_for_output(self, output: dict[str, Any], middle_blocks: list[dict[str, Any]]) -> list[dict[str, Any]]:
        page = output.get("page_idx")
        if output.get("type") != MinerUContentType.TABLE or not isinstance(page, int):
            return []
        bounds = self._content_bbox_to_page_space(page, output.get("bbox"))
        if not bounds:
            return []
        # Anchor in the source region before matching any continuation text.
        anchors = [b for b in middle_blocks if b["type"] == "table" and b["page_idx"] == page and self._overlap_ratio(bounds, b["bbox"]) >= 0.5]
        if not anchors:
            return []
        anchor = max(anchors, key=lambda b: self._overlap_ratio(bounds, b["bbox"]))
        positions = [{"page_idx": page, "bbox": anchor["bbox"]}]
        target = self._table_match_text(output)
        seen = {anchor["text"]}
        for block in middle_blocks:
            idx, text = block["page_idx"], block["text"]
            if idx <= page or block["type"] != "table" or block.get("standalone"):
                continue
            if idx > positions[-1]["page_idx"] + 1:
                break
            # A repeated header, separate table, or duplicate preproc block
            # must not make us point to another region or a distant page.
            if len(text) < 4 or text in seen or text not in target:
                continue
            seen.add(text)
            if idx == positions[-1]["page_idx"] and self._overlap_ratio(positions[-1]["bbox"], block["bbox"]) >= 0.5:
                continue
            positions.append({"page_idx": idx, "bbox": block["bbox"]})
        return positions

    def _enrich_outputs_with_middle_positions(self, outputs: list[dict[str, Any]], middle_json: Path) -> None:
        try:
            with middle_json.open(encoding="utf-8") as stream:
                middle_data = json.load(stream)
        except (OSError, ValueError, RecursionError):
            self.logger.warning("[MinerU] Cannot read middle JSON, keeping content-list positions.")
            return
        if not isinstance(middle_data, dict):
            return
        blocks = sorted(self._iter_middle_blocks(middle_data), key=lambda b: (b["page_idx"], b["bbox"][1], b["bbox"][0]))
        if not blocks:
            return
        tables = [o for o in outputs if o.get("type") == MinerUContentType.TABLE and isinstance(o.get("page_idx"), int)]
        primary = defaultdict(list)
        for table in tables:
            if bbox := self._content_bbox_to_page_space(table["page_idx"], table.get("bbox")):
                primary[table["page_idx"]].append(bbox)
        for block in blocks:
            block["standalone"] = any(self._overlap_ratio(bbox, block["bbox"]) >= 0.5 for bbox in primary[block["page_idx"]])
        for table in tables:
            positions = self._middle_positions_for_output(table, blocks)
            if len(positions) > 1:
                table["_mineru_positions"] = positions

    def _read_output(self, output_dir: Path, file_stem: str, method: str = "auto", backend: str = "pipeline") -> list[dict[str, Any]]:
        # mirror MinerU's sanitize_filename to align ZIP naming
        def _sanitize_filename(name: str) -> str:
            sanitized = re.sub(r"[/\\\.]{2,}|[/\\]", "", name)
            sanitized = re.sub(r"[^\w.-]", "_", sanitized, flags=re.UNICODE)
            if sanitized.startswith("."):
                sanitized = "_" + sanitized[1:]
            return sanitized or "unnamed"

        safe_stem = _sanitize_filename(file_stem)
        stem_dirs = tuple(dict.fromkeys((file_stem, safe_stem)))
        content_names = tuple(f"{stem}_content_list.json" for stem in stem_dirs)
        parse_subdir = None
        if backend.startswith("pipeline"):
            parse_subdir = method
        elif backend.startswith("hybrid"):
            parse_subdir = f"hybrid_{method}"
        elif backend.startswith("vlm"):
            parse_subdir = "vlm"

        self.logger.info(f"[MinerU] Expected output files: {', '.join(content_names)}")
        self.logger.info(f"[MinerU] Searching output in: {output_dir}")
        preferred = list(dict.fromkeys([*(output_dir / name for name in content_names), output_dir / safe_stem / f"{safe_stem}_content_list.json"]))
        json_file = next((path for path in preferred if path.is_file()), None)
        if json_file is None:
            # Use a constant glob: document names may contain literal [] or ?.
            candidates = sorted(path for path in output_dir.rglob("*content_list.json") if path.is_file() and (path.name == "content_list.json" or path.name.endswith("_content_list.json")))

            def priority(candidate: Path) -> tuple[int, int] | None:
                parent = candidate.relative_to(output_dir).parent
                in_method = parse_subdir is not None and parent.name == parse_subdir
                # A distant ancestor is not enough: report/other/auto belongs
                # to another document, even though "report" occurs in the path.
                in_document = parent.name in stem_dirs or (in_method and parent.parent.name in stem_dirs)
                if candidate.name in content_names:
                    return (0 if in_method else 1, content_names.index(candidate.name))
                if in_document:
                    return (2 if in_method else 3, 0 if candidate.name == "content_list.json" else 1)
                if candidate.name != "content_list.json":
                    prefix = candidate.name.removesuffix("_content_list.json")
                    # Require a name boundary; report2/reporting are not report.
                    if any(prefix.startswith(f"{stem}{separator}") for stem in stem_dirs for separator in ("_", "-", ".")):
                        return (4 if in_method else 5, 0)
                # After ZIP root stripping, the document directory may be gone.
                # Only accept a generic file in root/method when it is the sole
                # result. Arbitrary recursive generic files have no identity.
                elif len(candidates) == 1 and (parent == Path(".") or (in_method and parent.parent == Path("."))):
                    return (6, 0)
                return None

            ranked: dict[tuple[int, int], list[Path]] = {}
            for candidate in candidates:
                rank = priority(candidate)
                if rank is None:
                    self.logger.info(f"[MinerU] Skip unrelated fallback candidate: {candidate}")
                    continue
                ranked.setdefault(rank, []).append(candidate)
            if ranked:
                matches = ranked[min(ranked)]
                if len(matches) > 1:
                    raise ValueError(f"[MinerU] Ambiguous output files for {file_stem!r}: {', '.join(str(path) for path in matches)}")
                json_file = matches[0]

        if json_file is None:
            raise FileNotFoundError(f"[MinerU] Missing output file for {file_stem!r}, tried: {', '.join(str(path) for path in preferred)}; searched recursively in {output_dir}")

        # All resource paths are relative to the actual selected JSON file.
        subdir = json_file.parent
        self.logger.info(f"[MinerU] Reading output file: {json_file}")
        with open(json_file, encoding="utf-8") as f:
            data = json.load(f)

        for item in data:
            item.pop("_mineru_positions", None)
        selected_stem = json_file.name.removesuffix("_content_list.json") if json_file.name != "content_list.json" else file_stem
        middle = self._find_middle_json(output_dir, subdir, selected_stem, safe_stem)
        if middle:
            self._enrich_outputs_with_middle_positions(data, middle)
        for item in data:
            for key in ("img_path", "table_img_path", "equation_img_path"):
                if item.get(key):
                    item[key] = str((subdir / item[key]).resolve())
        return data

    @staticmethod
    def _sanitize_section_text(section: str) -> str:
        """Strip recognized HTML markup, preserving comparison/math text."""
        section = html.unescape(section)
        section = re.sub(r"(?is)<\s*br\s*/?\s*>", "\n", section)
        section = re.sub(r"(?is)</\s*(?:p|div|li|tr|h[1-6]|table|caption)\s*>", "\n", section)
        section = re.sub(r"(?is)</\s*(?:td|th)\s*>", "\t", section)
        # A generic <[^>]+> also eats 'x < y and y > z' and mathematical
        # expressions. Restrict removal to actual HTML elements.
        tags = r"(?:html|body|table|thead|tbody|tfoot|tr|td|th|caption|p|div|span|a|b|i|u|em|strong|sup|sub|code|pre|ul|ol|li|h[1-6]|img|hr|br|font|small|blockquote)"
        section = re.sub(r"(?is)</?" + tags + r"(?:\s+[^<>]*?)?\s*/?>", "", section)
        section = re.sub(r"[ \t]+\n", "\n", section)
        section = re.sub(r"\n{3,}", "\n\n", section)
        return section.strip()

    def _select_configured_pages(self, outputs: list[dict[str, Any]], page_ranges: list[tuple[int, int]] | None, page_from: int) -> list[dict[str, Any]]:
        if not page_ranges:
            return outputs
        # The content-list numbers pages relative to the submitted API range.
        spans = [(int(start) - 1, int(end) - 1) for start, end in page_ranges]
        selected = []
        for output in outputs:
            page_idx = output.get("page_idx")
            if page_idx is None or any(start <= page_from + page_idx < end for start, end in spans):
                if positions := output.get("_mineru_positions"):
                    output = dict(output)
                    visible = [pos for pos in positions if any(start <= page_from + pos["page_idx"] < end for start, end in spans)]
                    output.pop("_mineru_positions")
                    if len(visible) > 1:
                        output["_mineru_positions"] = visible
                selected.append(output)
        return selected

    def _transfer_to_sections(self, outputs: list[dict[str, Any]], parse_method: str | None = None, table_enable: bool = False) -> list[tuple[str, str] | tuple[str, str, str]]:
        sections = []
        parse_method = (parse_method or "raw").lower()
        for output in outputs:
            output_type = output.get("type")
            if output_type == MinerUContentType.TABLE and table_enable and parse_method in {"naive", "manual", "paper"}:
                continue
            match output_type:
                case MinerUContentType.TEXT:
                    section = output.get("text", "")
                case MinerUContentType.TABLE:
                    section = output.get("table_body", "") + "\n".join(output.get("table_caption", [])) + "\n".join(output.get("table_footnote", []))
                    if not section.strip():
                        section = "FAILED TO PARSE TABLE"
                case MinerUContentType.IMAGE:
                    section = "".join(output.get("image_caption", [])) + "\n" + "".join(output.get("image_footnote", []))
                    description = (output.get("vlm_description") or "").strip()
                    if description:
                        section = section.strip("\n") + "\n" + description if section.strip() else description
                case MinerUContentType.EQUATION:
                    section = output.get("text", "")
                case MinerUContentType.CODE:
                    section = output.get("code_body", "") + "\n".join(output.get("code_caption", []))
                case MinerUContentType.LIST:
                    section = "\n".join(output.get("list_items", []))
                case MinerUContentType.HEADER | MinerUContentType.FOOTER | MinerUContentType.PAGE_NUMBER | MinerUContentType.DISCARDED:
                    continue
                case _:
                    self.logger.debug("[MinerU] Skip unsupported section type=%s", output.get("type"))
                    continue

            if output_type == MinerUContentType.TABLE and not table_enable:
                section = self._sanitize_section_text(section)
            if not section.strip():
                self.logger.debug("[MinerU] Skip section after sanitization: type=%s", output.get("type"))
                continue

            if section and parse_method in {"manual", "pipeline"}:
                sections.append((section, output["type"], self._line_tag(output)))
            elif section and parse_method == "paper":
                sections.append((section + self._line_tag(output), output["type"]))
            else:
                sections.append((section, self._line_tag(output)))
        return sections

    def _transfer_to_tables(self, outputs: list[dict[str, Any]], table_enable: bool = True) -> list[tuple[tuple[None, str], list[tuple[int, float, float, float, float]]]]:
        tables = []
        if not table_enable:
            return tables
        for output in outputs:
            if output.get("type") != MinerUContentType.TABLE:
                continue
            text = output.get("table_body", "") + "\n".join(output.get("table_caption", [])) + "\n".join(output.get("table_footnote", []))
            if not text.strip():
                self.logger.warning("[MinerU] Empty table content at page_idx=%s; using fallback text.", output.get("page_idx"))
                text = "FAILED TO PARSE TABLE"
            tag = self._line_tag(output)
            positions = [(page + self.page_from, left, right, top, bottom) for pages, left, right, top, bottom in self.extract_positions(tag) for page in pages]
            tables.append(((None, text), positions))
        return tables

    def _enhance_images_with_vlm(self, outputs: list[dict[str, Any]], vision_model: Any, callback: Callable[..., Any] | None = None, language: str = "English", output_dir: Path | None = None) -> None:
        """Add optional image descriptions with at most four jobs in flight."""
        from concurrent.futures import ThreadPoolExecutor, as_completed
        from contextlib import closing
        from copy import copy

        image_jobs: list[tuple[int, dict[str, Any]]] = []
        output_root = output_dir.resolve() if output_dir is not None else None
        for idx, item in enumerate(outputs):
            if item.get("type") != MinerUContentType.IMAGE or not item.get("img_path"):
                continue
            path = Path(item["img_path"])
            if output_root is not None and not path.resolve().is_relative_to(output_root):
                self.logger.warning("[MinerU] Skipping image #%s outside parser output directory", idx)
                continue
            if path.is_file():
                image_jobs.append((idx, item))
        if not image_jobs:
            return

        from core.app.picture import vision_llm_chunk
        from core.prompts.generator import vision_llm_figure_describe_prompt

        if getattr(vision_model, "db", None) is not None:
            # Explicit callers may pass a session-bound bundle too. Clone only
            # its wrapper: preserve the caller's bundle/session/transaction,
            # while workers share the provider client without touching its DB.
            detached_model = copy(vision_model)
            if detached_model is vision_model:
                raise TypeError("Cannot isolate a session-bound vision model")
            detached_model.db = None
            vision_model = detached_model

        if callback:
            callback(0.78, f"[MinerU] Generating VLM descriptions for {len(image_jobs)} images...")

        # The shared local prompt helper has no language argument yet. Keep its
        # figure rules, and apply the resolved language here without changing
        # other parsers' prompts.
        prompt = vision_llm_figure_describe_prompt() + f"\n\nWrite descriptions in {language or 'English'}, preserving visible text verbatim."

        def worker(idx: int, item: dict[str, Any]) -> tuple[int, str]:
            def report(prog: float | int, msg: str) -> None:
                if prog < 0:
                    self.logger.warning("[MinerU] VLM description failed for image #%s: %s", idx, msg)

            try:
                with closing(Image.open(item["img_path"])) as image:
                    image.load()
                    description = vision_llm_chunk(binary=image, vision_model=vision_model, prompt=prompt, callback=report)
                return idx, (description or "").strip()
            except Exception as exc:
                self.logger.warning("[MinerU] VLM description failed for image #%s: %s", idx, exc)
                return idx, ""

        max_workers = 4
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            # Bound queued futures as well as active calls for long documents.
            for offset in range(0, len(image_jobs), max_workers):
                futures = [executor.submit(worker, idx, item) for idx, item in image_jobs[offset : offset + max_workers]]
                for future in as_completed(futures):
                    idx, description = future.result()
                    if description:
                        outputs[idx]["vlm_description"] = description

    def parse_pdf(
        self,
        filepath: str | PathLike[str],
        binary: BytesIO | bytes | None,
        callback: Callable[..., Any] | None = None,
        *,
        output_dir: str | None = None,
        backend: str = "pipeline",
        server_url: str | None = None,
        delete_output: bool = True,
        parse_method: str = "raw",
        page_from: int = 0,
        page_to: int = MAXIMUM_PAGE_NUMBER,
        **kwargs: Any,
    ) -> tuple[list[tuple[str, str] | tuple[str, str, str]], list[Any]]:
        import shutil

        request_timeout = float(kwargs.get("request_timeout", 1800))
        if not math.isfinite(request_timeout) or request_timeout <= 0:
            raise ValueError("MinerU request timeout must be positive and finite")
        self.outlines = extract_pdf_outlines(binary if binary is not None else filepath)
        temp_pdf = None
        created_tmp_dir = False

        parser_cfg = kwargs.get("parser_config", {})
        lang = parser_cfg.get("mineru_lang") or kwargs.get("lang") or "English"
        mineru_lang_code = LANGUAGE_TO_MINERU_MAP.get(lang, "ch")  # Defaults to Chinese if not matched
        mineru_method_raw_str = parser_cfg.get("mineru_parse_method", "auto")
        enable_formula = parser_cfg.get("mineru_formula_enable", True)
        enable_table = parser_cfg.get("mineru_table_enable", True)

        # remove spaces, or mineru crash, and _read_output fail too
        file_path = Path(filepath)
        pdf_file_name = file_path.stem.replace(" ", "") + ".pdf"
        pdf_file_path_valid = os.path.join(file_path.parent, pdf_file_name)

        if binary:
            temp_dir = Path(tempfile.mkdtemp(prefix="mineru_bin_pdf_"))
            temp_pdf = temp_dir / pdf_file_name
            with open(temp_pdf, "wb") as f:
                f.write(binary)
            pdf = temp_pdf
            self.logger.info(f"[MinerU] Received binary PDF -> {temp_pdf}")
            if callback:
                callback(0.15, f"[MinerU] Received binary PDF -> {temp_pdf}")
        else:
            if pdf_file_path_valid != filepath:
                self.logger.info(f"[MinerU] Remove all space in file name: {pdf_file_path_valid}")
                shutil.move(filepath, pdf_file_path_valid)
            pdf = Path(pdf_file_path_valid)
            if not pdf.exists():
                if callback:
                    callback(-1, f"[MinerU] PDF not found: {pdf}")
                raise FileNotFoundError(f"[MinerU] PDF not found: {pdf}")

        if output_dir:
            out_dir = Path(output_dir)
            out_dir.mkdir(parents=True, exist_ok=True)
        else:
            out_dir = Path(tempfile.mkdtemp(prefix="mineru_pdf_"))
            created_tmp_dir = True

        self.logger.info(f"[MinerU] Output directory: {out_dir} backend={backend} api={self.mineru_api} server_url={server_url or self.mineru_server_url}")
        if callback:
            callback(0.15, f"[MinerU] Output directory: {out_dir}")

        try:
            self.__images__(pdf, zoomin=1, page_from=page_from, page_to=page_to, callback=callback)
            options = MinerUParseOptions(
                backend=MinerUBackend(backend),
                lang=MinerULanguage(mineru_lang_code),
                method=MinerUParseMethod(mineru_method_raw_str),
                server_url=server_url,
                delete_output=delete_output,
                parse_method=parse_method,
                formula_enable=enable_formula,
                table_enable=enable_table,
                request_timeout=request_timeout,
            )
            final_out_dir = self._run_mineru(pdf, out_dir, options, callback=callback, page_from=page_from, page_to=page_to)
            outputs = self._read_output(final_out_dir, pdf.stem, method=mineru_method_raw_str, backend=backend)
            outputs = self._select_configured_pages(outputs, parser_cfg.get("pages"), page_from)
            self.logger.info(f"[MinerU] Parsed {len(outputs)} blocks from PDF.")
            if callback:
                callback(0.75, f"[MinerU] Parsed {len(outputs)} blocks from PDF.")

            vision_model = kwargs.get("vision_model")
            if vision_model is not None:
                try:
                    self._enhance_images_with_vlm(outputs, vision_model, callback=callback, language=lang, output_dir=final_out_dir)
                except Exception as exc:
                    self.logger.warning("[MinerU] VLM image enhancement failed: %s. Continuing without descriptions.", exc)

            sections = self._transfer_to_sections(outputs, parse_method, enable_table)
            tables = self._transfer_to_tables(outputs, enable_table) if (parse_method or "raw").lower() in {"naive", "manual", "paper"} else []
            return sections, tables
        finally:
            if temp_pdf and temp_pdf.exists():
                try:
                    temp_pdf.unlink()
                    temp_pdf.parent.rmdir()
                except Exception:
                    pass
            if delete_output and created_tmp_dir and out_dir.exists():
                try:
                    shutil.rmtree(out_dir)
                except Exception:
                    pass


if __name__ == "__main__":
    parser = MinerUParser("mineru")
    ok, reason = parser.check_installation()
    print("MinerU available:", ok)

    filepath = ""
    with open(filepath, "rb") as file:
        outputs = parser.parse_pdf(filepath=filepath, binary=file.read())
        for output in outputs:
            print(output)
