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
import asyncio
import base64
import io
import json
import logging
import os
import random
import re
from copy import copy, deepcopy
from email.message import EmailMessage
from typing import Any

import numpy as np
from PIL import Image

from api.db.db_models import db_connection
from api.db.joint_services.tenant_model_service import get_model_config_by_type_and_name, get_tenant_default_model_by_type
from api.db.model_contract import parse_model_id
from api.db.services.document_status_service import finish_status_write
from api.db.services.document_task_service import task_image_writer
from api.db.services.file2document_service import File2DocumentService
from api.db.services.file_service import FileService
from api.db.services.llm_service import LLMBundle
from common import settings
from common.constants import MAXIMUM_PAGE_NUMBER, MAXIMUM_TASK_PAGE_NUMBER, LLMType
from common.misc_utils import get_uuid, thread_pool_exec
from common.pdf_pages import normalize_pdf_pages
from core.app.naive import Docx, by_mistral_ocr, resolve_pdf_parser
from core.flow.base import ProcessBase, ProcessParamBase
from core.flow.parser.header_footer import (
    is_header_footer_layout,
    parser_flag,
    remove_header_footer_docx_blob,
    remove_header_footer_html_blob,
    word_content_lines,
)
from core.flow.parser.pdf_chunk_metadata import (
    extract_pdf_positions,
    normalize_pdf_items_metadata,
    reorder_multi_column_bboxes,
)
from core.flow.parser.schema import ParserFromUpstream
from core.flow.parser.utils import (
    enhance_media_sections_with_vision,
    extract_word_outlines,
    is_tcadp_method,
    remove_toc,
    remove_toc_pdf,
    remove_toc_word,
)
from core.llm.cv import Base as VLM
from core.nlp import BULLET_PATTERN, bullets_category, docx_question_level, not_bullet
from core.utils.base64_image import image2id
from deepdoc.parser import ExcelParser, HtmlParser, TxtParser
from deepdoc.parser.docling_parser import DoclingParser
from deepdoc.parser.pdf_parser import PlainParser, RAGFlowPdfParser, VisionParser
from deepdoc.parser.tcadp_parser import TCADPParser

_logger = logging.getLogger(__name__)


def _decode_email_part(part: EmailMessage) -> str:
    """Decode MIME transfer encoding once, then apply the leaf's charset."""
    if part.get("Content-Transfer-Encoding", "").strip().lower() == "base64":
        # Permit MIME folding but keep malformed content intact. The default
        # lenient decoder can silently discard invalid bytes.
        original = part.get_payload()
        if not isinstance(original, str):
            return ""
        try:
            payload = base64.b64decode(re.sub(r"[ \t\r\n]", "", original), validate=True)
        except ValueError:
            return original
    else:
        payload = part.get_payload(decode=True)
    if not isinstance(payload, bytes):
        return ""
    for charset in (part.get_content_charset(), "utf-8", "gb2312", "gbk", "gb18030"):
        if charset:
            try:
                return payload.decode(charset)
            except (UnicodeError, LookupError):
                continue
    return payload.decode("latin1")


def _pdf_method(conf: dict[str, Any]) -> str:
    layout = conf.get("layout_recognizer")
    if layout is not None and not isinstance(layout, str):
        raise ValueError("Parse method abnormal. Expected a string.")
    layout = (layout or "").strip()
    method = conf.get("parse_method")
    # A stale layout must never turn an explicit registration into a default.
    if isinstance(method, str) and parse_model_id(method.strip()) is not None:
        return method.strip()
    if layout.casefold().startswith("mineru") or "@mineru" in layout.casefold():
        return "mineru"
    if method is not None and not isinstance(method, str):
        raise ValueError("Parse method abnormal. Expected a string.")
    raw = (method or layout).strip()
    return {"plaintext": "plain_text", "plain text": "plain_text", "tcadp": "tcadp parser", "tcadp_parser": "tcadp parser"}.get(raw.lower(), raw)


def _pdf_selection(method: str, conf: dict[str, Any]) -> list[list[int]]:
    ranges = normalize_pdf_pages(conf.get("pages"))
    normalized = method.strip().lower()
    whole_file = normalized in {"mineru", "docling", "opendataloader", "somark", "paddleocr"} or normalized.endswith(("@mineru", "@opendataloader", "@somark", "@paddleocr")) or is_tcadp_method(method)
    if ranges and ranges != [[1, MAXIMUM_PAGE_NUMBER]] and whole_file:
        raise ValueError("This PDF parser cannot restrict pages before uploading the document.")
    return ranges


def _pdf_ocr_options(method: str, driver: Any, conf: dict[str, Any]) -> tuple[Any, dict[str, Any]]:
    """Apply per-document parsing options without changing a tenant's model or credentials."""
    options: dict[str, Any] = {}
    # Some providers read their defaults from the instance even for one-off calls.
    if method == "mineru":
        if backend := conf.get("mineru_backend"):
            driver = copy(driver)
            driver.mineru_backend = backend
        if timeout := conf.get("mineru_timeout_seconds"):
            options["request_timeout"] = timeout
    elif method == "opendataloader":
        options = {key: conf[key] for key in ("hybrid", "image_output", "sanitize") if conf.get(key) is not None}
        if timeout := conf.get("opendataloader_timeout"):
            if not isinstance(timeout, (float, int)) or not 0 < timeout < float("inf"):
                raise ValueError("OpenDataLoader timeout must be finite and positive")
            driver = copy(driver)
            driver.timeout = timeout
    elif method == "somark":
        formats = {key: conf[f"somark_{key}_format"] for key in ("image", "formula", "table", "cs") if conf.get(f"somark_{key}_format")}
        flags = {
            key: parser_flag(conf[f"somark_{key}"])
            for key in (
                "enable_text_cross_page",
                "enable_table_cross_page",
                "enable_title_level_recognition",
                "enable_inline_image",
                "enable_table_image",
                "enable_image_understanding",
                "keep_header_footer",
            )
            if f"somark_{key}" in conf
        }
        if formats or flags:
            driver = copy(driver)
            driver.element_formats = driver.element_formats | formats
            driver.feature_config = driver.feature_config | flags
    elif method == "paddleocr" and conf.get("paddleocr_algorithm"):
        options["algorithm"] = conf["paddleocr_algorithm"]
    return driver, options


