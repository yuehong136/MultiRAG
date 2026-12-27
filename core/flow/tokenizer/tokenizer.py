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
import logging
import random
import re
from typing import Any

import numpy as np

from api.db.db_models import db_connection
from api.db.joint_services.tenant_model_service import get_model_config_by_id, get_model_config_by_type_and_name, get_tenant_default_model_by_type
from api.db.services.knowledgebase_service import KnowledgebaseService
from api.db.services.llm_service import LLMBundle, llm_bundle_scope
from common import settings
from common.asyncio_utils import finish_owned_work
from common.connection_utils import timeout
from common.constants import LLMType
from common.misc_utils import thread_pool_exec
from common.string_utils import split_and_sanitize_terms, split_questions
from common.token_utils import embedding_token_count, truncate
from core.flow.base import ProcessBase, ProcessParamBase
from core.flow.parser.pdf_chunk_metadata import finalize_pdf_chunk
from core.flow.tokenizer.schema import TokenizerFromUpstream
from core.nlp import rag_tokenizer
from core.svr.task_executor_limiter import embed_limiter

_logger = logging.getLogger(__name__)


def finalize_index_terms(chunk: dict[str, Any], *, tokenizer_ran: bool, language: str | None) -> None:
    """Store arrays once. Raw table and parser terminals still need language-aware search terms."""
    questions = chunk.pop("questions", None)
    keywords = chunk.pop("keywords", None)
    summary = chunk.pop("summary", None)
    if isinstance(questions, str) and "question_kwd" not in chunk:
        chunk["question_kwd"] = split_questions(questions)
    if keywords is not None and "important_kwd" not in chunk:
        chunk["important_kwd"] = split_and_sanitize_terms(keywords, max_term_bytes=256, max_terms=4096)
    if tokenizer_ran or not (questions or keywords or summary):
        return
    tokenizer = rag_tokenizer.for_language(language)
    if questions and "question_tks" not in chunk:
        chunk["question_tks"] = tokenizer.tokenize(str(questions))
    if keywords and "important_tks" not in chunk:
        chunk["important_tks"] = tokenizer.tokenize(" ".join(chunk["important_kwd"]))
    if summary and "content_ltks" not in chunk:
        chunk["content_ltks"] = tokenizer.tokenize(str(summary))
        chunk["content_sm_ltks"] = tokenizer.fine_grained_tokenize(chunk["content_ltks"])


class TokenizerParam(ProcessParamBase):
    def __init__(self) -> None:
        super().__init__()
        self.search_method = ["full_text", "embedding"]
        self.filename_embd_weight = 0.1
        self.setups: dict[str, Any] = {}
        self.fields = ["text"]

    def check(self) -> None:
        # Older editor exports used an empty list for a node without settings.
        if self.setups == []:
            self.setups = {}
        if not isinstance(self.setups, dict) or not isinstance(self.setups.get("embedding_model", ""), str):
            raise ValueError("Expected a tokenizer embedding model identifier")
        if not 0 <= float(self.filename_embd_weight) <= 1:
            raise ValueError("Filename weight must be between zero and one")
        for v in self.search_method:
            self.check_valid_value(v.lower(), "Chunk method abnormal.", ["full_text", "embedding"])

    def get_input_form(self) -> dict[str, dict]:
        return {}


def _embedding_budget(limit: int | None) -> int:
    if limit is None or limit <= 0:
        limit = 8192
    return limit - 10 if limit > 10 else limit


def _has_content(chunk: dict[str, Any], fields: list[str]) -> bool:
    for key in ("text", "content_with_weight", "summary", "image", "img_id", *fields):
        value = chunk.get(key)
        if isinstance(value, str):
            if value.strip():
                return True
        elif isinstance(value, list):
            if any(str(part).strip() for part in value):
                return True
        elif key == "image" and value is not None:
            return True
    return False


