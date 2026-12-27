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
import json
import logging
import os
from abc import ABC
from typing import Any

from agent.component.llm import LLM, LLMParam
from common.connection_utils import timeout
from core.llm.chat import ERROR_PREFIX


class CategorizeParam(LLMParam):
    """
    Define the categorize component parameters.
    """

    def __init__(self) -> None:
        super().__init__()
        self.category_description: dict[str, dict[str, Any]] = {}
        self.default_category = ""
        self.query = "sys.query"
        self.message_history_window_size = 1
        self.update_prompt()

    def check(self) -> None:
        if type(self.message_history_window_size) is not int or self.message_history_window_size < 0:
            raise ValueError("[Categorize] Message window size must be a non-negative integer")
        self.check_empty(self.category_description, "[Categorize] Category examples")
        if self.default_category and self.default_category not in self.category_description:
            raise ValueError("[Categorize] Default category is not configured")
        for k, v in self.category_description.items():
            if not isinstance(k, str) or not k.strip():
                raise ValueError("[Categorize] Category name can not be empty!")
            if not isinstance(v, dict) or not v.get("to"):
                raise ValueError(f"[Categorize] 'To' of category {k} can not be empty!")

    def get_input_form(self) -> dict[str, dict]:
        return {"query": {"type": "line", "name": "Query"}}

    def update_prompt(self) -> None:
        lines = [
            "You are an advanced classification system that categorizes user questions into specific types. Analyze the input question and classify it into ONE of the following categories:",
            *(f"- {name}" for name in self.category_description),
            "",
            "Here's description of each category:",
        ]
        examples: list[str] = []
        for name, entry in self.category_description.items():
            if description := entry.get("description"):
                lines.extend(("------", f"Category: {name}", f"Description: {description}"))
            for example in entry.get("examples") or []:
                if isinstance(example, str) and example.strip():
                    text = example.replace("\n", "    ").strip()
                    examples.append(f"USER: {json.dumps(text, ensure_ascii=False)} -> {name}")
        lines.extend(
            (
                "",
                "---- Instructions ----",
                "- Consider both explicit mentions and implied context",
                "- Prioritize the most specific applicable category",
                "- Return only the category name without explanations",
            )
        )
        if "Other" in self.category_description:
            lines.append('- Use "Other" only when no other category fits')
        if examples:
            lines.extend(("", "---- Examples ----", *examples))
        self.sys_prompt = "\n".join(lines)

    def select_category(self, answer: str) -> str:
        label = answer.strip()
        if label.startswith("{"):
            try:
                result = json.loads(label)
            except json.JSONDecodeError:
                result = {}
            value = result.get("category_name") or result.get("category")
            label = value if isinstance(value, str) else ""
        label = label.removeprefix("Category:").removeprefix("category:").strip().strip("\"'`").strip()
        if label in self.category_description:
            return label
        for name in self.category_description:
            if label.casefold() == name.strip().casefold():
                return name
        # Older saved Python graphs use their final branch as the fallback.
        return self.default_category or next(reversed(self.category_description))


class Categorize(LLM, ABC):
    component_name = "Categorize"

    def get_input_form(self) -> dict[str, dict]:
        return self._param.get_input_form()

    def get_input_elements(self) -> dict[str, dict]:
        query_key = self._param.query or "sys.query"
        elements = self.get_input_elements_from_text(f"{{{query_key}}}")
        if not elements:
            logging.warning(f"[Categorize] input element not detected for query key: {query_key}")
        return elements

    @timeout(int(os.environ.get("COMPONENT_EXEC_TIMEOUT", 10 * 60)))
    async def _invoke_async(self, **kwargs: Any) -> None:
        if self.check_if_canceled("Categorize processing"):
            return

        self._param.check()
        query_key = self._param.query or "sys.query"
        if query_key in kwargs:
            query_value = kwargs[query_key]
        elif "query" in kwargs:
            query_value = kwargs["query"]
        else:
            query_value = self._canvas.get_variable_value(query_key)
        query = "" if query_value is None else str(query_value)
        self.set_input_value(query_key, query)
        window = self._param.message_history_window_size
        history = self._canvas.get_history(window) if window > 1 else []
        if history and history[-1]["role"] == "user":
            history = history[:-1]
        messages = history[1 - window :] + [{"role": "user", "content": query}]
        data = []
        for message in messages:
            if message["role"] not in {"user", "assistant"}:
                continue
            text = str(message["content"]).replace("\n", "").replace("\r", "")
            data.append(f"{message['role'].upper()}: {json.dumps(text, ensure_ascii=False)}")
        user_prompt = "\n---- Real Data ----\n" + " | ".join(data) + " ->\n"

        self._param.update_prompt()
        await self._prepare_chat_model()
        if self.check_if_canceled("Categorize processing"):
            return
        ans = await self.chat_mdl.async_chat(self._param.sys_prompt, [{"role": "user", "content": user_prompt}], self._param.gen_conf())
        if not isinstance(ans, str) or ans.startswith(ERROR_PREFIX):
            raise RuntimeError("Classification model request failed")
        if self.check_if_canceled("Categorize processing"):
            return
        chosen = self._param.select_category(ans)
        self.set_output("category_name", chosen)
        self.set_output("_next", list(self._param.category_description[chosen]["to"]))

    @timeout(int(os.environ.get("COMPONENT_EXEC_TIMEOUT", 10 * 60)))
    def _invoke(self, **kwargs: Any) -> None:
        return asyncio.run(self._invoke_async(**kwargs))

    def thoughts(self) -> str:
        return "Which should it falls into {}? ...".format(",".join([f"`{c}`" for c, _ in self._param.category_description.items()]))
