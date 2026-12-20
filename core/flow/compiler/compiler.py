"""Register a template group for compilation once the source chunks are durable."""

from copy import deepcopy
from typing import Any

import xxhash

from agent.component.llm import LLMParam
from api.db.db_models import db_connection
from api.db.services.compilation_template_group_service import resolve_pipeline_templates
from common.misc_utils import thread_pool_exec
from core.flow.base import ProcessBase, ProcessParamBase


class CompilerParam(ProcessParamBase, LLMParam):
    def __init__(self) -> None:
        super().__init__()
        self.compilation_template_group_ids: list[str] = []

    def check(self) -> None:
        super().check()
        groups = self.compilation_template_group_ids
        if not isinstance(groups, list) or not groups or any(not isinstance(group, str) or not group.strip() for group in groups):
            raise ValueError("Expected nonempty compilation template group IDs")
        self.compilation_template_group_ids = list(dict.fromkeys(group.strip() for group in groups))


def _templates(tenant: str, groups: list[str]) -> list[dict[str, Any]]:
    with db_connection() as db:
        return resolve_pipeline_templates(db, tenant, groups)


class Compiler(ProcessBase):
    component_name = "Compiler"

    def get_input_elements(self) -> dict[str, Any]:
        # Resolve saved prompt references without constructing an unused chat model.
        inputs = self.get_input_elements_from_text(self._param.sys_prompt)
        prompts = self._param.prompts
        if isinstance(prompts, str):
            prompts = [{"content": prompts}]
        for prompt in prompts:
            inputs.update(self.get_input_elements_from_text(prompt["content"]))
        return inputs

    async def _invoke(self, **kwargs: Any) -> None:
        self._param.check()
        self.set_output("output_format", "chunks")
        raw = kwargs.get("chunks")
        if raw is None:
            raw = next((item["value"] for item in self.get_input_elements().values() if isinstance(item.get("value"), list)), [])
        if not isinstance(raw, list):
            raise ValueError("Compiler requires a list of chunks")
        chunks = deepcopy(raw)
        doc_id = self._canvas._doc_id
        self.set_output("chunks", chunks)
        if not chunks or not doc_id:
            return
        for chunk in chunks:
            chunk["doc_id"] = doc_id
            chunk["id"] = xxhash.xxh64((chunk["text"] + str(doc_id)).encode("utf-8")).hexdigest()
        groups = self._param.compilation_template_group_ids
        templates = await thread_pool_exec(_templates, self._canvas.get_tenant_id(), groups)
        if not templates:
            self.callback(0.5, "No flow templates. Tree and artifact templates run from document or dataset tasks.")
            return
        language = kwargs.get("language") or self._canvas._language
        chunk_ids = list(dict.fromkeys(chunk["id"] for chunk in chunks if not chunk.get("toc_kwd") and chunk.get("available_int", 1) == 1))
        if not chunk_ids:
            return
        for template in templates:
            self._canvas.compilation_templates.setdefault(
                template["id"],
                {
                    **template,
                    "pipeline_groups": groups,
                    "pipeline_template_ids": [t["id"] for t in templates],
                    "pipeline_chunk_ids": chunk_ids,
                    "pipeline_model": self._param.llm_id,
                    "pipeline_language": language.strip() if isinstance(language, str) else "",
                    "pipeline_options": {"max_retries": self._param.max_retries, "retry_interval": self._param.delay_after_error},
                },
            )
        self.callback(0.9, f"Scheduled {len(templates)} compilation templates after source indexing.")