class Tokenizer(ProcessBase):
    component_name = "Tokenizer"

    @llm_bundle_scope()
    async def _embedding(self, name: str, chunks: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
        # Tokenization may legitimately produce zero chunks; embedding should be a no-op.
        if not chunks:
            return [], 0

        title_w = float(self._param.filename_embd_weight)
        if not 0 <= title_w <= 1:
            raise ValueError("Filename weight must be between zero and one")
        parts = sum(["full_text" in self._param.search_method, "embedding" in self._param.search_method])
        token_count = 0
        with db_connection() as db:
            # Stored DSL may contain obsolete model selectors. The index and query must use the same dataset binding.
            kb = KnowledgebaseService.get_by_id(db, self._canvas._kb_id) if self._canvas._kb_id else None
            if self._canvas._kb_id and (not kb or kb.tenant_id != self._canvas._tenant_id):
                raise ValueError("Dataset embedding model is unavailable")
            if kb:
                if not (kb.tenant_embd_id or (kb.embd_id or "").strip()):
                    raise ValueError("Dataset embedding model is unavailable")
                if kb.tenant_embd_id:
                    embd_config = get_model_config_by_id(db, kb.tenant_embd_id, tenant_id=kb.tenant_id, model_type="embedding")
                else:
                    embd_config = get_model_config_by_type_and_name(db, self._canvas._tenant_id, LLMType.EMBEDDING.value, kb.embd_id)
            else:
                embd_config = get_tenant_default_model_by_type(db, self._canvas._tenant_id, LLMType.EMBEDDING)
            embedding_model = LLMBundle(db, self._canvas._tenant_id, embd_config)
        texts = []
        valid_pairs = []
        for i, c in enumerate(chunks):
            txt = ""
            if isinstance(self._param.fields, str):
                self._param.fields = [self._param.fields]
            for f in self._param.fields:
                f = c.get(f)
                if isinstance(f, str):
                    txt += f
                elif isinstance(f, list):
                    txt += "\n".join(f)
            cleaned_txt = re.sub(r"</?(table|td|caption|tr|th)( [^<>]{0,12})?>", " ", txt).strip()
            if not cleaned_txt:
                continue
            texts.append(cleaned_txt)
            valid_pairs.append((i, c))

        if not texts:
            return chunks, token_count

        budget = _embedding_budget(embedding_model.max_length)
        title = None
        if name.strip():
            async with embed_limiter:
                async with asyncio.timeout(60):
                    vts, c = await finish_owned_work(thread_pool_exec(embedding_model.encode, [truncate(name, budget)]))
            token_count = embedding_token_count(c, token_count)
            title = np.asarray(vts)
            if title.ndim != 2 or title.shape[0] != 1 or not title.size or not np.isfinite(title).all():
                raise ValueError("Invalid title embedding")

        @timeout(60)
        def batch_encode(txts: list[str]) -> tuple[np.ndarray, int]:
            nonlocal embedding_model
            return embedding_model.encode([truncate(c, budget) for c in txts])

        cnts_batches = []
        for i in range(0, len(texts), settings.EMBEDDING_BATCH_SIZE):
            async with embed_limiter:
                vts, c = await thread_pool_exec(
                    batch_encode,
                    texts[i : i + settings.EMBEDDING_BATCH_SIZE],
                )
            vts = np.asarray(vts)
            if vts.ndim != 2 or not vts.size or len(vts) != min(settings.EMBEDDING_BATCH_SIZE, len(texts) - i) or not np.isfinite(vts).all():
                raise ValueError("Invalid content embedding batch")
            cnts_batches.append(vts)
            token_count = embedding_token_count(c, token_count)
            if i % 33 == 32:
                self.callback(i * 1.0 / len(texts) / parts / settings.EMBEDDING_BATCH_SIZE + 0.5 * (parts - 1))

        cnts = np.concatenate(cnts_batches, axis=0) if len(cnts_batches) > 1 else cnts_batches[0]
        if title is not None and title.shape[1] != cnts.shape[1]:
            raise ValueError("Title and content embedding dimensions differ")
        # Broadcast one title row across batches without flattening the feature dimension.
        vects = title_w * title + (1 - title_w) * cnts if title is not None else cnts

        for i, (_, ck) in enumerate(valid_pairs):
            v = vects[i].tolist()
            ck["q_%d_vec" % len(v)] = v
        return chunks, token_count

    async def _invoke(self, **kwargs: Any) -> None:
        try:
            chunks = kwargs.get("chunks")
            if chunks is not None:
                kwargs["chunks"] = [c for c in chunks if c is not None]

            from_upstream = TokenizerFromUpstream.model_validate(kwargs)
        except Exception as e:
            self.set_output("_ERROR", f"Input error: {e!s}")
            return

        self.set_output("output_format", "chunks")
        if from_upstream.chunks is not None:
            chunks = from_upstream.chunks
        elif from_upstream.output_format in {"text", "html", "markdown"}:
            content = getattr(from_upstream, f"{from_upstream.output_format}_result")
            chunks = [{"text": content}] if content else []
        else:
            chunks = from_upstream.json_result or []
        _logger.debug("tokenizer stage input_chunks=%d", len(chunks))
        fields = self._param.fields
        selected = [fields] if isinstance(fields, str) else fields
        chunks = [chunk for chunk in chunks if _has_content(chunk, selected)]
        for index, chunk in enumerate(chunks):
            chunk["chunk_order_int"] = index
            if not str(chunk.get("text") or "").strip() and chunk.get("content_with_weight"):
                chunk["text"] = chunk["content_with_weight"]
        parts = sum(["full_text" in self._param.search_method, "embedding" in self._param.search_method])
        if "full_text" in self._param.search_method:
            tokenizer = rag_tokenizer.for_language(getattr(self._canvas, "_language", None) or from_upstream.lang)
            self.callback(random.randint(1, 5) / 100.0, "Start to tokenize.")
            for i, ck in enumerate(chunks):
                ck["title_tks"] = tokenizer.tokenize(re.sub(r"\.[a-zA-Z]+$", "", from_upstream.name))
                ck["title_sm_tks"] = tokenizer.fine_grained_tokenize(ck["title_tks"])
                if ck.get("questions"):
                    ck["question_kwd"] = split_questions(ck["questions"])
                    ck["question_tks"] = tokenizer.tokenize(str(ck["questions"]))
                if ck.get("keywords"):
                    ck["important_kwd"] = split_and_sanitize_terms(ck["keywords"], max_term_bytes=256, max_terms=4096)
                    ck["important_tks"] = tokenizer.tokenize(" ".join(ck["important_kwd"]))
                if str(ck.get("summary") or "").strip():
                    ck["content_ltks"] = tokenizer.tokenize(str(ck["summary"]))
                    ck["content_sm_ltks"] = tokenizer.fine_grained_tokenize(ck["content_ltks"])
                elif ck.get("text") and not (ck.get("content_ltks") and ck.get("content_sm_ltks")):
                    ck["content_ltks"] = tokenizer.tokenize(ck["text"])
                    ck["content_sm_ltks"] = tokenizer.fine_grained_tokenize(ck["content_ltks"])
                if i % 100 == 99:
                    self.callback(i * 1.0 / len(chunks) / parts)

            for index, chunk in enumerate(chunks):
                if (str(chunk.get("summary") or "").strip() or str(chunk.get("text") or "").strip()) and not (chunk.get("content_ltks", "").strip() and chunk.get("content_sm_ltks", "").strip()):
                    raise ValueError(f"Missing full-text tokens for chunk {index}")
            self.callback(1.0 / parts, "Finish tokenizing.")

        if "embedding" in self._param.search_method:
            self.callback(random.randint(1, 5) / 100.0 + 0.5 * (parts - 1), "Start embedding inference.")

            if from_upstream.name.strip() == "":
                logging.warning("Tokenizer: empty name provided from upstream, embedding may be not accurate.")

            chunks, token_count = await self._embedding(from_upstream.name, chunks)
            self.set_output("embedding_token_consumption", token_count)

            self.callback(1.0, "Finish embedding.")

        chunks = [finalize_pdf_chunk(ck) for ck in chunks]
        self.set_output("chunks", chunks)
        _logger.debug("tokenizer stage output_chunks=%d", len(chunks))