class ParserParam(ProcessParamBase):
    def __init__(self) -> None:
        super().__init__()
        self.allowed_output_format = {
            "pdf": [
                "json",
                "markdown",
            ],
            "spreadsheet": [
                "json",
                "markdown",
                "html",
            ],
            "doc": [
                "json",
                "markdown",
            ],
            "docx": [
                "json",
                "markdown",
            ],
            "slides": [
                "json",
            ],
            "image": [
                "json",
            ],
            "email": ["text", "json"],
            "markdown": ["text", "json"],
            "text&code": [
                "text",
                "json",
            ],
            "html": [
                "text",
                "json",
            ],
            "audio": ["text", "json"],
            "video": [],
            "epub": [
                "text",
                "json",
            ],
        }

        self.setups = {
            "pdf": {
                "parse_method": "deepdoc",  # deepdoc/plain_text/tcadp_parser/vlm
                "lang": "Chinese",
                "flatten_media_to_text": False,
                "remove_toc": False,
                "remove_header_footer": False,
                "suffix": [
                    "pdf",
                ],
                "output_format": "json",
            },
            "spreadsheet": {
                "parse_method": "deepdoc",  # deepdoc/tcadp_parser
                "flatten_media_to_text": False,
                "output_format": "html",
                "suffix": [
                    "xls",
                    "xlsx",
                    "csv",
                    "tsv",
                ],
            },
            "doc": {
                "remove_toc": False,
                "remove_header_footer": False,
                "suffix": [
                    "doc",
                ],
                "output_format": "json",
            },
            "docx": {
                "flatten_media_to_text": False,
                "remove_toc": False,
                "remove_header_footer": False,
                "suffix": [
                    "docx",
                ],
                "output_format": "json",
            },
            "markdown": {
                "flatten_media_to_text": False,
                "suffix": ["md", "markdown", "mdx"],
                "remove_toc": False,
                "output_format": "json",
            },
            "text&code": {
                "suffix": [
                    "txt",
                    "py",
                    "js",
                    "java",
                    "c",
                    "cpp",
                    "h",
                    "php",
                    "go",
                    "ts",
                    "sh",
                    "cs",
                    "kt",
                    "sql",
                ],
                "output_format": "json",
            },
            "html": {
                "suffix": ["htm", "html"],
                "remove_toc": False,
                "remove_header_footer": False,
                "output_format": "json",
            },
            "slides": {
                "parse_method": "deepdoc",  # deepdoc/tcadp_parser
                "suffix": [
                    "pptx",
                    "ppt",
                ],
                "output_format": "json",
            },
            "image": {
                "parse_method": "ocr",
                "llm_id": "",
                "lang": "Chinese",
                "system_prompt": "",
                "suffix": ["jpg", "jpeg", "png", "gif"],
                "output_format": "json",
            },
            "email": {
                "suffix": ["eml", "msg"],
                "fields": ["from", "to", "cc", "bcc", "date", "subject", "body", "attachments", "metadata"],
                "output_format": "json",
            },
            "audio": {
                "suffix": ["da", "wave", "wav", "mp3", "aac", "flac", "ogg", "aiff", "au", "midi", "wma", "realaudio", "vqf", "oggvorbis", "ape"],
                "output_format": "json",
            },
            "video": {
                "suffix": ["mp4", "avi", "mkv"],
                "output_format": "text",
                "prompt": "",
            },
            "epub": {
                "suffix": [
                    "epub",
                ],
                "output_format": "json",
            },
        }

    def update(self, conf: dict[str, Any], allow_redundant: bool = False) -> "ParserParam":
        """Load both saved setups and direct family parameters without mutating the graph."""
        options = deepcopy(conf)
        saved = options.pop("setups", {})
        if not isinstance(saved, dict):
            raise ValueError("Parser setups must be an object")
        for family, defaults in self.setups.items():
            # A run-level family replaces that entire branch of the saved DSL.
            # Only parser defaults can fill missing keys in the replacement.
            config = options.pop(family, saved.get(family, {}))
            if not isinstance(config, dict):
                raise ValueError(f"Parser {family} must be an object")
            if family == "pdf" and config.get("layout_recognizer"):
                defaults.pop("parse_method", None)
            if family in {"audio", "video"} and "llm_id" in config:
                config["vlm"] = {"llm_id": config["llm_id"]}
            defaults.update(config)
        super().update(options, allow_redundant)
        return self

    def as_dict(self) -> dict[str, Any]:
        params = super().as_dict()
        params.update(params.pop("setups"))
        return params

    def check(self) -> None:
        for file_type, setup in self.setups.items():
            if setup.get("pages") is not None:
                setup["pages"] = normalize_pdf_pages(setup["pages"])
            if file_type in {"pdf", "doc", "docx", "html", "markdown"}:
                setup["remove_toc"] = parser_flag(setup.get("remove_toc"))
            if file_type in {"pdf", "doc", "docx", "html"}:
                setup["remove_header_footer"] = parser_flag(setup.get("remove_header_footer"))
        pdf_config = self.setups.get("pdf", {})
        if pdf_config:
            pdf_parse_method = _pdf_method(pdf_config)
            _pdf_selection(pdf_parse_method, pdf_config)
            self.check_empty(pdf_parse_method, "Parse method abnormal.")

            if pdf_parse_method.lower() not in [
                "deepdoc",
                "plain_text",
                "mineru",
                "docling",
                "opendataloader",
                "tcadp parser",
                "paddleocr",
                "somark",
                "mistral ocr",
            ] and not pdf_parse_method.casefold().endswith("@mistral ocr"):
                language = pdf_config.get("lang")
                self.check_empty(isinstance(language, str) and language.strip(), "PDF VLM language")

            pdf_output_format = pdf_config.get("output_format", "")
            self.check_valid_value(pdf_output_format, "PDF output format abnormal.", self.allowed_output_format["pdf"])

        spreadsheet_config = self.setups.get("spreadsheet", "")
        if spreadsheet_config:
            spreadsheet_output_format = spreadsheet_config.get("output_format", "")
            self.check_valid_value(spreadsheet_output_format, "Spreadsheet output format abnormal.", self.allowed_output_format["spreadsheet"])

        doc_config = self.setups.get("doc", "")
        if doc_config:
            doc_output_format = doc_config.get("output_format", "")
            self.check_valid_value(doc_output_format, "DOC output format abnormal.", self.allowed_output_format["doc"])

        docx_config = self.setups.get("docx", "")
        if docx_config:
            docx_output_format = docx_config.get("output_format", "")
            self.check_valid_value(docx_output_format, "DOCX output format abnormal.", self.allowed_output_format["docx"])

        slides_config = self.setups.get("slides", "")
        if slides_config:
            slides_output_format = slides_config.get("output_format", "")
            self.check_valid_value(slides_output_format, "Slides output format abnormal.", self.allowed_output_format["slides"])

        image_config = self.setups.get("image", "")
        if image_config:
            image_parse_method = image_config.get("parse_method", "")
            if image_parse_method not in ["ocr"]:
                language = image_config.get("lang")
                self.check_empty(isinstance(language, str) and language.strip(), "Image VLM language")

        text_config = self.setups.get("markdown", "")
        if text_config:
            text_output_format = text_config.get("output_format", "")
            self.check_valid_value(text_output_format, "Markdown output format abnormal.", self.allowed_output_format["markdown"])

        code_config = self.setups.get("text&code", "")
        if code_config:
            code_output_format = code_config.get("output_format", "")
            self.check_valid_value(code_output_format, "Text&Code output format abnormal.", self.allowed_output_format["text&code"])

        html_config = self.setups.get("html", "")
        if html_config:
            html_output_format = html_config.get("output_format", "")
            self.check_valid_value(html_output_format, "HTML output format abnormal.", self.allowed_output_format["html"])

        for kind in ("audio", "video"):
            media = self.setups.get(kind)
            if media:
                if kind == "audio":
                    self.check_valid_value(media.get("output_format", "json"), "Audio output format abnormal.", self.allowed_output_format["audio"])
                vlm = media.get("vlm") or {}
                if not isinstance(vlm, dict) or not isinstance(vlm.get("llm_id", ""), str):
                    raise ValueError(f"Invalid {kind} model binding")

        email_config = self.setups.get("email", "")
        if email_config:
            email_output_format = email_config.get("output_format", "")
            self.check_valid_value(email_output_format, "Email output format abnormal.", self.allowed_output_format["email"])

        epub_config = self.setups.get("epub", "")
        if epub_config:
            epub_output_format = epub_config.get("output_format", "")
            self.check_valid_value(epub_output_format, "EPUB output format abnormal.", self.allowed_output_format["epub"])

    def get_input_form(self) -> dict[str, dict]:
        return {}


