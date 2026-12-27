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

from typing import Any

from core.flow.base import ProcessBase
from core.flow.chunker.title_chunker.group_chunker import GroupTitleChunker
from core.flow.chunker.title_chunker.hierarchy_chunker import HierarchyTitleChunker
from core.flow.chunker.title_chunker.schema import TitleChunkerFromUpstream


class TitleChunker(ProcessBase):
    component_name = "TitleChunker"

    async def invoke(self, **kwargs: Any) -> dict[str, Any]:
        # Normalize old canvas inputs before ProcessBase forwards them to the
        # next node. A declared format, including an empty list, always wins.
        if kwargs.get("output_format") is None:
            if "content" in kwargs:
                content = kwargs.pop("content")
                if kwargs.get("text") is None:
                    kwargs["text"] = content
            for key in ("chunks", "json", "text", "markdown", "html"):
                if kwargs.get(key) is not None:
                    kwargs["output_format"] = key
                    break
        return await super().invoke(**kwargs)

    async def _invoke(self, **kwargs: Any) -> None:
        try:
            from_upstream = TitleChunkerFromUpstream.model_validate(kwargs)
        except Exception as e:
            self.set_output("_ERROR", f"Input error: {e!s}")
            return

        if self._param.method == "hierarchy":
            await HierarchyTitleChunker(self, from_upstream).invoke()
            return

        if self._param.method == "group":
            await GroupTitleChunker(self, from_upstream).invoke()
            return

        self.set_output("_ERROR", f"Unsupported TitleChunker method: {self._param.method}")
