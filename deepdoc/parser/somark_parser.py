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
"""SoMark document parser adapter.

Bridges RAGFlow's PDF parsing pipeline to the SoMark async HTTP API.
Submits a PDF, polls the async task until completion,
then maps SoMark's structured JSON blocks into the (text, layout_type, line_tag)
triples that RAGFlow's downstream chunker expects.
"""

import json
import logging
import math
import os
import random
import re
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from enum import StrEnum
from io import BytesIO
from os import PathLike
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import numpy as np
import pdfplumber
import requests
from PIL import Image

from common import model_http
from common.constants import MAXIMUM_PAGE_NUMBER
from common.ssrf_guard import assert_url_is_safe, pin_dns
from deepdoc.parser.pdf_parser import RAGFlowPdfParser
from deepdoc.parser.utils import extract_pdf_outlines, slice_pdf_pages


class SoMarkBlockType(StrEnum):
    """All block.type values returned by SoMark JSON output."""

    TEXT = "text"
    TITLE = "title"
    FIGURE = "figure"
    FIGURE_CAPTION = "figure_caption"
    TABLE = "table"
    TABLE_CAPTION = "table_caption"
    HEADER = "header"
    FOOTER = "footer"
    FOOTNOTE = "footnote"
    SIDER = "sider"
    CATE = "cate"
    CATE_ITEM = "cate_item"
    CODE = "code"
    CHOICE = "choice"
    BLANK = "blank"
    QRCODE = "qrcode"
    STAMP = "stamp"
    REFERENCE = "reference"
    EQUATION = "equation"
    CS = "cs"
    CS_EQUATION = "cs_equation"


# Map each SoMark type to RAGFlow's internal layout type.
# Internal types used downstream: text / table / image / equation / code / discarded.
SOMARK_TYPE_TO_RAGFLOW = {
    SoMarkBlockType.TEXT: "text",
    SoMarkBlockType.TITLE: "text",
    SoMarkBlockType.FIGURE: "image",
    SoMarkBlockType.FIGURE_CAPTION: "text",
    SoMarkBlockType.TABLE: "table",
    SoMarkBlockType.TABLE_CAPTION: "text",
    SoMarkBlockType.FOOTNOTE: "text",
    SoMarkBlockType.SIDER: "text",
    SoMarkBlockType.CODE: "code",
    SoMarkBlockType.CHOICE: "text",
    SoMarkBlockType.REFERENCE: "text",
    SoMarkBlockType.EQUATION: "equation",
    SoMarkBlockType.CS: "image",
    SoMarkBlockType.CS_EQUATION: "text",
    SoMarkBlockType.QRCODE: "image",
    SoMarkBlockType.STAMP: "image",
    # header/footer resolved at runtime based on keep_header_footer flag.
    # cate/cate_item/blank are always discarded.
}

# Block types that are always dropped (TOC noise, empty form fields).
ALWAYS_DISCARDED = {
    SoMarkBlockType.CATE,
    SoMarkBlockType.CATE_ITEM,
    SoMarkBlockType.BLANK,
}


class SoMarkAPIError(RuntimeError):
    """Raised when SoMark API returns a non-zero ``code`` or HTTP failure."""


