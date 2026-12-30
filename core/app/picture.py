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
import asyncio
import io
import logging
import re
from collections.abc import Callable
from threading import Lock
from typing import Any

import numpy as np
from PIL import Image

from api.db.db_models import db_connection
from api.db.joint_services.tenant_model_service import (
    get_model_config_by_type_and_name,
    get_ocr_model_reference,
    get_tenant_default_model_by_type,
    resolve_parser_reference,
)
from api.db.model_contract import parse_model_id
from api.db.services.llm_service import LLMBundle
from common.constants import LLMType
from common.exceptions import TaskCanceledException
from common.string_utils import clean_markdown_block
from core.nlp import attach_media_context, rag_tokenizer, tokenize
from deepdoc.vision import OCR

_ocr: OCR | None = None
_ocr_lock = Lock()


def _get_ocr() -> OCR:
    """Only load local weights if the selected parser cannot supply text."""
    global _ocr
    with _ocr_lock:
        if _ocr is None:
            _ocr = OCR()
        return _ocr


# Gemini supported MIME types
VIDEO_EXTS = [".mp4", ".mov", ".avi", ".flv", ".mpeg", ".mpg", ".webm", ".wmv", ".3gp", ".3gpp", ".mkv"]


def chunk(filename: str, binary: bytes, tenant_id: str, lang: str, callback: Callable[..., None] | None = None, **kwargs: Any) -> list[dict[str, Any]]:
    callback = callback or (lambda *_args, **_kwargs: None)
    doc = {
        "docnm_kwd": filename,
        "title_tks": rag_tokenizer.for_language(lang).tokenize(re.sub(r"\.[a-zA-Z]+$", "", filename)),
    }
    eng = lang.lower() == "english"

    parser_config = kwargs.get("parser_config", {}) or {}
    image_ctx = max(0, int(parser_config.get("image_context_size", 0) or 0))

    video = filename.lower().endswith(tuple(VIDEO_EXTS))
    paddle_text = "" if video else _try_paddleocr_image(filename, binary, tenant_id, parser_config, callback)
    with db_connection() as db:
        if video:
            try:
                doc.update({"doc_type_kwd": "video"})
                model_config = get_tenant_default_model_by_type(db, tenant_id, LLMType.IMAGE2TEXT)
                cv_mdl = LLMBundle(db, tenant_id, model_config, lang=lang)
                video_prompt = str(parser_config.get("video_prompt", "") or "")
                ans = asyncio.run(cv_mdl.async_chat(system="", history=[], gen_conf={}, video_bytes=binary, filename=filename, video_prompt=video_prompt))  # noqa: TID251 -- runs in a worker thread
                if not ans or not ans.strip() or ans.lstrip().startswith("**ERROR**:"):
                    callback(prog=-1, msg="No usable video description.")
                    return []
                callback(0.8, "CV LLM respond: %s ..." % ans[:32])
                tokenize(doc, ans, eng, language=lang)
                return [doc]
            except TaskCanceledException:
                raise
            except Exception as exc:
                callback(prog=-1, msg=f"Video description failed ({type(exc).__name__}).")
        else:
            img = Image.open(io.BytesIO(binary)).convert("RGB")
            doc.update(
                {
                    "image": img,
                    "doc_type_kwd": "image",
                }
            )
            txt = paddle_text.strip()
            if not txt:
                bxs = _get_ocr()(np.array(img))
                txt = "\n".join(t[0] for _, t in bxs if t[0]).strip()
            callback(0.4, "Finish OCR: (%s ...)" % txt[:12])
            if (eng and len(txt.split()) > 32) or len(txt) > 32:
                tokenize(doc, txt, eng, language=lang)
                callback(0.8, "OCR results is too long to use CV LLM.")
                return attach_media_context([doc], 0, image_ctx)

            callback(0.4, "Use CV LLM to describe the picture.")
            try:
                model_config = get_tenant_default_model_by_type(db, tenant_id, LLMType.IMAGE2TEXT)
                cv_mdl = LLMBundle(db, tenant_id, model_config, lang=lang)
                with io.BytesIO() as img_binary:
                    img.save(img_binary, format="JPEG")
                    ans = cv_mdl.describe(img_binary.getvalue()).strip()
                if not ans or ans.startswith("**ERROR**:"):
                    raise ValueError("No usable image description")
            except TaskCanceledException:
                raise
            except Exception as exc:
                # Never put raw provider errors in the task log.
                missing_default = f"No default {LLMType.IMAGE2TEXT.value} model is set."
                reason = missing_default if isinstance(exc, LookupError) and str(exc) == missing_default else type(exc).__name__
                if not txt:
                    callback(prog=-1, msg=reason)
                    return []
                logging.warning("CV LLM unavailable (%s), indexing OCR text only", reason)
                callback(msg=f"[WARN] CV LLM unavailable ({reason}), indexing OCR text only.")
            else:
                callback(0.8, "CV LLM respond: %s ..." % ans[:32])
                if ans != txt:
                    txt = f"{txt}\n{ans}" if txt else ans
            tokenize(doc, txt, eng, language=lang)
            return attach_media_context([doc], 0, image_ctx)

    return []


