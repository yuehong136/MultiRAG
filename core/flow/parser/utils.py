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

import re
from io import BytesIO
from itertools import islice
from typing import Any

from docx import Document

from api.db.db_models import db_connection
from api.db.joint_services.tenant_model_service import (
    get_model_config_by_type_and_name,
    get_tenant_default_model_by_type,
)
from api.db.services.llm_service import LLMBundle
from common.constants import LLMType
from core.nlp import is_english, remove_contents_table
from deepdoc.parser.figure_parser import VisionFigureParser


def is_tcadp_method(method: object) -> bool:
    return isinstance(method, str) and method.strip().casefold() in {"tcadp", "tcadp_parser", "tcadp parser"}


def remove_toc(items):
    indexed = [(_item_text(item), i) for i, item in enumerate(items)]
    remove_contents_table(indexed, eng=_is_english(indexed))
    kept_indices = [i for _, i in indexed]
    return [items[i] for i in kept_indices], kept_indices


def extract_word_outlines(filename, binary=None):
    doc = Document(filename) if binary is None else Document(BytesIO(binary))
    outlines = []
    for paragraph in doc.paragraphs:
        text = paragraph.text.strip()
        if not text:
            continue
        style_name = paragraph.style.name if paragraph.style else ""
        match = re.search(r"Heading\s*(\d+)", style_name, re.I)
        if not match:
            continue
        outlines.append((text, int(match.group(1)) - 1, None))
    return outlines


def remove_toc_pdf(items, outlines):
    if not outlines:
        return items

    toc_start_page = None
    content_start_page = None
    for i, (title, level, page_no) in enumerate(outlines):
        if re.match(r"(contents|目录|目次|table of contents|致谢|acknowledge)$", title.split("@@")[0].strip().lower()):
            toc_start_page = page_no
            for next_title, next_level, next_page_no in outlines[i + 1 :]:
                if next_level != level:
                    continue
                if re.match(r"(contents|目录|目次|table of contents|致谢|acknowledge)$", next_title.split("@@")[0].strip().lower()):
                    continue
                content_start_page = next_page_no
                break
            break

    if content_start_page:
        return [item for item in items if not (toc_start_page <= item["page_number"] < content_start_page)]
    return items


def remove_toc_word(items: list[Any], outlines: list[tuple[str, int, int | None]]) -> list[Any]:
    if not outlines:
        return remove_toc(items)[0]

    def title(text: str) -> str:
        return re.sub(r"^#{1,6}\s+", "", text.split("@@", 1)[0].strip()).casefold()

    def underline(index: int) -> bool:
        return index < len(items) and isinstance(items[index], str) and re.fullmatch(r"(?:={3,}|-{3,})", items[index].strip()) is not None

    titles = {title(text) for text, _, _ in outlines if text}
    kept = []
    i = 0
    while i < len(items):
        if title(_item_text(items[i])) not in {"contents", "目录", "目次", "table of contents", "致谢", "acknowledge"}:
            kept.append(items[i])
            i += 1
            continue
        i += 1
        if underline(i):
            i += 1
        while i < len(items):
            item = items[i]
            text = _item_text(item).strip()
            # Both the real heading and a contents entry may match the same
            # outline. Preserve the heading itself and adjacent non-text blocks.
            if isinstance(item, dict) and (item.get("image") is not None or item.get("table") or item.get("style", "").casefold().startswith("heading")):
                break
            if isinstance(item, str) and (underline(i + 1) or re.match(r"^#{1,6}\s+", text)):
                break
            name = title(text)
            if name and not re.search(r"(\.{2,}|…{2,}|·{2,}|[ ]{2,})\s*\d+\s*$", text) and not any(name.startswith(t) or t.startswith(name) for t in titles):
                break
            i += 1
    return kept


def _item_text(item):
    if isinstance(item, str):
        return item
    if isinstance(item, dict):
        return item["text"]
    return item[0]


def _is_english(indexed: list[tuple[str, int]]) -> bool:
    # A retry must use the same prefix even in a bilingual document.
    texts = (text for text, _ in indexed if text and text.strip())
    return is_english(list(islice(texts, 200)))


def enhance_media_sections_with_vision(
    sections: list[dict[str, Any]],
    tenant_id: str | None,
    vlm_conf: Any = None,
    callback: Any = None,
) -> list[dict[str, Any]]:
    if not sections or not tenant_id:
        return sections
    if vlm_conf is not None and (not isinstance(vlm_conf, dict) or vlm_conf.get("enabled") is False):
        return sections
    model_id = (vlm_conf or {}).get("llm_id", "")
    if not isinstance(model_id, str):
        return sections
    candidates = []
    for item in sections:
        if item.get("doc_type_kwd") not in {"image", "table"}:
            continue
        image = item.get("image")
        if image is None or (isinstance(image, (bytes, str)) and not image.strip()):
            continue
        candidates.append(item)
    if not candidates:
        return sections

    try:
        with db_connection() as db:
            # A failed explicit binding must not send the document to another
            # provider. An optional enhancement can leave the source intact.
            if model_id.strip():
                vision_model_config = get_model_config_by_type_and_name(db, tenant_id, LLMType.IMAGE2TEXT.value, model_id.strip())
            else:
                vision_model_config = get_tenant_default_model_by_type(db, tenant_id, LLMType.IMAGE2TEXT.value)
            vision_model = LLMBundle(db, tenant_id, vision_model_config)
    except Exception:
        return sections

    for item in candidates:
        text = item.get("text") or ""
        try:
            parsed = VisionFigureParser(
                vision_model=vision_model,
                figures_data=[((item["image"], [""]), [(0, 0, 0, 0, 0)])],
                context_size=0,
            )(callback=callback)
        except Exception:
            continue

        if not parsed:
            continue

        image_and_text = parsed[0][0]
        parsed_text = str(image_and_text[1] or "").strip()

        if parsed_text:
            item["text"] = f"{text}\n{parsed_text}" if text else parsed_text

    return sections