class Parser(ProcessBase):
    component_name = "Parser"

    @staticmethod
    def _extract_word_title_lines(doc: Any, to_page: int = MAXIMUM_PAGE_NUMBER) -> list[tuple[Any, str]]:
        lines = []
        if not doc or not getattr(doc, "paragraphs", None):
            return lines

        pn = 0
        bull = bullets_category([p.text for p in doc.paragraphs])
        for p in doc.paragraphs:
            if pn > to_page:
                break
            question_level, p_text = docx_question_level(p, bull)
            lines.append((question_level, p_text))
            for run in p.runs:
                if "lastRenderedPageBreak" in run._element.xml:
                    pn += 1
                    continue
                if "w:br" in run._element.xml and 'type="page"' in run._element.xml:
                    pn += 1
        return lines

    @staticmethod
    def _extract_markdown_title_lines(sections):
        lines = []
        if not sections:
            return lines

        section_texts = []
        for section in sections:
            text = section[0] if isinstance(section, tuple) else section
            if not isinstance(text, str):
                continue
            text = text.strip()
            if text:
                section_texts.append(text)

        if not section_texts:
            return lines

        bull = bullets_category(section_texts)
        if bull < 0:
            return lines

        bullet_patterns = BULLET_PATTERN[bull]
        default_level = len(bullet_patterns) + 1
        for text in section_texts:
            level = default_level
            for idx, pattern in enumerate(bullet_patterns, start=1):
                if re.match(pattern, text) and not not_bullet(text):
                    level = idx
                    break
            lines.append((level, text))
        return lines

    @staticmethod
    def _extract_title_texts(lines):
        normalized_lines = []
        level_set = set()
        for level, txt in lines or []:
            if not isinstance(txt, str):
                continue
            txt = txt.strip()
            if not txt:
                continue
            normalized_lines.append((level, txt))
            level_set.add(level)

        if not normalized_lines or not level_set:
            return set()

        sorted_levels = sorted(level_set)
        h2_level = sorted_levels[1] if len(sorted_levels) > 1 else 1
        h2_level = sorted_levels[-2] if h2_level == sorted_levels[-1] and len(sorted_levels) > 2 else h2_level

        return {txt for level, txt in normalized_lines if level <= h2_level}

    def _pdf(self, name: str, blob: bytes, **kwargs: Any) -> None:
        self.callback(random.randint(1, 5) / 100.0, "Start to work on a PDF.")
        conf = self._param.setups["pdf"]
        self.set_output("output_format", conf["output_format"])
        flatten_media_to_text = conf.get("flatten_media_to_text")
        pdf_parser = None

        abstract_enabled = "abstract" in conf.get("preprocess", [])
        author_enabled = "author" in conf.get("preprocess", [])

        requested_method = _pdf_method(conf)
        parse_method, parser_model_name = resolve_pdf_parser(self._canvas._tenant_id, requested_method)
        selection = _pdf_selection(parse_method, conf)

        if parse_method.lower() == "deepdoc":
            pdf_parser = RAGFlowPdfParser()
            bboxes = pdf_parser.parse_into_bboxes(blob, callback=self.callback, pages=selection) if selection else pdf_parser.parse_into_bboxes(blob, callback=self.callback)
            if conf.get("enable_multi_column"):
                bboxes = reorder_multi_column_bboxes(pdf_parser, bboxes)

        elif parse_method.lower() == "plain_text":
            pdf_parser = PlainParser()
            pages = pdf_parser.extract_pages(blob, pages=selection) if selection else pdf_parser.extract_pages(blob)
            bboxes = [{"text": text, "layout_type": "text", "page_number": number} for number, text in pages]

        elif parse_method.lower() == "mineru":

            def resolve_mineru_llm_name() -> str | None:
                configured = parser_model_name or conf.get("mineru_llm_name")
                if configured:
                    return configured

                tenant_id = self._canvas._tenant_id
                if not tenant_id:
                    return None

                from api.db.joint_services.tenant_model_service import get_ocr_model_reference

                with db_connection() as db:
                    reference = get_ocr_model_reference(db, tenant_id, "MinerU")
                    db.commit()
                    return reference

            parser_model_name = resolve_mineru_llm_name()
            if not parser_model_name:
                raise RuntimeError("MinerU model not configured. Please add MinerU in Model Providers or set MINERU_* env.")

            tenant_id = self._canvas._tenant_id
            with db_connection() as db:
                ocr_config = get_model_config_by_type_and_name(db, tenant_id, LLMType.OCR.value, parser_model_name)
                ocr_model = LLMBundle(db, tenant_id, ocr_config, lang=conf.get("lang", "Chinese"))
                pdf_parser, parse_options = _pdf_ocr_options(parse_method.lower(), ocr_model.mdl, conf)

            lines, _ = pdf_parser.parse_pdf(
                filepath=name,
                binary=blob,
                callback=self.callback,
                parse_method="pipeline",
                lang=conf.get("lang", "Chinese"),
                **parse_options,
            )
            bboxes = []
            for line in lines or []:
                if not isinstance(line, tuple) or len(line) < 3:
                    continue
                t, layout_type, poss = line[0], line[1], line[2]
                box = {
                    "text": t,
                    "layout_type": layout_type or "text",
                }
                positions = [[pos[0][-1] + 1, *pos[1:]] for pos in pdf_parser.extract_positions(poss)]
                if positions:
                    box["positions"] = positions
                image = pdf_parser.crop(poss, 1)
                if image is not None:
                    box["image"] = image
                bboxes.append(box)

        elif parse_method.lower() == "docling":
            pdf_parser = DoclingParser(docling_server_url=os.environ.get("DOCLING_SERVER_URL", ""))
            lines, _ = pdf_parser.parse_pdf(
                filepath=name,
                binary=blob,
                callback=self.callback,
                parse_method="pipeline",
                docling_server_url=os.environ.get("DOCLING_SERVER_URL", ""),
            )
            bboxes = []
            for item in lines or []:
                if not isinstance(item, tuple) or len(item) < 3:
                    continue
                text, layout_type, poss = item[0], item[1], item[2]
                box = {
                    "text": text,
                    "layout_type": layout_type or "text",
                }
                if isinstance(poss, str) and poss:
                    positions = [[pos[0][-1] + 1, *pos[1:]] for pos in pdf_parser.extract_positions(poss)]
                    if positions:
                        box["positions"] = positions
                    image = pdf_parser.crop(poss, 1)
                    if image is not None:
                        box["image"] = image
                bboxes.append(box)

        elif parse_method.lower() == "opendataloader":

            def resolve_opendataloader_llm_name() -> str | None:
                configured = parser_model_name or conf.get("opendataloader_llm_name")
                if configured:
                    return configured

                tenant_id = self._canvas._tenant_id
                if not tenant_id:
                    return None

                from api.db.joint_services.tenant_model_service import get_ocr_model_reference

                with db_connection() as db:
                    reference = get_ocr_model_reference(db, tenant_id, "OpenDataLoader")
                    db.commit()
                    return reference

            parser_model_name = resolve_opendataloader_llm_name()
            if not parser_model_name:
                raise RuntimeError("OpenDataLoader model not configured. Please add OpenDataLoader in Model Providers.")

            tenant_id = self._canvas._tenant_id
            with db_connection() as db:
                ocr_config = get_model_config_by_type_and_name(db, tenant_id, LLMType.OCR.value, parser_model_name)
                ocr_model = LLMBundle(db, tenant_id, ocr_config)
                pdf_parser, parse_options = _pdf_ocr_options(parse_method.lower(), ocr_model.mdl, conf)

            lines, opendataloader_tables = pdf_parser.parse_pdf(
                filepath=name,
                binary=blob,
                callback=self.callback,
                parse_method="pipeline",
                **parse_options,
            )
            bboxes = []
            for item in lines or []:
                if not isinstance(item, tuple) or len(item) < 3:
                    continue
                text, layout_type, poss = item[0], item[1], item[2]
                box = {
                    "text": text,
                    "layout_type": layout_type or "text",
                }
                if isinstance(poss, str) and poss:
                    positions = [[pos[0][-1] + 1, *pos[1:]] for pos in pdf_parser.extract_positions(poss)]
                    if positions:
                        box["positions"] = positions
                    image = pdf_parser.crop(poss, 1)
                    if image is not None:
                        box["image"] = image
                bboxes.append(box)

            for (image, html_or_caption), positions in opendataloader_tables or []:
                box = {"layout_type": "table" if not isinstance(html_or_caption, list) else "figure"}
                if isinstance(html_or_caption, str):
                    box["text"] = html_or_caption
                elif isinstance(html_or_caption, list):
                    box["text"] = html_or_caption[0] if html_or_caption else ""
                if image is not None:
                    box["image"] = image
                if positions:
                    box["positions"] = [[position[0] + 1, position[1], position[2], position[3], position[4]] for position in positions]
                bboxes.append(box)

        elif is_tcadp_method(parse_method):
            table_result_type = conf.get("table_result_type", "1")
            markdown_image_response_type = conf.get("markdown_image_response_type", "1")
            pdf_parser = TCADPParser(
                table_result_type=table_result_type,
                markdown_image_response_type=markdown_image_response_type,
            )
            sections, _ = pdf_parser.parse_pdf(
                filepath=name,
                binary=blob,
                callback=self.callback,
                file_type="PDF",
                file_start_page=1,
                file_end_page=1000,
            )
            bboxes = []
            for section, position_tag in sections:
                if position_tag:
                    match = re.match(r"@@([0-9-]+)\t([0-9.]+)\t([0-9.]+)\t([0-9.]+)\t([0-9.]+)##", position_tag)
                    if match:
                        pn, x0, x1, top, bott = match.groups()
                        bboxes.append(
                            {
                                "page_number": int(pn.split("-")[0]),
                                "x0": float(x0),
                                "x1": float(x1),
                                "top": float(top),
                                "bottom": float(bott),
                                "text": section,
                                "layout_type": "text",
                            }
                        )
                    else:
                        bboxes.append({"text": section, "layout_type": "text"})
                else:
                    bboxes.append({"text": section, "layout_type": "text"})

        elif parse_method.lower() in ("somark", "mistral ocr"):
            if parse_method.lower() == "mistral ocr":
                lines, _, pdf_parser = by_mistral_ocr(
                    name,
                    binary=blob,
                    tenant_id=self._canvas._tenant_id,
                    parse_method="pipeline",
                    lang=conf.get("lang") or "Chinese",
                    mistral_ocr_llm_name=parser_model_name or conf.get("mistral_ocr_llm_name"),
                    callback=self.callback,
                    pages=selection,
                )
            else:

                def resolve_somark_llm_name() -> str | None:
                    configured = parser_model_name or conf.get("somark_llm_name")
                    if configured:
                        return configured

                    tenant_id = self._canvas._tenant_id
                    if not tenant_id:
                        return None

                    from api.db.joint_services.tenant_model_service import get_ocr_model_reference

                    with db_connection() as db:
                        reference = get_ocr_model_reference(db, tenant_id, "SoMark")
                        db.commit()
                        return reference

                parser_model_name = resolve_somark_llm_name()
                if not parser_model_name:
                    raise RuntimeError("SoMark model not configured. Please add SoMark in Model Providers or set SOMARK_* env.")

                tenant_id = self._canvas._tenant_id
                with db_connection() as db:
                    ocr_config = get_model_config_by_type_and_name(db, tenant_id, LLMType.OCR.value, parser_model_name)
                    if ocr_config["llm_factory"] != "SoMark":
                        raise ValueError("Expected a SoMark OCR model")
                    ocr_model = LLMBundle(db, tenant_id, ocr_config)
                    pdf_parser, parse_options = _pdf_ocr_options(parse_method.lower(), ocr_model.mdl, conf)

                lines, _ = pdf_parser.parse_pdf(
                    filepath=name,
                    binary=blob,
                    callback=self.callback,
                    parse_method="pipeline",
                    **parse_options,
                )
            bboxes = []
            for line in lines or []:
                if not isinstance(line, tuple) or len(line) < 3:
                    continue
                t, layout_type, poss = line[0], line[1], line[2]
                box = {
                    "text": t,
                    "layout_type": layout_type or "text",
                }
                if poss:
                    positions = [[pos[0][-1] + 1, *pos[1:]] for pos in pdf_parser.extract_positions(poss)]
                    if positions:
                        box["positions"] = positions
                    image = pdf_parser.crop(poss, 1)
                    if image is not None:
                        box["image"] = image
                bboxes.append(box)

        elif parse_method.lower() == "paddleocr":

            def resolve_paddleocr_llm_name() -> str | None:
                configured = parser_model_name or conf.get("paddleocr_llm_name")
                if configured:
                    return configured

                tenant_id = self._canvas._tenant_id
                if not tenant_id:
                    return None

                from api.db.joint_services.tenant_model_service import get_ocr_model_reference

                with db_connection() as db:
                    reference = get_ocr_model_reference(db, tenant_id, "PaddleOCR")
                    db.commit()
                    return reference

            parser_model_name = resolve_paddleocr_llm_name()
            if not parser_model_name:
                raise RuntimeError("PaddleOCR model not configured. Please add PaddleOCR in Model Providers or set PADDLEOCR_* env.")

            tenant_id = self._canvas._tenant_id
            with db_connection() as db:
                ocr_config = get_model_config_by_type_and_name(db, tenant_id, LLMType.OCR.value, parser_model_name)
                ocr_model = LLMBundle(db, tenant_id, ocr_config)
                pdf_parser, parse_options = _pdf_ocr_options(parse_method.lower(), ocr_model.mdl, conf)

            lines, _ = pdf_parser.parse_pdf(
                filepath=name,
                binary=blob,
                callback=self.callback,
                parse_method="pipeline",
                **parse_options,
            )
            bboxes = []
            for line in lines or []:
                if not isinstance(line, tuple) or len(line) < 3:
                    continue
                t, layout_type, poss = line[0], line[1], line[2]
                box = {
                    "text": t,
                    "layout_type": layout_type or "text",
                }
                positions = [[pos[0][-1] + 1, *pos[1:]] for pos in pdf_parser.extract_positions(poss)]
                if positions:
                    box["positions"] = positions
                image = pdf_parser.crop(poss)
                if image is not None:
                    box["image"] = image
                bboxes.append(box)

        else:
            with db_connection() as db:
                if requested_method:
                    vision_config = get_model_config_by_type_and_name(db, self._canvas._tenant_id, LLMType.IMAGE2TEXT.value, requested_method)
                else:
                    vision_config = get_tenant_default_model_by_type(db, self._canvas._tenant_id, LLMType.IMAGE2TEXT.value)
                vision_model = LLMBundle(db, self._canvas._tenant_id, vision_config, lang=self._param.setups["pdf"].get("lang"))
            pdf_parser = VisionParser(vision_model=vision_model)
            lines, _ = pdf_parser(blob, callback=self.callback, preserve_empty_pages=True, pages=selection)
            bboxes = []
            for t, poss in lines:
                for pn, x0, x1, top, bott in RAGFlowPdfParser.extract_positions(poss):
                    bboxes.append(
                        {
                            "page_number": int(pn[0]) + 1,
                            "x0": float(x0),
                            "x1": float(x1),
                            "top": float(top),
                            "bottom": float(bott),
                            "text": t,
                            "layout_type": "text",
                        }
                    )

        outlines = getattr(pdf_parser, "outlines", []) if pdf_parser else []
        file_meta = {**(kwargs.get("file") or {}), "name": name, "parse_method": requested_method, "outlines": outlines}
        page_count = getattr(pdf_parser, "total_page", None)
        if not isinstance(page_count, int) or page_count <= 0:
            page_count = len(getattr(pdf_parser, "page_images", None) or []) or max((pos[0] for box in bboxes for pos in extract_pdf_positions(box)), default=0)
        if page_count:
            file_meta["page_count"] = page_count
        self.set_output("file", file_meta)
        if parser_flag(conf.get("remove_toc")):
            if not outlines:
                bboxes, _ = remove_toc(bboxes)
            elif outlines[0][2] == 1:
                bboxes = remove_toc_pdf(bboxes, outlines)
            else:
                first_outline_page = outlines[0][2]
                split_at = len(bboxes)
                for i, item in enumerate(bboxes):
                    page_number = item.get("page_number")
                    if page_number is None:
                        positions = extract_pdf_positions(item)
                        if positions:
                            page_number = positions[0][0]
                    if page_number is not None and page_number >= first_outline_page:
                        split_at = i
                        break
                toc_bboxes, _ = remove_toc(bboxes[:split_at])
                bboxes = toc_bboxes + bboxes[split_at:]

        if parser_flag(conf.get("remove_header_footer")):
            bboxes = [box for box in bboxes if not is_header_footer_layout(box.get("layout_type"))]

        layout_counters = {}
        for b in bboxes:
            raw_layout = str(b.get("layout_type") or "").strip()
            has_layout = bool(raw_layout)
            layout = re.sub(r"\s+", " ", raw_layout) if has_layout else "text"
            if layout == "image":
                layout = "figure"
            b["layout_type"] = layout

            if not b.get("layoutno"):
                seq = layout_counters.get(layout, 0)
                layout_counters[layout] = seq + 1
                b["layoutno"] = f"{layout}-{seq}"

            if flatten_media_to_text:
                b["doc_type_kwd"] = "text"
            elif layout == "table":
                b["doc_type_kwd"] = "table"
            elif layout == "figure":
                b["doc_type_kwd"] = "image" if b.get("image") is not None else "text"
            elif not has_layout and b.get("image") is not None:
                b["doc_type_kwd"] = "image"
            else:
                b["doc_type_kwd"] = "text"

        if author_enabled:

            def _begin(txt):
                if not isinstance(txt, str):
                    return False
                return re.match(
                    r"[0-9. 一、i]*(introduction|abstract|摘要|引言|keywords|key words|关键词|background|背景|目录|前言|contents)",
                    txt.lower().strip(),
                )

            i = 0
            while i < min(32, len(bboxes) - 1):
                b = bboxes[i]
                i += 1
                layout_type = b.get("layout_type", "")
                layoutno = b.get("layoutno", "")
                is_title = "title" in str(layout_type).lower() or "title" in str(layoutno).lower()
                if not is_title:
                    continue

                title_txt = b.get("text", "")
                if _begin(title_txt):
                    break

                for j in range(3):
                    next_idx = i + j
                    if next_idx >= len(bboxes):
                        break
                    candidate = bboxes[next_idx].get("text", "")
                    if _begin(candidate):
                        break
                    if isinstance(candidate, str) and "@" in candidate:
                        break
                    bboxes[next_idx]["author"] = True
                break

        if abstract_enabled:
            i = 0
            abstract_idx = None
            while i + 1 < min(32, len(bboxes)):
                b = bboxes[i]
                i += 1
                txt = b.get("text", "")
                if not isinstance(txt, str):
                    continue
                txt = txt.lower().strip()
                if re.match(r"(abstract|摘要)", txt):
                    if len(txt.split()) > 32 or len(txt) > 64:
                        abstract_idx = i - 1
                        break
                    next_txt = bboxes[i].get("text", "") if i < len(bboxes) else ""
                    if isinstance(next_txt, str):
                        next_txt = next_txt.lower().strip()
                        if len(next_txt.split()) > 32 or len(next_txt) > 64:
                            abstract_idx = i
                    i += 1
                    break
            if abstract_idx is not None:
                bboxes[abstract_idx]["abstract"] = True

        if conf.get("output_format") == "json":
            enhance_media_sections_with_vision(
                bboxes,
                self._canvas._tenant_id,
                conf.get("vlm"),
                callback=self.callback,
            )
            normalize_pdf_items_metadata(bboxes)
            for box in bboxes:
                if positions := box.get("_pdf_positions"):
                    box.setdefault("positions", positions)
                    box.setdefault("page_number", positions[0][0])
            self.set_output("json", bboxes)
        if conf.get("output_format") == "markdown":
            mkdn = ""
            for b in bboxes:
                if b.get("layout_type", "") == "title":
                    mkdn += "\n## "
                if b.get("layout_type", "") == "figure" and b.get("image") is not None:
                    mkdn += "\n![Image]({})".format(VLM.image2base64(b["image"]))
                    continue
                mkdn += b.get("text", "") + "\n"
            self.set_output("markdown", mkdn)

    def _spreadsheet(self, name: str, blob: Any, **kwargs: Any) -> Any:
        self.callback(random.randint(1, 5) / 100.0, "Start to work on a Spreadsheet.")
        conf = self._param.setups["spreadsheet"]
        self.set_output("output_format", conf["output_format"])
        flatten_media_to_text = conf.get("flatten_media_to_text")

        parse_method = conf.get("parse_method", "deepdoc")

        # Handle TCADP parser
        if is_tcadp_method(parse_method):
            table_result_type = conf.get("table_result_type", "1")
            markdown_image_response_type = conf.get("markdown_image_response_type", "1")
            tcadp_parser = TCADPParser(table_result_type=table_result_type, markdown_image_response_type=markdown_image_response_type)
            if not tcadp_parser.check_installation():
                raise RuntimeError("TCADP parser not available. Please check Tencent Cloud API configuration.")

            # Determine file type based on extension
            if re.search(r"\.xlsx?$", name, re.IGNORECASE):
                file_type = "XLSX"
            else:
                file_type = "CSV"

            self.callback(0.2, f"Using TCADP parser for {file_type} file.")
            sections, tables = tcadp_parser.parse_pdf(filepath=name, binary=blob, callback=self.callback, file_type=file_type, file_start_page=1, file_end_page=1000)

            # Process TCADP parser output based on configured output_format
            output_format = conf.get("output_format", "html")

            if output_format == "html":
                # For HTML output, combine sections and tables into HTML
                html_content = ""
                for section, position_tag in sections:
                    if section:
                        html_content += section + "\n"
                for table in tables:
                    if table:
                        html_content += table + "\n"

                self.set_output("html", html_content)

            elif output_format == "json":
                # For JSON output, create a list of text items
                result = []
                # Add sections as text
                for section, position_tag in sections:
                    if section:
                        result.append({"text": section, "doc_type_kwd": "text"})
                # Add tables as text
                for table in tables:
                    if table:
                        result.append(
                            {
                                "text": table,
                                "doc_type_kwd": "text" if flatten_media_to_text else "table",
                            }
                        )

                self.set_output("json", result)

            elif output_format == "markdown":
                # For markdown output, combine into markdown
                md_content = ""
                for section, position_tag in sections:
                    if section:
                        md_content += section + "\n\n"
                for table in tables:
                    if table:
                        md_content += table + "\n\n"

                self.set_output("markdown", md_content)
        elif conf.get("output_format") == "json" and conf.get("column_mode") in ("auto", "manual") and name.lower().endswith((".csv", ".tsv", ".xlsx")):
            from core.flow.parser.table_rows import parse_table_rows

            self.set_output("json", parse_table_rows(name, blob, conf))
        else:
            # Default DeepDOC parser
            spreadsheet_parser = ExcelParser()
            if conf.get("output_format") == "html":
                htmls = spreadsheet_parser.html(blob, MAXIMUM_TASK_PAGE_NUMBER)
                self.set_output("html", htmls[0])
            elif conf.get("output_format") == "json":
                self.set_output("json", [{"text": txt, "doc_type_kwd": "text"} for txt in spreadsheet_parser(blob) if txt])
            elif conf.get("output_format") == "markdown":
                self.set_output("markdown", spreadsheet_parser.markdown(blob))

    def _doc(self, name: str, blob: bytes, **kwargs: Any) -> None:
        self.callback(random.randint(1, 5) / 100.0, "Start to work on a DOC document")
        conf = self._param.setups["doc"]
        self.set_output("output_format", conf["output_format"])

        self.set_output("file", {**kwargs.get("file", {}), "outlines": []})
        try:
            from tika import parser as tika_parser
        except Exception as e:
            msg = f"tika not available: {e}. Unsupported .doc parsing."
            self.callback(0.8, msg)
            logging.warning(f"{msg} for {name}.")
            return

        remove_header_footer = parser_flag(conf.get("remove_header_footer"))
        doc_parsed = tika_parser.from_buffer(io.BytesIO(blob), **({"xmlContent": True} if remove_header_footer else {}))
        content = doc_parsed.get("content")
        if content is None:
            msg = f"tika.parser got empty content from {name}."
            self.callback(0.8, msg)
            logging.warning(msg)
            return

        sections = word_content_lines(content, remove_header_footer=remove_header_footer)
        if parser_flag(conf.get("remove_toc")):
            sections = remove_toc_word(sections, [])

        if conf.get("output_format") == "json":
            self.set_output(
                "json",
                [{"text": line, "image": None, "doc_type_kwd": "text"} for line in sections],
            )
        elif conf.get("output_format") == "markdown":
            # Tika gives us plain text lines, so join with blank lines to preserve paragraph boundaries in markdown.
            self.set_output("markdown", "\n\n".join(sections))

        self.callback(0.8, "Finish parsing.")

    def _docx(self, name: str, blob: bytes, **kwargs: Any) -> None:
        self.callback(random.randint(1, 5) / 100.0, "Start to work on a DOCX document")
        conf = self._param.setups["docx"]
        self.set_output("output_format", conf["output_format"])
        flatten_media_to_text = conf.get("flatten_media_to_text")

        if re.search(r"\.doc$", name, re.IGNORECASE):
            outlines = []
            self.set_output("file", {**kwargs.get("file", {}), "outlines": outlines})
            try:
                from tika import parser as tika_parser
            except Exception as e:
                msg = f"tika not available: {e}. Unsupported .doc parsing."
                self.callback(0.8, msg)
                logging.warning(f"{msg} for {name}.")
                return

            remove_header_footer = parser_flag(conf.get("remove_header_footer"))
            doc_parsed = tika_parser.from_buffer(io.BytesIO(blob), **({"xmlContent": True} if remove_header_footer else {}))
            content = doc_parsed.get("content")
            if content is None:
                msg = f"tika.parser got empty content from {name}."
                self.callback(0.8, msg)
                logging.warning(msg)
                return

            sections = word_content_lines(content, remove_header_footer=remove_header_footer)
            if parser_flag(conf.get("remove_toc")):
                sections = remove_toc_word(sections, [])

            if conf.get("output_format") == "json":
                self.set_output(
                    "json",
                    [{"text": line, "image": None, "doc_type_kwd": "text"} for line in sections],
                )
            elif conf.get("output_format") == "markdown":
                # Tika gives us plain text lines, so join with blank lines to preserve paragraph boundaries in markdown.
                self.set_output("markdown", "\n\n".join(sections))

            self.callback(0.8, "Finish parsing.")
            return

        if parser_flag(conf.get("remove_header_footer")):
            blob = remove_header_footer_docx_blob(blob)
        docx_parser = Docx()
        outlines = extract_word_outlines(name, blob)
        self.set_output("file", {**kwargs.get("file", {}), "outlines": outlines})

        if conf.get("output_format") == "json":
            main_sections = docx_parser.parse_sections(name, binary=blob)
            if parser_flag(conf.get("remove_toc")):
                main_sections = remove_toc_word(main_sections, outlines)
            sections = []
            for block in main_sections:
                text, image, table_html = block["text"], block["image"], block["table"]
                if text or image is not None:
                    is_heading = block.get("style", "").lower().startswith("heading")
                    sections.append(
                        {
                            "text": text,
                            "image": image,
                            "doc_type_kwd": "text" if flatten_media_to_text or image is None else "image",
                            "layout_type": "title" if is_heading else "figure" if image is not None else "text",
                            **({"ck_type": "heading"} if is_heading else {}),
                        }
                    )
                if table_html:
                    sections.append(
                        {
                            "text": table_html,
                            "image": None,
                            "doc_type_kwd": "text" if flatten_media_to_text else "table",
                            "layout_type": "table",
                        }
                    )
            enhance_media_sections_with_vision(
                sections,
                self._canvas._tenant_id,
                conf.get("vlm"),
                callback=self.callback,
            )

            self.set_output("json", sections or [{"text": "", "doc_type_kwd": "text"}])
        elif conf.get("output_format") == "markdown":
            markdown_text = docx_parser.to_markdown(name, binary=blob)
            if parser_flag(conf.get("remove_toc")):
                markdown_text = "\n".join(remove_toc_word(markdown_text.split("\n"), outlines))
            self.set_output("markdown", markdown_text)

    def _slides(self, name: str, blob: Any, **kwargs: Any) -> Any:
        self.callback(random.randint(1, 5) / 100.0, "Start to work on a PowerPoint Document")

        conf = self._param.setups["slides"]
        self.set_output("output_format", conf["output_format"])

        parse_method = conf.get("parse_method", "deepdoc")

        # Handle TCADP parser
        if is_tcadp_method(parse_method):
            table_result_type = conf.get("table_result_type", "1")
            markdown_image_response_type = conf.get("markdown_image_response_type", "1")
            tcadp_parser = TCADPParser(table_result_type=table_result_type, markdown_image_response_type=markdown_image_response_type)
            if not tcadp_parser.check_installation():
                raise RuntimeError("TCADP parser not available. Please check Tencent Cloud API configuration.")

            file_type = "PPTX" if name.lower().endswith(".pptx") else "PPT"

            self.callback(0.2, f"Using TCADP parser for {file_type} file.")

            sections, tables = tcadp_parser.parse_pdf(filepath=name, binary=blob, callback=self.callback, file_type=file_type, file_start_page=1, file_end_page=1000)

            # Process TCADP parser output - PPT only supports json format
            output_format = conf.get("output_format", "json")
            if output_format == "json":
                # For JSON output, create a list of text items
                result = []
                # Add sections as text
                for section, position_tag in sections:
                    if section:
                        result.append({"text": section, "doc_type_kwd": "text"})
                # Add tables as text
                for table in tables:
                    if table:
                        result.append({"text": table, "doc_type_kwd": "table"})

                self.set_output("json", result)
        else:
            # Default DeepDOC parser (supports .pptx format)
            from deepdoc.parser.ppt_parser import RAGFlowPptParser as ppt_parser

            ppt_parser = ppt_parser()
            txts = ppt_parser(blob, 0, MAXIMUM_PAGE_NUMBER, None)

            sections = [{"text": section, "doc_type_kwd": "text"} for section in txts if section.strip()]

            # json
            assert conf.get("output_format") == "json", "have to be json for ppt"
            if conf.get("output_format") == "json":
                self.set_output("json", sections)

    def _markdown(self, name: str, blob: bytes, **kwargs: Any) -> None:
        from core.app.naive import Markdown as naive_markdown_parser

        self.callback(random.randint(1, 5) / 100.0, "Start to work on a markdown.")
        conf = self._param.setups["markdown"]
        self.set_output("output_format", conf["output_format"])
        flatten_media_to_text = conf.get("flatten_media_to_text")

        markdown_parser = naive_markdown_parser()
        sections, tables, section_images = markdown_parser(
            name,
            blob,
            separate_tables=True,
            delimiter=conf.get("delimiter"),
            return_section_images=True,
        )

        json_results = []
        for text, kind, image in markdown_parser.ordered_sections(sections, tables, section_images):
            item = {"text": text, "doc_type_kwd": "text" if flatten_media_to_text else kind}
            if image is not None:
                item["image"] = image
            json_results.append(item)

        if conf.get("output_format") == "json":
            enhance_media_sections_with_vision(
                json_results,
                self._canvas._tenant_id,
                conf.get("vlm"),
                callback=self.callback,
            )
            self.set_output("json", json_results)
        else:
            self.set_output("text", "\n".join(item["text"] for item in json_results))

    def _code(self, name, blob, **kwargs):
        self.callback(random.randint(1, 5) / 100.0, "Start to work on a text or code file.")
        conf = self._param.setups["text&code"]
        self.set_output("output_format", conf["output_format"])

        sections = TxtParser()(
            name,
            blob,
            conf.get("chunk_token_num", 128),
            conf.get("delimiter", "\n!?;。；！？"),
        )
        if conf.get("output_format") == "json":
            self.set_output("json", [{"text": section[0], "doc_type_kwd": "text"} for section in sections if section[0]])
            return

        self.set_output("text", "\n".join([section[0] for section in sections if section[0]]))

    def _html(self, name: str, blob: bytes, **kwargs: Any) -> None:
        self.callback(random.randint(1, 5) / 100.0, "Start to work on an HTML document.")
        conf = self._param.setups["html"]
        self.set_output("output_format", conf["output_format"])

        if parser_flag(conf.get("remove_header_footer")):
            blob = remove_header_footer_html_blob(blob)
        toc_filter = remove_toc if parser_flag(conf.get("remove_toc")) else None
        sections = HtmlParser()(name, blob, int(conf.get("chunk_token_num", 512)), toc_filter=toc_filter)
        if conf.get("output_format") == "json":
            self.set_output("json", [{"text": section, "doc_type_kwd": "text"} for section in sections if section])
            return

        self.set_output("text", "\n".join([section for section in sections if section]))

    def _image(self, name: str, blob: bytes, **kwargs: Any) -> None:
        from deepdoc.vision import OCR

        self.callback(random.randint(1, 5) / 100.0, "Start to work on an image.")
        conf = self._param.setups["image"]
        self.set_output("output_format", "json")

        with io.BytesIO(blob) as source_bytes, Image.open(source_bytes) as source:
            img = source.convert("RGB")

        try:
            if conf["parse_method"] == "ocr":
                # use ocr, recognize chars only
                ocr = OCR()
                bxs = ocr(np.array(img))  # return boxes and recognize result
                txt = "\n".join([t[0] for _, t in bxs if t[0]])
            else:
                lang = conf["lang"]
                # use VLM to describe the picture
                with db_connection() as db:
                    cv_config = get_model_config_by_type_and_name(db, self._canvas.get_tenant_id(), LLMType.IMAGE2TEXT.value, conf["parse_method"])
                    cv_model = LLMBundle(db, self._canvas.get_tenant_id(), cv_config, lang=lang)
                with io.BytesIO() as img_binary:
                    img.save(img_binary, format="JPEG")
                    img_binary.seek(0)
                    system_prompt = conf.get("system_prompt")
                    if system_prompt:
                        txt = cv_model.describe_with_prompt(img_binary.read(), system_prompt)
                    else:
                        txt = cv_model.describe(img_binary.read())

            self.set_output(
                "json",
                [
                    {
                        "text": txt,
                        "image": img,
                        "doc_type_kwd": "image",
                    }
                ],
            )

        except BaseException:
            img.close()
            raise

    def _audio(self, name, blob, **kwargs):
        import os
        import tempfile

        self.callback(random.randint(1, 5) / 100.0, "Start to work on an audio.")

        conf = self._param.setups["audio"]
        model = (conf.get("vlm") or {}).get("llm_id", "")
        self.set_output("output_format", conf["output_format"])
        _, ext = os.path.splitext(name)
        with tempfile.NamedTemporaryFile(suffix=ext) as tmpf:
            tmpf.write(blob)
            tmpf.flush()
            tmp_path = os.path.abspath(tmpf.name)
            with db_connection() as db:
                seq2txt_config = (
                    get_model_config_by_type_and_name(db, self._canvas.get_tenant_id(), LLMType.SPEECH2TEXT.value, model)
                    if model
                    else get_tenant_default_model_by_type(db, self._canvas.get_tenant_id(), LLMType.SPEECH2TEXT.value)
                )
                seq2txt_mdl = LLMBundle(db, self._canvas.get_tenant_id(), seq2txt_config)
            txt = seq2txt_mdl.transcription(tmp_path)

            if conf["output_format"] == "json":
                self.set_output("json", [{"text": txt, "doc_type_kwd": "audio"}])
            else:
                self.set_output("text", txt)

    def _video(self, name, blob, **kwargs):
        self.callback(random.randint(1, 5) / 100.0, "Start to work on an video.")

        conf = self._param.setups["video"]
        model = (conf.get("vlm") or {}).get("llm_id", "")
        self.set_output("output_format", conf["output_format"])
        with db_connection() as db:
            cv_config = (
                get_model_config_by_type_and_name(db, self._canvas.get_tenant_id(), LLMType.IMAGE2TEXT.value, model)
                if model
                else get_tenant_default_model_by_type(db, self._canvas.get_tenant_id(), LLMType.IMAGE2TEXT.value)
            )
            cv_mdl = LLMBundle(db, self._canvas.get_tenant_id(), cv_config)
        video_prompt = str(conf.get("prompt", "") or "")
        txt = asyncio.run(cv_mdl.async_chat(system="", history=[], gen_conf={}, video_bytes=blob, filename=name, video_prompt=video_prompt))

        self.set_output("text", txt)

    def _email(self, name: str, blob: bytes, **kwargs: Any) -> None:
        self.callback(random.randint(1, 5) / 100.0, "Start to work on an email.")

        email_content = {}
        conf = self._param.setups["email"]
        self.set_output("output_format", conf["output_format"])
        target_fields = conf["fields"]

        _, ext = os.path.splitext(name)
        if ext.lower() == ".eml":
            # handle eml file
            from email import policy
            from email.parser import BytesParser

            msg = BytesParser(policy=policy.default).parse(io.BytesIO(blob))
            email_content["metadata"] = {}
            # handle header info
            for header, value in msg.items():
                # get fields like from, to, cc, bcc, date, subject
                if header.lower() in target_fields:
                    email_content[header.lower()] = value
                # get metadata
                elif header.lower() not in ["from", "to", "cc", "bcc", "date", "subject"]:
                    email_content["metadata"][header.lower()] = value
            body_text: list[str] = []
            body_html: list[str] = []
            attachments: list[dict[str, Any]] = []

            def collect(part: EmailMessage) -> None:
                if part.get_content_disposition() == "attachment":
                    if "attachments" in target_fields:
                        attachments.append({"filename": part.get_filename(), "payload": _decode_email_part(part)})
                    return
                if part.get_content_maintype() == "multipart" and part.is_multipart():
                    for child in part.iter_parts():
                        collect(child)
                elif "body" in target_fields:
                    if part.get_content_type() == "text/plain":
                        body_text.append(_decode_email_part(part))
                    elif part.get_content_type() == "text/html":
                        body_html.append(_decode_email_part(part))

            if "body" in target_fields or "attachments" in target_fields:
                collect(msg)
            if "body" in target_fields:
                email_content["text"] = "\n".join(body_text)
                email_content["text_html"] = "\n".join(body_html)
            if "attachments" in target_fields:
                email_content["attachments"] = attachments
        else:
            # handle msg file
            import extract_msg

            msg = extract_msg.Message(blob)
            # handle header info
            basic_content = {
                "from": msg.sender,
                "to": msg.to,
                "cc": msg.cc,
                "bcc": msg.bcc,
                "date": msg.date,
                "subject": msg.subject,
            }
            email_content.update({k: v for k, v in basic_content.items() if k in target_fields})
            # get metadata
            email_content["metadata"] = {
                "message_id": msg.messageId,
                "in_reply_to": msg.inReplyTo,
            }
            # get body
            if "body" in target_fields:
                email_content["text"] = msg.body[0] if isinstance(msg.body, list) and msg.body else msg.body
                if not email_content["text"] and msg.htmlBody:
                    email_content["text"] = msg.htmlBody[0] if isinstance(msg.htmlBody, list) and msg.htmlBody else msg.htmlBody
            # get attachments
            if "attachments" in target_fields:
                attachments = []
                for t in msg.attachments:
                    attachments.append({"filename": t.name, "payload": t.data.decode("utf-8")})
                email_content["attachments"] = attachments

        if conf["output_format"] == "json":
            email_content["doc_type_kwd"] = "text"
            self.set_output("json", [email_content])
        else:
            content_txt = ""
            for k, v in email_content.items():
                if isinstance(v, str):
                    # basic info
                    content_txt += f"{k}:{v}" + "\n"
                elif isinstance(v, dict):
                    # metadata
                    content_txt += f"{k}:{json.dumps(v)}" + "\n"
                elif isinstance(v, list):
                    # attachments or others
                    for fb in v:
                        if isinstance(fb, dict):
                            # attachments
                            content_txt += f"{fb['filename']}:{fb['payload']}" + "\n"
                        else:
                            # str, usually plain text
                            content_txt += fb
            self.set_output("text", content_txt)

    def _epub(self, name, blob, **kwargs):
        from deepdoc.parser import EpubParser

        self.callback(random.randint(1, 5) / 100.0, "Start to work on an EPUB.")
        conf = self._param.setups["epub"]
        self.set_output("output_format", conf["output_format"])

        epub_parser = EpubParser()
        sections = epub_parser(name, binary=blob)

        if conf.get("output_format") == "json":
            json_results = [{"text": s, "doc_type_kwd": "text"} for s in sections if s]
            self.set_output("json", json_results)
        else:
            self.set_output("text", "\n".join(s for s in sections if s))

    async def _invoke(self, **kwargs: Any) -> None:
        function_map = {
            "pdf": self._pdf,
            "markdown": self._markdown,
            "text&code": self._code,
            "html": self._html,
            "spreadsheet": self._spreadsheet,
            "slides": self._slides,
            "doc": self._doc,
            "docx": self._docx,
            "image": self._image,
            "audio": self._audio,
            "video": self._video,
            "email": self._email,
            "epub": self._epub,
        }

        try:
            from_upstream = ParserFromUpstream.model_validate(kwargs)
        except Exception as e:
            self.set_output("_ERROR", f"Input error: {e!s}")
            return

        name = from_upstream.name
        if self._canvas._doc_id:
            with db_connection() as db:
                b, n = File2DocumentService.get_storage_address(db, doc_id=self._canvas._doc_id)
            blob = settings.STORAGE_IMPL.get(b, n)
        else:
            blob = FileService.get_blob(from_upstream.file["created_by"], from_upstream.file["id"])

        done = False
        for p_type, conf in self._param.setups.items():
            if from_upstream.name.split(".")[-1].lower() not in conf.get("suffix", []):
                continue
            call_kwargs = dict(kwargs)
            call_kwargs.pop("name", None)
            call_kwargs.pop("blob", None)

            await thread_pool_exec(function_map[p_type], name, blob, **call_kwargs)
            done = True
            break

        if not done:
            raise Exception("No suitable for file extension: `.%s`" % from_upstream.name.split(".")[-1].lower())

        outs = self.output()
        tasks = []
        for d in outs.get("json", []):
            tasks.append(asyncio.create_task(finish_status_write(image2id(d, task_image_writer(self._canvas), get_uuid()))))

        try:
            await asyncio.gather(*tasks, return_exceptions=False)
        except Exception as e:
            logging.error("Error while parsing: %s" % e)
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        if not outs.get("_ERROR") and outs.get("output_format") in ("json", "markdown", "text", "html"):
            _logger.debug("parser stage output output_format=%s json_items=%d", outs["output_format"], len(tasks))
