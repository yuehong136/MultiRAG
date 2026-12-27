#
#  Copyright 2024 The InfiniFlow Authors. All Rights Reserved.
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

try:
    import nest_asyncio

    nest_asyncio.apply()
except Exception:
    pass
import inspect
import json
import logging
import os
import random
import re
import tempfile
from collections.abc import AsyncIterator, Iterator
from contextlib import aclosing
from functools import partial
from typing import Any

from jinja2.sandbox import SandboxedEnvironment

from agent.component.base import ComponentBase, ComponentParamBase

_jinja2_sandbox = SandboxedEnvironment()

from api.db.db_models import async_db_connection
from api.db.joint_services.memory_message_service import queue_save_to_memory_task
from common import settings
from common.asyncio_utils import finish_owned_work
from common.connection_utils import timeout
from common.exceptions import TaskCanceledException
from common.misc_utils import get_uuid


def _fallback_message_text(inputs: dict[str, Any]) -> str:
    """Use unambiguous upstream text, never control fields or transport credentials."""
    formalized = inputs.get("formalized_content")
    if isinstance(formalized, str) and formalized.strip():
        return formalized
    candidates = []
    for key, value in inputs.items():
        if key.startswith(("_", "sys.")) or key in {
            "state",
            "output_format",
            "voice",
            "lang",
            "auto_play",
            "memory_save",
            "stream",
            "memory_ids",
            "memory_error",
            "downloads",
            "api_key",
            "password",
            "token",
            "user_id",
            "tenant_id",
        }:
            continue
        if isinstance(value, str) and value.strip():
            candidates.append(value)
    return candidates[0] if len(candidates) == 1 else ""


class MessageParam(ComponentParamBase):
    """
    Define the Message component parameters.
    """

    def __init__(self) -> None:
        super().__init__()
        self.content: list[str] = []
        self.stream = True
        self.output_format: str | None = None  # default output format
        self.auto_play = False
        self.memory_ids: list[str] = []  # Memory IDs to save conversation
        self.structured_memory = False
        self.outputs = {
            "content": {"type": "str"},
            "downloads": {"type": "list"},
        }

    def check(self) -> bool:
        if isinstance(self.content, str):
            self.content = [self.content]
        if not isinstance(self.content, list) or any(not isinstance(item, str) for item in self.content):
            raise ValueError("[Message] Content must be text or a list of strings")
        self.check_boolean(self.stream, "[Message] stream")
        self.check_boolean(self.structured_memory, "[Message] structured_memory")
        return True


