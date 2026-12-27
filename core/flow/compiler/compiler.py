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
        # This node schedules work. The worker resolves each template's
        # chat model, then the pipeline, document or tenant default.
        super().check(require_model=False)
        if not isinstance(self.llm_id, str) or (self.llm_id and not self.llm_id.strip()):
            raise ValueError("Invalid compiler model reference")
        groups = self.compilation_template_group_ids
        if isinstance(groups, str):
            groups = [groups]
        if not isinstance(groups, list) or not groups or any(not isinstance(group, str) or not group.strip() for group in groups):
            raise ValueError("Expected nonempty compilation template group IDs")
        self.compilation_template_group_ids = list(dict.fromkeys(group.strip() for group in groups))


def _templates(tenant: str, groups: list[str]) -> list[dict[str, Any]]:
    with db_connection() as db:
        return resolve_pipeline_templates(db, tenant, groups)


class Compiler(ProcessBase):
    component_name = "Compiler"

    async def _invoke(self, **kwargs: Any) -> None:
        self._param.check()
        self.set_output("output_format", "chunks")
        raw = kwargs.get("chunks")
        if raw is None:
            raw = next((value for value in kwargs.values() if isinstance(value, list)), [])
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
            self.callback(0, "No active document templates resolved from the configured groups.")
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
