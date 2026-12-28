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
import hashlib
import json
import logging
import random
import re
from copy import copy, deepcopy
from typing import Any

import xxhash

from agent.component.llm import LLM, LLMParam
from common.metadata_utils import turn2jsonschema, update_metadata_to
from common.string_utils import split_and_sanitize_terms, split_questions
from core.flow.base import ProcessBase, ProcessParamBase
from core.flow.extractor.extractor_tag import chunk_text, run_auto_tags, visible_answer
from core.nlp import rag_tokenizer
from core.prompts.generator import gen_metadata, keyword_extraction, question_proposal, run_toc_from_text
from core.utils.redis_conn import REDIS_CONN

_logger = logging.getLogger(__name__)


class ExtractorParam(ProcessParamBase, LLMParam):
    def __init__(self) -> None:
        super().__init__()
        self.field_name = ""
        self.auto_keywords = 0
        self.auto_questions = 0
        self.auto_tags = 0
        self.enable_metadata = 0
        self.metadata: list[dict[str, Any]] | dict[str, Any] = []
        self.tag_file_id = ""
        self.knowledge_compilation: dict[str, Any] = {}

    def update(self, conf: dict[str, Any], allow_redundant: bool = False) -> "ExtractorParam":
        # Canonicalize once so validation, reference discovery and rendering
        # all see the same messages. Do not rewrite a shared pipeline template.
        options = dict(conf)
        if isinstance(options.get("system_prompt"), str):
            options["sys_prompt"] = options.pop("system_prompt")
        if isinstance(options.get("prompt"), str):
            options["prompts"] = options.pop("prompt")
        prompts = options.get("prompts")
        if isinstance(prompts, str):
            options["prompts"] = [{"role": "user", "content": prompts}]
        elif isinstance(prompts, list):
            options["prompts"] = [{**item, "role": item.get("role") or "user"} if isinstance(item, dict) else item for item in prompts]
        super().update(options, allow_redundant)
        return self

    def check(self) -> None:
        if not isinstance(self.field_name, str):
            raise ValueError("Result destination must be a string")
        if self.field_name:
            super().check(require_model=False)
        if not isinstance(self.tag_file_id, str):
            raise ValueError("tag_file_id must be a string")
        if not isinstance(self.enable_metadata, int) or self.enable_metadata < 0:
            raise ValueError("enable_metadata must be a boolean or nonnegative integer")
        if self.enable_metadata and (not isinstance(self.metadata, (list, dict)) or (self.metadata and not turn2jsonschema(self.metadata).get("properties"))):
            raise ValueError("metadata must be a field list or object schema")
        for name in ("auto_keywords", "auto_questions", "auto_tags"):
            value = getattr(self, name)
            if type(value) is not int or value < 0:
                raise ValueError(f"{name} must be a nonnegative integer")