def _try_paddleocr_image(filename: str, binary: bytes, tenant_id: str, parser_config: dict[str, Any], callback: Callable[[float, str], None]) -> str:
    """Use the tenant's selected PaddleOCR model before local OCR."""
    reference = parser_config.get("layout_recognize")
    if not isinstance(reference, str) or not tenant_id or (reference.lower() != "paddleocr" and parse_model_id(reference) is None):
        return ""
    try:
        with db_connection() as db:
            if reference.lower() == "paddleocr":
                model_id = get_ocr_model_reference(db, tenant_id, "PaddleOCR")
            else:
                provider, model_id = resolve_parser_reference(db, tenant_id, reference)
                if provider != "PaddleOCR":
                    return ""
            if not model_id:
                return ""
            config = get_model_config_by_type_and_name(db, tenant_id, LLMType.OCR.value, model_id)
            parser = LLMBundle(db, tenant_id, config).mdl
            db.commit()
        if not callable(getattr(parser, "parse_image", None)):
            logging.warning("[PaddleOCR] parse_image unavailable; using local OCR")
            return ""

        # An optional provider failure must not mark the whole task as failed.
        def report(progress: float | int, message: str) -> None:
            if progress >= 0:
                callback(progress * 0.4, message)

        return parser.parse_image(filename, binary, callback=report)
    except TaskCanceledException:
        raise
    except (LookupError, RuntimeError, ValueError, OSError) as exc:
        logging.warning("[PaddleOCR] image OCR failed; using local OCR (%s)", type(exc).__name__)
        return ""


MIN_IMAGE_DIMENSION = 10  # 视觉模型要求图像宽高至少为10像素


def vision_llm_chunk(binary, vision_model, prompt=None, callback=None):
    """
    A simple wrapper to process image to markdown texts via VLM.

    Returns:
        Simple markdown texts generated by VLM.
    """
    callback = callback or (lambda prog, msg: None)

    img = binary
    txt = ""

    # 检查图像尺寸是否满足视觉模型的最低要求
    if hasattr(img, "size"):
        width, height = img.size
        if width < MIN_IMAGE_DIMENSION or height < MIN_IMAGE_DIMENSION:
            # 图像太小，跳过视觉模型处理
            return ""

    try:
        # Skip tiny crops that fail provider image-size limits.
        if hasattr(img, "size"):
            min_side = 11
            if img.size[0] < min_side or img.size[1] < min_side:
                callback(0.0, f"Skip tiny image for VLM: {img.size[0]}x{img.size[1]}")
                return ""
        with io.BytesIO() as img_binary:
            try:
                img.save(img_binary, format="JPEG")
            except Exception:
                img_binary.seek(0)
                img_binary.truncate()
                img.save(img_binary, format="PNG")

            img_binary.seek(0)
            ans = clean_markdown_block(vision_model.describe_with_prompt(img_binary.read(), prompt))
            txt += "\n" + ans
            return txt

    except Exception as e:
        callback(-1, str(e))

    return ""
