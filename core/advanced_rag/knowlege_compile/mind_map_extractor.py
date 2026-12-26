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
import logging
import re
from collections.abc import Mapping
from contextlib import aclosing, nullcontext
from dataclasses import dataclass
from functools import reduce
from typing import Any

import markdown_to_json

from common.token_utils import num_tokens_from_string
from core.graphrag.general.extractor import Extractor
from core.graphrag.general.mind_map_prompt import MIND_MAP_EXTRACTION_PROMPT
from core.graphrag.llm_protocol import GraphRAGCompletionLLM
from core.graphrag.utils import ErrorHandlerFn, chat_limiter, perform_variable_replacements
from core.prompts.generator import message_fit_in


def _visible_markdown(raw: str) -> str:
    # Split after collecting the stream, so a tag may span several deltas.
    visible: list[str] = []
    depth = 0
    for part in re.split(r"(</?think>)", raw, flags=re.IGNORECASE):
        if part.lower() == "<think>":
            depth += 1
        elif part.lower() == "</think>":
            depth = max(0, depth - 1)
        elif not depth:
            visible.append(part)
    return "\n".join(line for line in "".join(visible).splitlines() if not line.lstrip().startswith("```")).strip()


@dataclass
class MindMapResult:
    """Unipartite Mind Graph result class definition."""

    output: dict


class MindMapExtractor(Extractor):
    _input_text_key: str
    _mind_map_prompt: str
    _on_error: ErrorHandlerFn

    def __init__(
        self,
        llm_invoker: GraphRAGCompletionLLM,
        prompt: str | None = None,
        input_text_key: str | None = None,
        on_error: ErrorHandlerFn | None = None,
    ):
        """Init method definition."""
        # TODO: streamline construction
        self._llm = llm_invoker
        self._input_text_key = input_text_key or "input_text"
        self._mind_map_prompt = prompt or MIND_MAP_EXTRACTION_PROMPT
        self._on_error = on_error or (lambda _e, _s, _d: None)

    def _key(self, k: str) -> str:
        return re.sub(r"\*+", "", k)

    def _be_children(
        self,
        obj: Mapping[str, Any] | list[Any] | str,
        keyset: set[str],
    ) -> list[dict[str, Any]]:
        if isinstance(obj, str):
            obj = [obj]
        arr: list[dict[str, Any]] = []
        if isinstance(obj, list):
            for item in obj:
                if isinstance(item, list):
                    # markdown_to_json emits child lists after the parent label.
                    target = arr[-1]["children"] if arr else arr
                    target.extend(self._be_children(item, keyset))
                elif isinstance(item, str) and (label := self._key(item)):
                    keyset.add(label)
                    arr.append({"id": label, "children": []})
            return arr
        for k, v in obj.items():
            k = self._key(k)
            if k and k not in keyset:
                keyset.add(k)
                arr.append({"id": k, "children": self._be_children(v, keyset)})
        return arr

    async def __call__(self, sections: list[str], prompt_variables: dict[str, Any] | None = None) -> MindMapResult:
        """Call method definition."""
        if prompt_variables is None:
            prompt_variables = {}

        res = []
        token_count = max(self._llm.max_length * 0.8, self._llm.max_length - 512)
        texts = []
        cnt = 0
        tasks = []
        for i in range(len(sections)):
            section_cnt = num_tokens_from_string(sections[i])
            if cnt + section_cnt >= token_count and texts:
                tasks.append(asyncio.create_task(self._process_document("\n".join(texts), prompt_variables, res)))
                texts = []
                cnt = 0

            texts.append(sections[i])
            cnt += section_cnt
        if texts:
            tasks.append(asyncio.create_task(self._process_document("\n".join(texts), prompt_variables, res)))
        try:
            async with asyncio.timeout(10 * 60):
                await asyncio.gather(*tasks)
        except (Exception, asyncio.CancelledError) as error:
            logging.debug("Mind map generation stopped (%s)", type(error).__name__)
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        if not res:
            return MindMapResult(output={"id": "root", "children": []})
        merge_json = reduce(self._merge, res)
        if len(merge_json) > 1:
            keyset = {self._key(k) for k in merge_json}
            merge_json = {"id": "root", "children": [{"id": self._key(k), "children": self._be_children(v, keyset)} for k, v in merge_json.items() if self._key(k)]}
        else:
            k = self._key(next(iter(merge_json.keys())))
            merge_json = {"id": k, "children": self._be_children(next(iter(merge_json.items()))[1], {k})}

        return MindMapResult(output=merge_json)

    def _merge(self, d1, d2):
        for k in d1:
            if k in d2:
                if isinstance(d1[k], dict) and isinstance(d2[k], dict):
                    self._merge(d1[k], d2[k])
                elif isinstance(d1[k], list) and isinstance(d2[k], list):
                    d2[k].extend(d1[k])
                else:
                    d2[k] = d1[k]
            else:
                d2[k] = d1[k]

        return d2

    def _todict(self, layer: Mapping[str, Any] | list[Any] | str) -> dict[str, Any] | list[Any] | str:
        if isinstance(layer, Mapping):
            return {key: self._todict(value) for key, value in layer.items()}
        if isinstance(layer, list):
            return [self._todict(value) for value in layer]
        return layer

    async def _process_document(
        self,
        text: str,
        prompt_variables: dict[str, str],
        out_res: list[dict[str, Any]],
    ) -> None:
        variables = {
            **prompt_variables,
            self._input_text_key: text,
        }
        text = perform_variable_replacements(self._mind_map_prompt, variables=variables)
        history = [{"role": "user", "content": "Output:"}]
        stream_chat = getattr(self._llm, "async_chat_streamly_delta", None)
        async with chat_limiter:
            if callable(stream_chat):
                _, fitted = message_fit_in([{"role": "system", "content": text}], int(self._llm.max_length * 0.92))
                stream = stream_chat(fitted[0]["content"], history, {})
                async with aclosing(stream) if hasattr(stream, "aclose") else nullcontext():
                    response = "".join([delta async for delta in stream])
            else:
                # GraphRAGCompletionLLM also permits completion-only callers.
                response = await self._async_chat(text, history, {})
        if "**ERROR**" in response:
            raise RuntimeError("Mind map generation failed")
        visible = _visible_markdown(response)
        if visible:
            tree = self._todict(markdown_to_json.dictify(visible))
            if isinstance(tree, dict) and tree:
                out_res.append(tree)