class SoMarkParser(RAGFlowPdfParser):
    """Parse a PDF via SoMark's async HTTP API and convert blocks to RAGFlow sections."""

    SUBMIT_PATH = "/parse/async"
    CHECK_PATH = "/parse/async_check"
    USAGE_PATH = "/usage"

    # /usage quota check only works in SaaS; private deployments fall back
    # to a generic HEAD health check.
    SAAS_BASE_URL = "https://somark.cn/api/v1"
    USAGE_REQUEST_TIMEOUT = 10  # /usage request timeout

    # SoMark error codes
    QPS_LIMIT_CODE = 1124  # rate limited; retry with backoff when hit during submission
    INVALID_API_KEY_CODE = 1107  # returned by /usage check when API key is invalid

    # Submission phase: retry "concurrency slots full" rejections within a fixed budget
    SUBMIT_BUDGET_SECONDS = 10 * 60  # total submission retry budget (10 min)
    SUBMIT_BACKOFF_BASE_SECONDS = 1.0  # initial backoff interval
    SUBMIT_BACKOFF_MAX_SECONDS = 10.0  # max single backoff interval
    SUBMIT_BACKOFF_JITTER_SECONDS = 0.5  # jitter to avoid thundering herd from concurrent callers
    SUBMIT_REQUEST_TIMEOUT = 60  # single submit request timeout

    # Polling phase: keep querying task status until success / failure / budget exhausted
    POLL_BUDGET_SECONDS = 10 * 60  # max time to wait for a single task
    POLL_INTERVAL_BASE_SECONDS = 2.0  # initial polling interval
    POLL_INTERVAL_MAX_SECONDS = 10.0  # max polling interval for long-running tasks
    POLL_INTERVAL_GROWTH = 1.5  # multiplier applied after each poll
    POLL_REQUEST_TIMEOUT = 30  # single poll request timeout

    def __init__(
        self,
        base_url: str,
        api_key: str = "",
        *,
        image_format: str = "url",
        formula_format: str = "latex",
        table_format: str = "html",
        cs_format: str = "image",
        enable_text_cross_page: bool = False,
        enable_table_cross_page: bool = False,
        enable_title_level_recognition: bool = False,
        enable_inline_image: bool = False,
        enable_table_image: bool = True,
        enable_image_understanding: bool = True,
        keep_header_footer: bool = False,
    ) -> None:
        self.base_url = base_url.strip().rstrip("/")
        # Intentionally NOT stripping: caller may want to pass raw key as-is
        # (e.g. for verification where whitespace would also be reported back).
        self.api_key = api_key
        self.element_formats = {
            "image": image_format.strip().lower(),
            "formula": formula_format.strip().lower(),
            "table": table_format.strip().lower(),
            "cs": cs_format.strip().lower(),
        }
        self.feature_config = {
            "enable_text_cross_page": bool(enable_text_cross_page),
            "enable_table_cross_page": bool(enable_table_cross_page),
            "enable_title_level_recognition": bool(enable_title_level_recognition),
            "enable_inline_image": bool(enable_inline_image),
            "enable_table_image": bool(enable_table_image),
            "enable_image_understanding": bool(enable_image_understanding),
            "keep_header_footer": bool(keep_header_footer),
        }
        self.outlines: list = []
        self.logger = logging.getLogger(self.__class__.__name__)

    # ---------------------------------------------------------------------
    # Reachability check
    # ---------------------------------------------------------------------
    @contextmanager
    def _destination(self) -> Iterator[requests.Session]:
        # Only the deployment operator may opt into a private endpoint. Tenant
        # configuration cannot supply a redirect or override the resolved address.
        local = model_http.configured_endpoint(self.base_url, os.getenv("SOMARK_BASE_URL"))
        pin = nullcontext() if local else pin_dns(*assert_url_is_safe(self.base_url))
        with pin, requests.Session() as session:
            session.trust_env = False
            yield session

    def _is_http_endpoint_valid(self, url: str, timeout: float = 5.0) -> bool:
        try:
            with self._destination() as session:
                response = session.head(url, timeout=timeout, allow_redirects=False)
            return 200 <= response.status_code < 300 or response.status_code in {404, 405}
        except (requests.RequestException, ValueError):
            return False

    def check_installation(self, timeout: float | None = None) -> tuple[bool, str]:
        if not self.base_url:
            return False, "[SoMark] SOMARK_BASE_URL not configured."
        endpoint = urlsplit(self.base_url)
        if any(ord(ch) < 32 for ch in self.base_url) or endpoint.scheme not in {"http", "https"} or not endpoint.hostname or endpoint.username is not None or endpoint.query or endpoint.fragment:
            return False, "[SoMark] SOMARK_BASE_URL must start with http:// or https://."

        # SaaS deployment: hit /usage to verify API key validity and remaining quota.
        host = endpoint.hostname.lower().rstrip(".")
        if host in {"somark.cn", "somark.ai"} or host.endswith((".somark.cn", ".somark.ai")):
            if endpoint.scheme != "https" or not self.api_key.strip():
                return False, "[SoMark] Hosted parsing requires HTTPS and an API key."
            return self._check_saas_usage(timeout)

        # Private deployment: use a cheap HEAD health check.
        if not self._is_http_endpoint_valid(self.base_url, min(5.0, timeout or 5.0)):
            return False, "[SoMark] server unreachable."
        return True, ""

    def _check_saas_usage(self, timeout: float | None = None) -> tuple[bool, str]:
        """Verify api_key and remaining quota against the hosted SoMark service.

        Treats two specific business outcomes as user-facing errors:
          - ``code == 1107``: invalid API key.
          - ``code == 0`` but both ``remaining_paid_pages`` and
            ``remaining_free_pages_this_month`` are 0: out of parse quota.
        """
        url = f"{self.base_url}{self.USAGE_PATH}"
        data = self._auth_field()
        try:
            with self._destination() as session:
                resp = session.post(url, data=data, timeout=min(timeout, self.USAGE_REQUEST_TIMEOUT) if timeout else self.USAGE_REQUEST_TIMEOUT, allow_redirects=False)
        except (requests.RequestException, ValueError):
            return False, "[SoMark] usage check failed"

        if not 200 <= resp.status_code < 300:
            return False, (f"[SoMark] usage HTTP {resp.status_code}")

        try:
            body = resp.json()
        except ValueError:
            return False, (f"[SoMark] usage non-JSON response ({resp.status_code})")

        if not isinstance(body, dict):
            return False, "[SoMark] Invalid usage response"
        code = body.get("code")

        if code == self.INVALID_API_KEY_CODE:
            return False, "[SoMark] Invalid API key"

        if code != 0:
            return False, f"[SoMark] usage error code={code}"

        usage = body.get("data") or {}
        if not isinstance(usage, dict):
            return False, "[SoMark] Invalid usage data"
        paid = usage.get("remaining_paid_pages") or 0
        free = usage.get("remaining_free_pages_this_month") or 0
        if not any(type(remaining) in {float, int} and remaining > 0 for remaining in (paid, free)):
            return False, ("[SoMark] insufficient parse pages (remaining_paid_pages=0, remaining_free_pages_this_month=0)")

        return True, ""

    # ---------------------------------------------------------------------
    # HTTP helpers
    # ---------------------------------------------------------------------
    def _auth_field(self) -> dict:
        """Return the api_key multipart field if configured; empty dict otherwise.

        SoMark's hosted API requires ``api_key``. Local deployments reject the
        field outright, so we omit it entirely when blank.
        """
        return {"api_key": self.api_key} if self.api_key else {}

    def _submit_task(self, pdf_path: Path, callback: Callable | None = None, *, stop_at: float = math.inf) -> str:
        url = f"{self.base_url}{self.SUBMIT_PATH}"
        data = {
            "output_formats": ["json"],
            "element_formats": json.dumps(self.element_formats, ensure_ascii=False),
            "feature_config": json.dumps(self.feature_config, ensure_ascii=False),
        }
        data.update(self._auth_field())

        if callback:
            callback(0.20, "[SoMark] submitting task")

        deadline = min(stop_at, time.monotonic() + self.SUBMIT_BUDGET_SECONDS)
        attempt = 0

        while True:
            if time.monotonic() >= deadline:
                raise SoMarkAPIError("[SoMark] submit timed out")
            try:
                with self._destination() as session, open(pdf_path, "rb") as fh:
                    files = {"file": (pdf_path.name, fh, "application/pdf")}
                    # multipart fields with list values must be sent as repeated tuples
                    form_data = []
                    for key, value in data.items():
                        if isinstance(value, list):
                            for v in value:
                                form_data.append((key, str(v)))
                        else:
                            form_data.append((key, str(value)))
                    resp = session.post(
                        url,
                        files=files,
                        data=form_data,
                        timeout=min(self.SUBMIT_REQUEST_TIMEOUT, max(0.1, deadline - time.monotonic())),
                        allow_redirects=False,
                    )
            except requests.RequestException as exc:
                raise SoMarkAPIError(f"[SoMark] submit failed: {exc}") from exc

            # Inline parsing so the QPS-limit code can be distinguished from
            # other business errors before raising.
            if not 200 <= resp.status_code < 300:
                raise SoMarkAPIError(f"[SoMark] submit HTTP {resp.status_code}")
            try:
                body = resp.json()
            except ValueError as exc:
                raise SoMarkAPIError(f"[SoMark] submit non-JSON response ({resp.status_code})") from exc

            if not isinstance(body, dict):
                raise SoMarkAPIError("[SoMark] invalid submit response")
            code = body.get("code")
            if code == 0:
                task_id = (body.get("data") or {}).get("task_id")
                if not isinstance(task_id, str) or not task_id:
                    raise SoMarkAPIError("[SoMark] submit returned no task_id")
                self.logger.info(f"[SoMark] task submitted, task_id={task_id} attempts={attempt + 1}")
                return task_id

            # QPS / concurrency rejection: exponential backoff within budget.
            if code == self.QPS_LIMIT_CODE:
                backoff = min(
                    self.SUBMIT_BACKOFF_BASE_SECONDS * (2**attempt),
                    self.SUBMIT_BACKOFF_MAX_SECONDS,
                )
                wait = backoff + random.random() * self.SUBMIT_BACKOFF_JITTER_SECONDS
                if time.monotonic() + wait > deadline:
                    raise SoMarkAPIError("[SoMark] submit blocked by QPS limit; retry budget exhausted")
                self.logger.info(
                    "[SoMark] submit hit QPS limit, retrying in %.2fs (attempt=%d)",
                    wait,
                    attempt + 1,
                )
                if callback:
                    callback(
                        0.20,
                        f"[SoMark] busy (QPS limit), backing off {wait:.2f}s before retry",
                    )
                time.sleep(wait)
                attempt += 1
                continue

            # Any other non-zero code: not retryable.
            raise SoMarkAPIError(f"[SoMark] submit business error code={code}")

    def _poll_task(self, task_id: str, callback: Callable | None = None, *, stop_at: float = math.inf) -> dict:
        url = f"{self.base_url}{self.CHECK_PATH}"
        deadline = min(stop_at, time.monotonic() + self.POLL_BUDGET_SECONDS)
        interval = self.POLL_INTERVAL_BASE_SECONDS
        started_at = time.monotonic()
        attempt = 0

        while time.monotonic() < deadline:
            # Sleep first: the task was just submitted, an immediate poll is wasteful.
            if time.monotonic() + interval >= deadline:
                break
            time.sleep(interval)
            attempt += 1

            data = {"task_id": task_id}
            data.update(self._auth_field())
            try:
                with self._destination() as session:
                    resp = session.post(url, data=data, timeout=min(self.POLL_REQUEST_TIMEOUT, max(0.1, deadline - time.monotonic())), allow_redirects=False)
            except requests.RequestException as exc:
                raise SoMarkAPIError(f"[SoMark] poll request failed: {exc}") from exc

            body = self._parse_json_body(resp, "poll")
            payload = body.get("data") or {}
            if not isinstance(payload, dict) or not payload.get("status"):
                raise SoMarkAPIError("[SoMark] missing task status")
            status = payload.get("status")
            elapsed = time.monotonic() - started_at

            if status == "SUCCESS":
                self.logger.info(f"[SoMark] task {task_id} completed after {attempt} poll(s) in {elapsed:.1f}s")
                result = payload.get("result")
                if not isinstance(result, dict) or not result:
                    raise SoMarkAPIError("[SoMark] SUCCESS but no result")
                return result
            if status == "FAILED":
                raise SoMarkAPIError(f"[SoMark] task {task_id} FAILED")

            if callback and attempt % 5 == 0:
                callback(
                    0.40,
                    f"[SoMark] still {status}, polled {attempt} time(s) (elapsed={elapsed:.1f}s, next in {interval:.1f}s)",
                )

            interval = min(
                interval * self.POLL_INTERVAL_GROWTH,
                self.POLL_INTERVAL_MAX_SECONDS,
            )

        raise SoMarkAPIError("[SoMark] timed out waiting for task result")

    @staticmethod
    def _parse_json_body(resp: requests.Response, stage: str) -> dict:
        if not 200 <= resp.status_code < 300:
            raise SoMarkAPIError(f"[SoMark] {stage} HTTP {resp.status_code}")
        try:
            body = resp.json()
        except ValueError as exc:
            raise SoMarkAPIError(f"[SoMark] {stage} non-JSON response ({resp.status_code})") from exc

        if not isinstance(body, dict):
            raise SoMarkAPIError(f"[SoMark] {stage} invalid response")
        code = body.get("code")
        if code != 0:
            raise SoMarkAPIError(f"[SoMark] {stage} business error code={code}")
        return body

    # ---------------------------------------------------------------------
    # Page image rendering
    # ---------------------------------------------------------------------
    def __images__(
        self,
        fnm: str | PathLike[str] | bytes,
        zoomin: int = 1,
        page_from: int = 0,
        page_to: int = MAXIMUM_PAGE_NUMBER,
        callback: Callable[..., Any] | None = None,
    ) -> None:
        self.page_from = page_from
        self.page_to = page_to
        try:
            ctx = pdfplumber.open(fnm) if isinstance(fnm, (str, PathLike)) else pdfplumber.open(BytesIO(fnm))
            with ctx as pdf:
                self.pdf = pdf
                self.page_images = [p.to_image(resolution=72 * zoomin, antialias=True).original for _, p in enumerate(self.pdf.pages[page_from:page_to])]
        except Exception as exc:
            self.page_images = None
            self.total_page = 0
            raise SoMarkAPIError("[SoMark] cannot render PDF") from exc

    # ---------------------------------------------------------------------
    # Position tagging (compatible with RAGFlow's extract_positions/crop)
    # ---------------------------------------------------------------------
    def _line_tag(self, bx: dict) -> str:
        """Build a ``@@page\\tx0\\tx1\\ty0\\ty1##`` tag.

        bx requires keys: ``page_idx`` (0-based), ``bbox`` ([x1,y1,x2,y2] in
        SoMark's reported pixel coordinates), ``page_size`` ({h,w}).
        """
        page_idx = bx.get("page_idx", 0)
        pn = [page_idx + 1]
        bbox = bx.get("bbox") or (0, 0, 0, 0)
        if len(bbox) != 4:
            bbox = (0, 0, 0, 0)
        x0, top, x1, bott = bbox
        page_size = bx.get("page_size") or {}
        src_w = page_size.get("w") or 1
        src_h = page_size.get("h") or 1

        if x0 > x1:
            x0, x1 = x1, x0
        if top > bott:
            top, bott = bott, top

        if hasattr(self, "page_images") and self.page_images and len(self.page_images) > page_idx:
            page_width, page_height = self.page_images[page_idx].size
            x0 = (x0 / src_w) * page_width
            x1 = (x1 / src_w) * page_width
            top = (top / src_h) * page_height
            bott = (bott / src_h) * page_height

        return "@@{}\t{:.1f}\t{:.1f}\t{:.1f}\t{:.1f}##".format("-".join(str(p) for p in pn), x0, x1, top, bott)

    @staticmethod
    def extract_positions(txt: str) -> list[tuple[list[int], float, float, float, float]]:
        poss = []
        for tag in re.findall(r"@@[0-9-]+\t[0-9.\t]+##", txt):
            pn, left, right, top, bottom = tag.strip("#").strip("@").split("\t")
            left, right, top, bottom = (
                float(left),
                float(right),
                float(top),
                float(bottom),
            )
            poss.append(([int(p) - 1 for p in pn.split("-")], left, right, top, bottom))
        return poss

    def crop(self, text: str, ZM: float = 1, need_position: bool = False) -> Any:
        """Image crop based on tags."""
        imgs = []
        poss = self.extract_positions(text)
        if not poss:
            return (None, None) if need_position else None
        if not getattr(self, "page_images", None):
            self.logger.warning("[SoMark] crop called without page images; skip.")
            return (None, None) if need_position else None

        page_count = len(self.page_images)
        filtered = []
        for pns, left, right, top, bottom in poss:
            valid_pns = [p for p in pns if 0 <= p < page_count]
            if valid_pns:
                filtered.append((valid_pns, left, right, top, bottom))
        if not filtered:
            return (None, None) if need_position else None
        poss = filtered

        max_width = max(np.max([right - left for (_, left, right, _, _) in poss]), 6)
        GAP = 6
        first = poss[0]
        poss.insert(
            0,
            (
                [first[0][0]],
                first[1],
                first[2],
                max(0, first[3] - 120),
                max(first[3] - GAP, 0),
            ),
        )
        last = poss[-1]
        last_pn = last[0][-1]
        if not (0 <= last_pn < page_count):
            return (None, None) if need_position else None
        last_h = self.page_images[last_pn].size[1]
        poss.append(
            (
                [last_pn],
                last[1],
                last[2],
                min(last_h, last[4] + GAP),
                min(last_h, last[4] + 120),
            )
        )

        positions = []
        for ii, (pns, left, right, top, bottom) in enumerate(poss):
            right = left + max_width
            if bottom <= top:
                bottom = top + 2
            for pn in pns[1:]:
                if 0 <= pn - 1 < page_count:
                    bottom += self.page_images[pn - 1].size[1]
            if not (0 <= pns[0] < page_count):
                continue
            base_img = self.page_images[pns[0]]
            x0, y0, x1, y1 = (
                int(left),
                int(top),
                int(right),
                int(min(bottom, base_img.size[1])),
            )
            if x0 > x1:
                x0, x1 = x1, x0
            if y0 > y1:
                y0, y1 = y1, y0
            if x1 <= x0 or y1 <= y0:
                continue
            imgs.append(base_img.crop((x0, y0, x1, y1)))
            if 0 < ii < len(poss) - 1:
                positions.append((pns[0] + self.page_from, x0, x1, y0, y1))
            bottom -= base_img.size[1]
            for pn in pns[1:]:
                if not (0 <= pn < page_count):
                    continue
                page = self.page_images[pn]
                x0, y0, x1, y1 = (
                    int(left),
                    0,
                    int(right),
                    int(min(bottom, page.size[1])),
                )
                if x0 > x1:
                    x0, x1 = x1, x0
                if y0 > y1:
                    y0, y1 = y1, y0
                if x1 <= x0 or y1 <= y0:
                    bottom -= page.size[1]
                    continue
                imgs.append(page.crop((x0, y0, x1, y1)))
                if 0 < ii < len(poss) - 1:
                    positions.append((pn + self.page_from, x0, x1, y0, y1))
                bottom -= page.size[1]

        if not imgs:
            return (None, None) if need_position else None

        height = sum(img.size[1] + GAP for img in imgs)
        width = int(np.max([i.size[0] for i in imgs]))
        pic = Image.new("RGB", (width, int(height)), (245, 245, 245))
        offset = 0
        for ii, img in enumerate(imgs):
            if ii == 0 or ii + 1 == len(imgs):
                img = img.convert("RGBA")
                overlay = Image.new("RGBA", img.size, (0, 0, 0, 0))
                overlay.putalpha(128)
                img = Image.alpha_composite(img, overlay).convert("RGB")
            pic.paste(img, (0, int(offset)))
            offset += img.size[1] + GAP

        return (pic, positions) if need_position else pic

    # ---------------------------------------------------------------------
    # SoMark JSON -> RAGFlow sections
    # ---------------------------------------------------------------------
    def _resolve_internal_type(self, block_type: str) -> str | None:
        """Resolve the RAGFlow internal layout type, or ``None`` to discard.

        Header/footer obey ``keep_header_footer``; cate/cate_item/blank always drop.
        Unknown SoMark types fall back to ``text`` to avoid silent loss.
        """
        if block_type in ALWAYS_DISCARDED:
            return None
        if block_type == SoMarkBlockType.HEADER or block_type == SoMarkBlockType.FOOTER:
            return "text" if self.feature_config.get("keep_header_footer") else None
        return SOMARK_TYPE_TO_RAGFLOW.get(block_type, "text")

    @staticmethod
    def _block_text(block: dict, internal_type: str) -> str:
        """Extract the textual payload for a block.

        ``image``-typed blocks contribute no text (image only); everything else
        falls back to ``content``. For ``title`` blocks with title_level we prepend
        markdown-style hashes so downstream tokenization preserves hierarchy.
        """
        if internal_type == "image":
            return ""
        content = (block.get("content") or "").strip()
        if block.get("type") == SoMarkBlockType.TITLE.value:
            level = block.get("title_level")
            if isinstance(level, int) and 1 <= level <= 6:
                content = ("#" * level) + " " + content
        return content

    def _transfer_to_sections(self, pages: list[dict], parse_method: str | None = None) -> list[tuple]:
        # MinerU contract: manual/pipeline callers (the rag/flow DAG) want typed
        # 3-tuples ``(text, layout_type, line_tag)`` so the consumer can set
        # box["layout_type"] and crop via the separate position field; every other
        # caller (naive.py standard chunking) wants 2-tuples ``(text, line_tag)``
        # that naive_merge consumes directly.
        typed = parse_method in {"manual", "pipeline"}
        sections: list[tuple] = []
        image_seq = 0
        for page in pages or []:
            page_idx = page.get("page_num", 0)
            page_size = page.get("page_size") or {}
            for block in page.get("blocks") or []:
                btype = block.get("type")
                internal = self._resolve_internal_type(btype)
                if internal is None:
                    continue
                # Inject page_idx so _line_tag can compute coords.
                bbox = block.get("bbox")
                tag_input = {
                    "page_idx": page_idx,
                    "bbox": bbox,
                    "page_size": page_size,
                }
                if internal == "image":
                    # Align with MinerU: the figure is recovered by cropping the
                    # locally rendered page region via crop(), not from img_url.
                    if not bbox or len(bbox) != 4:
                        continue  # no geometry -> nothing to crop
                    line_tag = self._line_tag(tag_input)
                    image_seq += 1
                    caption = (block.get("content") or "").strip()
                    label = caption or f"{btype} {image_seq}"
                    if typed:
                        # 3-tuple: layout_type + a real (separate) position field;
                        # keep the caption in text so figure understanding can be
                        # embedded and retrieved while crop() still uses line_tag.
                        sections.append((label, internal, line_tag))
                    else:
                        # 2-tuple (naive.py): the chunk id is hash(content + doc_id),
                        # so an empty-text image chunk would collide across every
                        # figure and all but one would be dropped on upsert. Give it a
                        # non-empty, unique caption (SoMark image-understanding text if
                        # present, else "<type> <seq>") so each figure gets a distinct
                        # id. The tag is appended so tokenize_chunks() -> crop() can
                        # still recover the figure; remove_tag() then strips it, leaving
                        # the caption as the chunk text.
                        sections.append((f"{label}{line_tag}", ""))
                    continue
                text = self._block_text(block, internal)
                if not text:
                    continue
                line_tag = self._line_tag(tag_input)
                if typed:
                    sections.append((text, internal, line_tag))
                else:
                    sections.append((text, line_tag))

        return sections

    def _transfer_to_tables(self, pages: list[dict]) -> list:
        # Tables are inlined as HTML in section text; no separate table extraction.
        return []

    # ---------------------------------------------------------------------
    # Public entry point
    # ---------------------------------------------------------------------
    def parse_pdf(
        self,
        filepath: str | PathLike[str],
        binary: BytesIO | bytes | None = None,
        callback: Callable | None = None,
        parse_method: str | None = None,
        **kwargs: Any,
    ) -> tuple:
        stop_at = math.inf
        if kwargs.get("request_timeout") is not None:
            timeout = float(kwargs["request_timeout"])
            if not math.isfinite(timeout) or timeout <= 0:
                raise ValueError("SoMark request timeout must be positive and finite")
            stop_at = time.monotonic() + timeout
        if binary is None and not Path(filepath).is_file():
            raise FileNotFoundError(filepath)
        if isinstance(binary, BytesIO):
            binary = binary.getvalue()
        if binary == b"":
            raise ValueError("SoMark requires a nonempty PDF")
        source = binary if binary is not None else filepath
        self.outlines = extract_pdf_outlines(source)
        start = kwargs.get("from_page", 0)
        end = kwargs.get("to_page", MAXIMUM_PAGE_NUMBER)
        if start or end < MAXIMUM_PAGE_NUMBER:
            # Send only the pages owned by this ingestion task.
            selected = slice_pdf_pages(source, start, end)
            if selected is not None:
                binary = selected
        with tempfile.TemporaryDirectory(prefix="somark_bin_pdf_") as directory:
            pdf_path = Path(filepath)
            if binary is not None:
                pdf_path = Path(directory) / "document.pdf"
                pdf_path.write_bytes(binary)
            if callback:
                callback(0.10, "[SoMark] preparing PDF")
            self.__images__(pdf_path, zoomin=1)
            self.page_from = start
            remaining = stop_at - time.monotonic()
            if remaining <= 0:
                raise SoMarkAPIError("[SoMark] timed out preparing PDF")
            ok, reason = self.check_installation(remaining)
            if not ok:
                raise SoMarkAPIError(reason)

            task_id = self._submit_task(pdf_path, callback=callback, stop_at=stop_at)
            result = self._poll_task(task_id, callback=callback, stop_at=stop_at)

            outputs = (result or {}).get("outputs") or {}
            json_payload = outputs.get("json") or {}
            pages = json_payload.get("pages") or []
            if not isinstance(pages, list) or not pages or not all(isinstance(page, dict) for page in pages):
                raise SoMarkAPIError("[SoMark] missing pages in task result")
            if callback:
                callback(
                    0.75,
                    f"[SoMark] parsed {sum(len(p.get('blocks') or []) for p in pages)} blocks across {len(pages)} pages",
                )

            sections = self._transfer_to_sections(pages, parse_method)
            tables = self._transfer_to_tables(pages)
            return sections, tables