class Extractor(ProcessBase, LLM):
    component_name = "Extractor"
    _param: ExtractorParam

    async def _build_TOC(self, docs: list[dict[str, Any]]) -> dict[str, Any] | None:
        self.callback(0.2, message="Start to generate table of content ...")
        docs = sorted(
            docs,
            key=lambda d: (
                d.get("page_num_int", 0)[0] if isinstance(d.get("page_num_int", 0), list) else d.get("page_num_int", 0),
                d.get("top_int", 0)[0] if isinstance(d.get("top_int", 0), list) else d.get("top_int", 0),
            ),
        )
        toc = await run_toc_from_text([d["text"] for d in docs], self.chat_mdl)
        _logger.debug("extractor stage toc_entries=%d", len(toc))
        ii = 0
        while ii < len(toc):
            try:
                idx = int(toc[ii]["chunk_id"])
                del toc[ii]["chunk_id"]
                toc[ii]["ids"] = [docs[idx]["id"]]
                if ii == len(toc) - 1:
                    break
                for jj in range(idx + 1, int(toc[ii + 1]["chunk_id"]) + 1):
                    toc[ii]["ids"].append(docs[jj]["id"])
            except Exception as e:
                logging.exception(e)
            ii += 1

        if toc:
            d = deepcopy(docs[-1])
            d["doc_id"] = self._canvas._doc_id
            d["toc"] = d["content_with_weight"] = json.dumps(toc, ensure_ascii=False)
            d["toc_kwd"] = "toc"
            d["available_int"] = 0
            d["page_num_int"] = [100000000]
            d["id"] = xxhash.xxh64((d["content_with_weight"] + str(d["doc_id"])).encode("utf-8", "surrogatepass")).hexdigest()
            return d
        return None

    def _register_structure(self) -> None:
        """Declare work for the ingestion worker after source indexing succeeds."""
        from api.db.services.compilation_template_group_service import Template

        cfg = deepcopy(self._param.knowledge_compilation)
        kind = cfg.get("kind") or self._param.field_name
        cfg["kind"] = "hypergraph" if kind == "graph" else kind
        if cfg["kind"] in {"artifacts", "tree"}:
            raise ValueError("Use a document compilation group for this template kind")
        key = "flow-" + xxhash.xxh64(self._id.encode()).hexdigest()
        template = Template.model_validate({"id": key, "name": self._id, "kind": cfg["kind"], "config": cfg})
        self._canvas.compilation_templates[key] = {**template.model_dump(), "pipeline_model": self._param.llm_id}

    async def _prepare_tag_model(self) -> tuple[str, int]:
        await self._prepare_chat_model()
        if self.chat_mdl is None:
            raise LookupError("Extractor tag model unavailable")
        registration = self._param.llm_id
        if self._model_selection:
            _, reference, _, selection = self._model_selection
            registration = selection["config"].get("id") or reference
        return registration, self.chat_mdl.max_length

    @staticmethod
    def _parse_metadata(raw: str, schema: dict[str, Any]) -> dict[str, Any]:
        text = visible_answer(raw).strip()
        if text.startswith("```") and text.endswith("```"):
            text = text.partition("\n")[2][:-3]
        try:
            values = json.loads(text)
        except ValueError:
            return {}
        if not isinstance(values, dict):
            return {}
        return {key: v for key, v in values.items() if key in schema["properties"] and v is not None and not (isinstance(v, str) and not v.strip())}

    async def _extract_metadata(self, text: str, schema: dict[str, Any]) -> dict[str, Any]:
        # A canonical, active registration is required for cross-task reuse.
        key = ""
        if self._model_selection:
            registration = self._model_selection[3]["config"].get("id")
            tenant = self._canvas.get_tenant_id()
            if registration and tenant:
                material = json.dumps([tenant, registration, schema, text], ensure_ascii=False, sort_keys=True).encode()
                key = "extractor:metadata:" + hashlib.sha256(material).hexdigest()
                try:
                    raw = await asyncio.to_thread(REDIS_CONN.get, key)
                    if raw and (cached := self._parse_metadata(raw.decode() if isinstance(raw, bytes) else raw, schema)):
                        return cached
                except Exception:
                    _logger.warning("Extractor metadata cache read failed")
        try:
            result = self._parse_metadata(await gen_metadata(self.chat_mdl, schema, text), schema)
        except Exception:
            raise RuntimeError("Extractor metadata request failed") from None
        if key and result:
            try:
                await asyncio.to_thread(REDIS_CONN.set, key, json.dumps(result), 86400)
            except Exception:
                _logger.warning("Extractor metadata cache write failed")
        return result

    async def _enrich(self, chunks: list[dict[str, Any]]) -> None:
        keywords, questions = self._param.auto_keywords, self._param.auto_questions
        schema = turn2jsonschema(self._param.metadata) if self._param.enable_metadata else {}
        if not (keywords or questions or schema):
            return
        jobs: list[tuple[str, dict[str, Any] | None]] = []
        by_text: dict[str, list[dict[str, Any]]] = {}
        for chunk in chunks:
            text = chunk_text(chunk).strip()
            if not text:
                continue
            if (keywords and "important_kwd" not in chunk) or (questions and "question_kwd" not in chunk):
                jobs.append((text, chunk))
            if schema:
                by_text.setdefault(text, []).append(chunk)
        jobs.extend((text, None) for text in by_text)
        if not jobs:
            return
        await self._prepare_chat_model()
        tokenizer = rag_tokenizer.for_language(getattr(self._canvas, "_language", None))
        pending = iter(jobs)

        async def worker() -> None:
            for text, current in pending:
                if current is None:
                    metadata = await self._extract_metadata(text, schema)
                    if metadata:
                        for row in by_text[text]:
                            row["metadata"] = update_metadata_to(deepcopy(metadata), row.get("metadata"))
                    continue
                async with asyncio.TaskGroup() as group:
                    words = group.create_task(keyword_extraction(self.chat_mdl, text, keywords)) if keywords and "important_kwd" not in current else None
                    questions_task = group.create_task(question_proposal(self.chat_mdl, text, questions)) if questions and "question_kwd" not in current else None
                if words:
                    terms = split_and_sanitize_terms(words.result(), max_term_bytes=256, max_terms=keywords)
                    if terms:
                        current["important_kwd"] = terms
                        current["important_tks"] = tokenizer.tokenize(" ".join(terms))
                if questions_task and (lines := split_questions(questions_task.result())[:questions]):
                    current["question_kwd"] = lines
                    current["question_tks"] = tokenizer.tokenize("\n".join(lines))

        try:
            async with asyncio.TaskGroup() as group:
                workers = [group.create_task(worker()) for _ in range(min(len(jobs), 4))]
            # TaskGroup treats a cancelled child as successful group shutdown.
            # An interrupted provider must not publish a partially enriched file.
            for task in workers:
                task.result()
        except ExceptionGroup as exc:
            # All workers have stopped. Surface the underlying node error.
            failure: BaseException = exc
            while isinstance(failure, BaseExceptionGroup):
                failure = failure.exceptions[0]
            raise failure from None

    def _chunk_messages(self, args: dict[str, Any], chunks_key: str, chunk: dict[str, Any]) -> list[dict[str, Any]]:
        text = chunk_text(chunk)
        values = {**args, chunks_key: text, "chunks": text, "text": text, "content_with_weight": text}
        values.update({k: v for k, v in chunk.items() if re.fullmatch(r"[a-zA-Z_][a-zA-Z_0-9]*", k)})
        # Canvas references and chunk placeholders are rendered in a single pass.
        # Unreferenced fields may contain binary data and must never be serialized.
        templates = [self._param.sys_prompt, *(p["content"] for p in self._param.prompts)]
        refs = {key for template in templates for key in re.findall(r"\{([^{}]+)\}", template)}
        rendered: dict[str, str] = {}
        for key in refs & values.keys():
            value = values[key]
            rendered[key] = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
        msg, system = self._sys_prompt_and_msg([], rendered)
        if text and not any(rendered.get(key, "").strip() for key in (chunks_key, "text", "chunks", "content_with_weight")):
            if msg and msg[-1]["role"] == "user":
                msg[-1]["content"] = msg[-1]["content"] + "\n\n" + text if msg[-1]["content"] else text
            else:
                msg.append({"role": "user", "content": text})
        return [{"role": "system", "content": system}, *msg]

    def _prompt_context(self, inputs: dict[str, Any]) -> "Extractor":
        # Runtime overrides must not change prompts in the next invocation.
        context = copy(self)
        context._param = copy(self._param)
        for key in ("system_prompt", "sys_prompt"):
            value = inputs.get(key)
            if isinstance(value, str) and value:
                context._param.sys_prompt = value
                break
        prompt = inputs.get("prompt")
        if isinstance(prompt, str) and prompt:
            context._param.prompts = [{"role": "user", "content": prompt}]
        return context

    async def _invoke(self, **kwargs: Any) -> None:
        self.set_output("output_format", "chunks")
        self.callback(random.randint(1, 5) / 100.0, "Start to generate.")
        chunks_key = "chunks"
        args: dict[str, Any] = {}
        source = kwargs.get("chunks", kwargs.get("json", []))
        prompts = self._prompt_context(kwargs) if self._param.field_name else self
        if self._param.field_name:
            for key, item in prompts.get_input_elements().items():
                args[key] = item["value"]
                if isinstance(args[key], list):
                    source, chunks_key = args[key], key
        if not isinstance(source, list) or not all(isinstance(row, dict) for row in source):
            raise ValueError("Extractor input must be a list of chunks")
        _logger.debug("extractor stage input_chunks=%d", len(source))
        chunks = deepcopy(source)
        if self._param.auto_tags and self._param.tag_file_id.strip() and chunks:
            await run_auto_tags(
                chunks,
                self._canvas.get_tenant_id(),
                self._param.tag_file_id.strip(),
                getattr(self._canvas, "_language", "") or "",
                self._param.auto_tags,
                self._param.llm_id or "",
                self._prepare_tag_model,
                self._generate_async,
            )
        await self._enrich(chunks)
        if not self._param.field_name:
            self._finish_extraction(chunks)
            return

        if chunks:
            # Only explicitly saved legacy inline templates trigger compilation.
            legacy = self._param.knowledge_compilation and self._param.field_name in {"set", "list", "graph"}
            if self._param.field_name == "toc" or legacy:
                for ck in chunks:
                    ck["doc_id"] = self._canvas._doc_id
                    ck["id"] = xxhash.xxh64((ck["text"] + str(ck["doc_id"])).encode("utf-8")).hexdigest()
                if self._param.field_name == "toc":
                    await self._prepare_chat_model()
                    toc = await self._build_TOC(chunks)
                    if toc is not None:
                        chunks.append(toc)
                elif self._canvas._doc_id:
                    self._register_structure()
                self._finish_extraction(chunks)
                return

            await self._prepare_chat_model()
            prog = 0
            for i, ck in enumerate(chunks):
                msg = prompts._chunk_messages(args, chunks_key, ck)
                ck[self._param.field_name] = visible_answer(await self._generate_async(msg))
                prog += 1.0 / len(chunks)
                if i % (len(chunks) // 100 + 1) == 1:
                    self.callback(prog, f"{i + 1} / {len(chunks)}")
            self._finish_extraction(chunks)
        else:
            await self._prepare_chat_model()
            msg = prompts._chunk_messages(args, chunks_key, {})
            self._finish_extraction([{self._param.field_name: visible_answer(await self._generate_async(msg))}])

    def _finish_extraction(self, chunks: list[dict[str, Any]]) -> None:
        self.set_output("chunks", chunks)
        _logger.debug("extractor stage output_chunks=%d", len(chunks))
