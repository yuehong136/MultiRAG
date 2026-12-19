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

"""
PipelineChunker Component

Run RAGFlow Pipeline-style chunkers (core.app.*) against uploaded files inside an
Agent workflow. Emits plain text chunks for downstream Agent nodes — no
embedding, no persistence. Wraps existing chunker functions; does not
re-implement chunking logic.
"""

import importlib
import json
import logging
import os
from abc import ABC
from collections.abc import Callable
from copy import deepcopy
from typing import Any

from agent.component.base import ComponentBase, ComponentParamBase
from api.db.services.file_service import FileService
from common.connection_utils import timeout

# Parser id -> dotted module path under core.app. Imported lazily so we don't
# pull deepdoc/OCR/VLM machinery at component-discovery time.
_PARSER_MODULES: dict[str, str] = {
    "general": "core.app.naive",
    "naive": "core.app.naive",
    "paper": "core.app.paper",
    "book": "core.app.book",
    "presentation": "core.app.presentation",
    "manual": "core.app.manual",
    "laws": "core.app.laws",
    "qa": "core.app.qa",
    "table": "core.app.table",
    "resume": "core.app.resume",
    "picture": "core.app.picture",
    "one": "core.app.one",
    "audio": "core.app.audio",
    "email": "core.app.email",
    "tag": "core.app.tag",
}


def _load_chunker(parser_id: str) -> Callable[..., list[dict[str, Any]]]:
    return importlib.import_module(_PARSER_MODULES[parser_id.lower()]).chunk


class PipelineChunkerParam(ComponentParamBase):
    def __init__(self) -> None:
        super().__init__()
        self.inputs: list[str] = []
        self.parser_id = "naive"
        self.lang = "English"
        self.from_page = 0
        self.to_page = 100000000
        self.parser_config: dict[str, Any] = {}
        self.outputs = {
            "chunks": {"type": "list", "value": []},
            "chunks_full": {"type": "list", "value": []},
            "summary": {"type": "str", "value": ""},
        }

    def check(self) -> bool:
        if not isinstance(self.parser_id, str) or self.parser_id.lower() not in _PARSER_MODULES:
            raise ValueError("[PipelineChunker] Unknown parser_id.")
        if not isinstance(self.inputs, list) or not all(isinstance(ref, str) and ref.strip() for ref in self.inputs):
            raise ValueError("[PipelineChunker] inputs must be a list of file references.")
        if any(type(page) is not int or page < 0 for page in (self.from_page, self.to_page)) or self.from_page > self.to_page:
            raise ValueError("[PipelineChunker] Expected 0 <= from_page <= to_page.")
        if not isinstance(self.parser_config, dict):
            raise ValueError("[PipelineChunker] parser_config must be a dict.")
        return True


class PipelineChunker(ComponentBase, ABC):
    """Split the caller's uploads without indexing them or writing to a dataset."""

    component_name = "PipelineChunker"

    def reset(self, only_output: bool = False) -> None:
        # The DSL stores an ordered list of references, not the mutable input
        # map ComponentBase clears. Keep execution data out of that list.
        super().reset(only_output=True)
        self._param.debug_inputs = {}
        self._filenames: dict[str, list[str]] = {}

    def get_input_elements(self) -> dict[str, dict[str, Any]]:
        elements = {}
        for ref in self._param.inputs:
            key = ref.strip("{} ")
            elements[key] = {"name": key, "type": "file", "_cpn_id": key.split("@", 1)[0] if "@" in key else ""}
        return elements

    def get_input_form(self) -> dict[str, dict[str, str]]:
        return {key: {"name": key, "type": "file"} for key in self.get_input_elements()}

    def get_input(self, key: str | None = None) -> Any:
        if key is None:
            return {name: self.get_input(name) for name in self.get_input_elements()}
        key = key.strip("{} ")
        if key == "sys.files":
            # Imported workflows may still use the text-facing upload variable.
            key = "sys.file_refs"
        if "@" in key:
            component_id, field = key.split("@", 1)
            source = self._canvas.get_component_obj(component_id)
            if source.component_name in {"Begin", "UserFillUp"}:
                refs = source.get_param("file_refs") or {}
                if field in refs:
                    return refs[field]
        return self._canvas.get_variable_value(key)

    def get_input_values(self) -> dict[str, Any]:
        return getattr(self, "_filenames", {})

    def _get_file_content(self, value: Any) -> tuple[bytes, str]:
        owner = self._canvas.artifact_owner_id
        if not owner:
            raise ValueError("Missing upload owner.")
        descriptor = FileService.resolve_runtime_file_reference(owner, value)
        if descriptor is None:
            raise ValueError("Missing upload reference.")
        blob = FileService.get_blob(owner, descriptor["id"])
        # Several parsers open the supplied name as a path when binary is empty.
        if not blob:
            raise ValueError("Empty upload.")
        return blob, descriptor["name"]

    @timeout(int(os.environ.get("COMPONENT_EXEC_TIMEOUT", 10 * 60)), attempts=1)
    def _invoke(self, **kwargs: Any) -> None:
        self._filenames = {}
        if self.check_if_canceled("PipelineChunker processing"):
            return
        chunker = _load_chunker(self._param.parser_id)
        all_chunks: list[dict[str, Any]] = []
        per_file_counts: list[str] = []

        def progress(prog: float = 0, msg: str = "", **extra: Any) -> None:
            logging.getLogger(__name__).debug("Chunking progress %s", prog)

        for ref in self._param.inputs:
            key = ref.strip("{} ")
            values = kwargs[key] if key in kwargs else self.get_input(key)
            for value in values if isinstance(values, list) else [values]:
                if self.check_if_canceled("PipelineChunker processing"):
                    return
                try:
                    content, filename = self._get_file_content(value)
                except (ValueError, OSError):
                    per_file_counts.append(f"{key}: error (could not resolve file)")
                    continue
                self._filenames.setdefault(key, []).append(filename)
                try:
                    chunks = (
                        chunker(
                            filename,
                            binary=content,
                            tenant_id=self._canvas.get_tenant_id(),
                            lang=self._param.lang,
                            from_page=self._param.from_page,
                            to_page=self._param.to_page,
                            parser_config=deepcopy(self._param.parser_config),
                            callback=progress,
                        )
                        or []
                    )
                    # Raster objects are transient parser state, never canvas JSON.
                    records = [{k: v for k, v in chunk.items() if k != "image"} for chunk in chunks]
                    json.dumps(records, allow_nan=False)
                except Exception as exc:
                    logging.getLogger(__name__).warning("File chunking failed (%s)", type(exc).__name__)
                    per_file_counts.append(f"{filename}: error (chunking failed)")
                    continue
                if self.check_if_canceled("PipelineChunker processing"):
                    return
                all_chunks.extend(records)
                per_file_counts.append(f"{filename}: {len(records)} chunks")

        texts = [chunk.get("content_with_weight") or chunk.get("text") for chunk in all_chunks]
        text_only = [text for text in texts if isinstance(text, str) and text]
        self.set_output("chunks", text_only)
        self.set_output("chunks_full", all_chunks)
        summary = f"Parser: {self._param.parser_id} | Files: {len(per_file_counts)} | Chunks: {len(text_only)}"
        self.set_output("summary", summary + (" | " + "; ".join(per_file_counts) if per_file_counts else ""))

    def thoughts(self) -> str:
        return f"Chunking with `{self._param.parser_id}` strategy..."