class Message(ComponentBase):
    _param: MessageParam
    component_name = "Message"

    @staticmethod
    def _is_download_info(value: Any) -> bool:
        return isinstance(value, dict) and all(key in value for key in ("doc_id", "filename", "mime_type"))

    @staticmethod
    def _download_info_includes_content(value: Any) -> bool:
        return isinstance(value, dict) and bool(value.get("include_download_info_in_content"))

    @staticmethod
    def _normalize_download_info(value: Any) -> Any:
        if isinstance(value, list):
            return [Message._normalize_download_info(item) for item in value]
        if not isinstance(value, dict):
            return value
        normalized = value.copy()
        normalized.pop("include_download_info_in_content", None)
        return normalized

    def _extract_downloads(self, value: Any) -> list[dict[str, Any]]:
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except Exception:
                return []

        if self._is_download_info(value):
            return [value]

        if isinstance(value, list) and all(self._is_download_info(item) for item in value):
            return value

        return []

    def _stringify_message_value(
        self,
        value: Any,
        delimiter: str | None = None,
        downloads: list[dict[str, Any]] | None = None,
        fallback_to_str: bool = False,
    ) -> str:
        extracted_downloads = self._extract_downloads(value)
        if extracted_downloads:
            if downloads is not None:
                downloads.extend(self._normalize_download_info(item) for item in extracted_downloads)
            if any(self._download_info_includes_content(item) for item in extracted_downloads):
                # Decode recognized JSON strings before serializing, so the
                # payload remains an object/list rather than quoted JSON text.
                if isinstance(value, str):
                    value = json.loads(value)
                try:
                    return json.dumps(self._normalize_download_info(value), ensure_ascii=False)
                except (TypeError, ValueError):
                    return str(value) if fallback_to_str else ""
            return ""

        if value is None:
            return ""

        if isinstance(value, list) and delimiter:
            return delimiter.join(str(item) for item in value)

        if isinstance(value, str):
            return value

        try:
            return json.dumps(value, ensure_ascii=False)
        except Exception:
            if fallback_to_str:
                return str(value)
            return ""

    def consumes_component(self, component_id: str) -> bool:
        # The template is picked at invocation. Every possible choice must
        # consume this exact content stream through the async renderer.
        if not self._param.stream or not self._param.content:
            return False
        for text in self._param.content:
            if self._is_jinjia2(text) or not any(ref == f"{component_id}@content" for _, ref in self._iter_input_references(text)):
                return False
        return True

    def iter_variable_references(self) -> Iterator[str]:
        for _, ref in self._iter_input_references("".join(self._param.content)):
            yield ref

    def get_input_elements(self) -> dict[str, Any]:
        return self.get_input_elements_from_text("".join(self._param.content))

    def get_input(self, key: str | None = None) -> Any:
        if key or not isinstance(self._param, MessageParam) or any(self._param.content):
            return super().get_input(key)
        # Only read a completed predecessor in the active branch. A join
        # with multiple producers requires an explicit output template.
        upstream = self.get_upstream()
        if len(upstream) != 1 or not self._canvas.variable_available(f"{upstream[0]}@content"):
            return {}
        previous = self._canvas.get_component_obj(upstream[0])
        if previous.error():
            return {}
        text = _fallback_message_text(previous.output())
        return {"formalized_content": text} if text else {}

    def get_kwargs(
        self,
        script: str,
        kwargs: dict[str, Any] | None = None,
        delimiter: str | None = None,
        downloads: list[dict[str, Any]] | None = None,
    ) -> tuple[str, dict[str, Any], dict[str, Any]]:
        """Return the template, literal replacements and Jinja expression context."""
        kwargs = dict(kwargs) if kwargs is not None else {}
        references = self.get_input_elements_from_text(script)
        for k, v in references.items():
            if k in kwargs:
                continue
            v = v["value"]
            if v is None:
                v = ""
            ans = ""
            if isinstance(v, partial):
                iter_obj = v()
                if inspect.isasyncgen(iter_obj):
                    ans = asyncio.run(self._consume_async_gen(iter_obj))
                else:
                    for t in iter_obj:
                        ans += t
            else:
                ans = self._stringify_message_value(v, delimiter, downloads)
            if not ans:
                ans = ""
            kwargs[k] = ans
            self.set_input_value(k, ans)

        # Render graph values after Jinja. A value may contain another reference
        # or the literal name of a variable, so give each reference its own token.
        tokens = {name: f"__ref_{get_uuid()}__" for name in references}
        script = self.string_format(script, tokens)
        bindings = {}
        context = {}
        for name, value in kwargs.items():
            key = re.sub("[@:.]", "_", name)
            context[key] = value
            if name in tokens:
                bindings[tokens[name]] = value
            else:
                script = script.replace("{" + name + "}", key)
                bindings[key] = value
        return script, bindings, context

    async def _consume_async_gen(self, agen):
        """Helper to consume an async generator and return the accumulated string."""
        buf = ""
        async for t in agen:
            buf += t
        return buf

    async def _stream(self, rand_cnt: str, *, literal: bool = False) -> AsyncIterator[str]:
        s = 0
        all_content = ""
        cache: dict[str, str] = {}
        downloads: list[dict[str, Any]] = []
        for r, ref in () if literal else self._iter_input_references(rand_cnt):
            if self.check_if_canceled("Message streaming"):
                raise TaskCanceledException("Task has been canceled")

            all_content += rand_cnt[s : r.start()]
            yield rand_cnt[s : r.start()]
            s = r.end()
            exp = r.group(1) or r.group(2)
            if exp in cache:
                yield cache[exp]
                all_content += cache[exp]
                continue

            v = self._canvas.get_variable_value(ref)
            if v is None:
                v = ""
            if isinstance(v, partial):
                cnt = ""
                iter_obj = v()
                if inspect.isasyncgen(iter_obj):
                    async with aclosing(iter_obj) as pieces:
                        async for t in pieces:
                            if self.check_if_canceled("Message streaming"):
                                raise TaskCanceledException("Task has been canceled")

                            all_content += t
                            cnt += t
                            yield t
                else:
                    for t in iter_obj:
                        if self.check_if_canceled("Message streaming"):
                            raise TaskCanceledException("Task has been canceled")

                        all_content += t
                        cnt += t
                        yield t
                cache[exp] = cnt
                self.set_input_value(exp, cnt)
                continue
            elif inspect.isawaitable(v):
                v = await v
            v = self._stringify_message_value(v, downloads=downloads, fallback_to_str=True)
            yield v
            self.set_input_value(exp, v)
            all_content += v
            cache[exp] = v

        if s < len(rand_cnt):
            if self.check_if_canceled("Message streaming"):
                raise TaskCanceledException("Task has been canceled")

            all_content += rand_cnt[s:]
            yield rand_cnt[s:]

        self.set_output("downloads", downloads)
        self.set_output("content", all_content)
        await finish_owned_work(asyncio.to_thread(self._convert_content, all_content))
        if not self.check_if_canceled("Memory save"):
            await self._save_to_memory(all_content)

    def _is_jinjia2(self, content: str) -> bool:
        patt = [r"\{%.*%\}", "{{", "}}"]
        return any(re.search(p, content) for p in patt)

    @staticmethod
    def _apply_kwargs(content: str, kwargs: dict[str, Any]) -> str:
        for name, value in kwargs.items():
            if value is not None:
                content = content.replace(name, str(value))
        return content

    def _invoke(self, **kwargs: Any) -> None:
        """Keep synchronous consumers while Canvas awaits the native async path."""
        asyncio.run(self._invoke_async(**kwargs))

    @timeout(int(os.environ.get("COMPONENT_EXEC_TIMEOUT", 10 * 60)), attempts=1)
    async def _invoke_async(self, **kwargs: Any) -> None:
        if self.check_if_canceled("Message processing"):
            return
        for key in ("memory_error", "memory_operations"):
            if key in self._param.outputs:
                self.set_output(key, None)

        self._param.outputs.pop("_ERROR", None)
        self.set_output("downloads", [])
        self.set_output("content", "")
        runtime_text = kwargs.pop("text", None)
        runtime_content = kwargs.pop("content", None)
        selected = runtime_text if isinstance(runtime_text, str) and runtime_text else runtime_content
        if isinstance(selected, list) and selected and isinstance(selected[0], str):
            selected = selected[0]
        if not selected and self._param.content:
            selected = random.choice(self._param.content)
        # Tool output is data. Braces in an excerpt are not a second
        # template and must not read unrelated canvas variables.
        literal = not selected
        if literal:
            selected = _fallback_message_text(kwargs)
            if not selected:
                raise ValueError("[Message] Content is empty")
        if descriptors := self._extract_downloads(selected):
            # A whole descriptor is a file, never a Jinja template or spoken text.
            self.set_output("downloads", [self._normalize_download_info(item) for item in descriptors])
            return
        if not isinstance(selected, str):
            raise ValueError("[Message] Content must be text or a download descriptor")
        rand_cnt = selected
        if self._param.stream and (literal or not self._is_jinjia2(rand_cnt)):
            self.set_output("content", partial(self._stream, rand_cnt, literal=True) if literal else partial(self._stream, rand_cnt))
            return

        downloads: list[dict[str, Any]] = []
        if literal:
            content = rand_cnt
        else:
            rand_cnt, bindings, context = self.get_kwargs(rand_cnt, kwargs, downloads=downloads)
            template = _jinja2_sandbox.from_string(rand_cnt)
            try:
                content = template.render(context)
            except Exception as e:
                logging.warning("Jinja2 template rendering failed kind=%s", type(e).__name__)
                content = rand_cnt
            content = self._apply_kwargs(content, bindings)

        if self.check_if_canceled("Message processing"):
            return

        self.set_output("downloads", downloads)
        self.set_output("content", content)
        await finish_owned_work(asyncio.to_thread(self._convert_content, content))
        if not self.check_if_canceled("Memory save"):
            await self._save_to_memory(content)

    def thoughts(self) -> str:
        return ""

    def _parse_markdown_table_lines(self, table_lines: list):
        """
        Parse a list of Markdown table lines into a pandas DataFrame.

        Args:
            table_lines: List of strings, each representing a row in the Markdown table
                        (excluding separator lines like |---|---|)

        Returns:
            pandas DataFrame with the table data, or None if parsing fails
        """
        import pandas as pd

        if not table_lines:
            return None

        rows = []
        headers = None

        def _coerce_excel_cell_type(cell: str) -> str | int | float:
            # Convert markdown cell text to native numeric types when safe,so Excel writes numeric cells instead of text.
            if not isinstance(cell, str):
                return cell

            value = cell.strip()
            if value == "":
                return ""

            # Keep values like "00123" as text to avoid losing leading zeros.
            if re.match(r"^[+-]?0\d+$", value):
                return cell

            # Support thousand separators like 1,234 or 1,234.56
            numeric_candidate = value
            if re.match(r"^[+-]?\d{1,3}(,\d{3})+(\.\d+)?$", value):
                numeric_candidate = value.replace(",", "")

            if re.match(r"^[+-]?\d+$", numeric_candidate):
                try:
                    return int(numeric_candidate)
                except ValueError:
                    return cell

            if re.match(r"^[+-]?(\d+\.\d+|\d+\.|\.\d+)([eE][+-]?\d+)?$", numeric_candidate) or re.match(r"^[+-]?\d+[eE][+-]?\d+$", numeric_candidate):
                try:
                    return float(numeric_candidate)
                except ValueError:
                    return cell

            return cell

        for line in table_lines:
            # Split by | and clean up
            cells = [cell.strip() for cell in line.split("|")]
            # Remove empty first and last elements from split (caused by leading/trailing |)
            cells = [c for c in cells if c]

            if headers is None:
                headers = cells
            else:
                cells = [_coerce_excel_cell_type(c) for c in cells]
                rows.append(cells)

        if headers and rows:
            # Ensure all rows have same number of columns as headers
            normalized_rows = []
            for row in rows:
                while len(row) < len(headers):
                    row.append("")
                normalized_rows.append(row[: len(headers)])

            return pd.DataFrame(normalized_rows, columns=headers)

        return None

    @staticmethod
    def _strip_thinking(content: str) -> str:
        """Remove reasoning only from the export copy, including interrupted blocks."""
        if not isinstance(content, str) or ("<think>" not in content and "</think>" not in content):
            return content
        depth = 0
        visible = []
        for part in re.split(r"(</?think>)", content):
            if part == "<think>":
                depth += 1
            elif part == "</think>":
                depth = max(0, depth - 1)
            elif not depth:
                visible.append(part)
        return re.sub(r"\n{3,}", "\n\n", "".join(visible)).strip()

    def _convert_content(self, content: Any) -> None:
        if not self._param.output_format:
            return

        content = self._strip_thinking(content)
        import pypandoc

        doc_id = get_uuid()

        if self._param.output_format.lower() not in {"markdown", "html", "pdf", "docx", "xlsx"}:
            self._param.output_format = "markdown"

        try:
            if self._param.output_format in {"markdown", "html"}:
                if isinstance(content, str):
                    converted = pypandoc.convert_text(
                        content,
                        to=self._param.output_format,
                        format="markdown",
                    )
                else:
                    converted = pypandoc.convert_file(
                        content,
                        to=self._param.output_format,
                        format="markdown",
                    )

                binary_content = converted.encode("utf-8")

            elif self._param.output_format == "xlsx":
                from io import BytesIO

                import pandas as pd

                logging.info("XLSX Parser: Content length=%s", len(content) if content else 0)

                # Try to parse ALL Markdown tables from the content
                # Each table will be written to a separate sheet
                tables = []  # List of (sheet_name, dataframe)

                if isinstance(content, str):
                    lines = content.strip().split("\n")
                    logging.info(f"XLSX Parser: Total lines={len(lines)}, lines starting with '|': {sum(1 for line in lines if line.strip().startswith('|'))}")
                    current_table_lines = []
                    current_table_title = None
                    pending_title = None
                    in_table = False
                    table_count = 0

                    for i, line in enumerate(lines):
                        stripped = line.strip()

                        # Check for potential table title (lines before a table)
                        # Look for patterns like "Table 1:", "## Table", or markdown headers
                        if not in_table and stripped and not stripped.startswith("|"):
                            # Check if this could be a table title
                            lower_stripped = stripped.lower()
                            if lower_stripped.startswith("table") or stripped.startswith("#") or ":" in stripped:
                                pending_title = stripped.lstrip("#").strip()

                        if stripped.startswith("|") and "|" in stripped[1:]:
                            # Check if this is a separator line (|---|---|)
                            cleaned = stripped.replace(" ", "").replace("|", "").replace("-", "").replace(":", "")
                            if cleaned == "":
                                continue  # Skip separator line

                            if not in_table:
                                # Starting a new table
                                in_table = True
                                current_table_lines = []
                                current_table_title = pending_title
                                pending_title = None

                            current_table_lines.append(stripped)

                        elif in_table and not stripped.startswith("|"):
                            # End of current table - save it
                            if current_table_lines:
                                df = self._parse_markdown_table_lines(current_table_lines)
                                if df is not None and not df.empty:
                                    table_count += 1
                                    # Generate sheet name
                                    if current_table_title:
                                        # Clean and truncate title for sheet name
                                        sheet_name = current_table_title[:31]
                                        sheet_name = sheet_name.replace("/", "_").replace("\\", "_").replace("*", "").replace("?", "").replace("[", "").replace("]", "").replace(":", "")
                                    else:
                                        sheet_name = f"Table_{table_count}"
                                    tables.append((sheet_name, df))

                            # Reset for next table
                            in_table = False
                            current_table_lines = []
                            current_table_title = None

                            # Check if this line could be a title for the next table
                            if stripped:
                                lower_stripped = stripped.lower()
                                if lower_stripped.startswith("table") or stripped.startswith("#") or ":" in stripped:
                                    pending_title = stripped.lstrip("#").strip()

                    # Don't forget the last table if content ends with a table
                    if in_table and current_table_lines:
                        df = self._parse_markdown_table_lines(current_table_lines)
                        if df is not None and not df.empty:
                            table_count += 1
                            if current_table_title:
                                sheet_name = current_table_title[:31]
                                sheet_name = sheet_name.replace("/", "_").replace("\\", "_").replace("*", "").replace("?", "").replace("[", "").replace("]", "").replace(":", "")
                            else:
                                sheet_name = f"Table_{table_count}"
                            tables.append((sheet_name, df))

                # Fallback: if no tables found, create single sheet with content
                if not tables:
                    df = pd.DataFrame({"Content": [content if content else ""]})
                    tables = [("Data", df)]

                # Write all tables to Excel, each in a separate sheet
                excel_io = BytesIO()
                with pd.ExcelWriter(excel_io, engine="openpyxl") as writer:
                    used_names = set()
                    for sheet_name, df in tables:
                        # Ensure unique sheet names
                        original_name = sheet_name
                        counter = 1
                        while sheet_name in used_names:
                            suffix = f"_{counter}"
                            sheet_name = original_name[: 31 - len(suffix)] + suffix
                            counter += 1
                        used_names.add(sheet_name)
                        df.to_excel(writer, sheet_name=sheet_name, index=False)

                excel_io.seek(0)
                binary_content = excel_io.read()

                logging.info("Generated Excel sheets=%d", len(tables))

            else:  # pdf, docx
                with tempfile.NamedTemporaryFile(suffix=f".{self._param.output_format}", delete=False) as tmp:
                    tmp_name = tmp.name

                try:
                    if isinstance(content, str):
                        pypandoc.convert_text(
                            content,
                            to=self._param.output_format,
                            format="markdown",
                            outputfile=tmp_name,
                        )
                    else:
                        pypandoc.convert_file(
                            content,
                            to=self._param.output_format,
                            format="markdown",
                            outputfile=tmp_name,
                        )

                    with open(tmp_name, "rb") as f:
                        binary_content = f.read()

                finally:
                    if os.path.exists(tmp_name):
                        os.remove(tmp_name)

            settings.STORAGE_IMPL.put(self._canvas.artifact_owner_id, doc_id, binary_content)
            self.set_output("attachment", {"doc_id": doc_id, "format": self._param.output_format, "file_name": f"{doc_id[:8]}.{self._param.output_format}"})

            logging.info(f"Converted content uploaded as {doc_id} (format={self._param.output_format})")

        except Exception as e:
            logging.error("Message conversion failed format=%s kind=%s", self._param.output_format, type(e).__name__)

    async def _save_to_memory(self, content: Any) -> tuple[bool, str]:
        """Save conversation to memory if memory_ids are configured."""
        if not hasattr(self._param, "memory_ids") or not self._param.memory_ids:
            return True, "No memory selected."
        if getattr(self._canvas, "memory_read_only", False):
            return False, "Shared agents cannot write memory."

        get_run_context = getattr(self._canvas, "get_run_context", None)
        run_context = get_run_context() if get_run_context is not None else None
        if run_context is not None and run_context.principal is not None:
            user_id = run_context.platform_user_id
        else:
            user_id = getattr(self._param, "user_id", "")
            if user_id and re.match(r"^{.*}$", user_id):
                user_id = self._canvas.get_variable_value(user_id)

        # The API binds artifact_session_id after authorizing the conversation.
        # Standalone canvases only have an execution ID. Do not take either
        # identifier from the workflow inputs or component parameters.
        session_id = getattr(self._canvas, "artifact_session_id", None) or self._canvas.task_id
        message_dict = {"user_id": user_id or "", "agent_id": self._canvas._id, "session_id": session_id, "user_input": self._canvas.get_sys_query(), "agent_response": content}
        structured_memory = getattr(self._param, "structured_memory", False)
        if type(structured_memory) is not bool:
            self.set_output("memory_error", "invalid_structured_memory")
            return False, "invalid_structured_memory"
        if structured_memory:
            from agent.component.message_memory import operation_metadata, source_operation_id
            from api.db.joint_services.memory_write_runtime import queue_messages
            from memory.revisions.domain import RevisionValidationError

            operations: list[dict[str, Any]] = []
            try:
                operation_id = source_operation_id(self)
                async with async_db_connection() as db:
                    saved = await queue_messages(
                        db,
                        self._param.memory_ids,
                        message_dict,
                        run_context=run_context,
                        operation_id=operation_id,
                        operation_results=operations,
                        structured_memory=True,
                        is_canceled=self.is_canceled,
                    )
            except (PermissionError, RevisionValidationError) as error:
                saved = (False, error.code if isinstance(error, RevisionValidationError) else "memory_write_not_available")
            finally:
                self.set_output("memory_operations", operation_metadata(operations))
            if not saved[0]:
                self.set_output("memory_error", saved[1])
            return saved
        async with async_db_connection() as db:
            if run_context is None:
                saved = await queue_save_to_memory_task(db, self._param.memory_ids, message_dict)
            else:
                saved = await queue_save_to_memory_task(db, self._param.memory_ids, message_dict, run_context=run_context)
        if not saved[0]:
            self.set_output("memory_error", saved[1])
        return saved
