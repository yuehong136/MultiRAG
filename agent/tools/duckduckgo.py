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
import os
import time
from abc import ABC
from typing import Any

from duckduckgo_search import DDGS

from agent.tools.base import ToolBase, ToolMeta, ToolParamBase
from common.connection_utils import timeout


class DuckDuckGoParam(ToolParamBase):
    """
    Define the DuckDuckGo component parameters.
    """

    def __init__(self) -> None:
        self.meta: ToolMeta = {
            "name": "duckduckgo_search",
            "description": "DuckDuckGo is a search engine focused on privacy. It offers search capabilities for web pages, images, and provides translation services. DuckDuckGo also features a private AI chat interface, providing users with an AI assistant that prioritizes data protection.",
            "parameters": {
                "query": {
                    "type": "string",
                    "description": "The search keywords to execute with DuckDuckGo. The keywords should be the most important words/terms(includes synonyms) from the original request.",
                    "default": "{sys.query}",
                    "required": True,
                },
                "channel": {
                    "type": "string",
                    "description": "default:general. The category of the search. `news` is useful for retrieving real-time updates, particularly about politics, sports, and major current events covered by mainstream media sources. `general` is for broader, more general-purpose searches that may include a wide range of sources.",
                    "enum": ["general", "news"],
                    "default": "general",
                    "required": False,
                },
            },
        }
        super().__init__()
        self.top_n = 10
        self.channel = "general"

    def check(self) -> None:
        self.check_positive_integer(self.top_n, "Top N")
        self.check_valid_value(self.channel, "Web Search or News", ["text", "general", "news"])

    def get_input_form(self) -> dict[str, dict]:
        return {"query": {"name": "Query", "type": "line"}, "channel": {"name": "Channel", "type": "options", "value": "general", "options": ["general", "news"]}}


class DuckDuckGo(ToolBase, ABC):
    component_name = "DuckDuckGo"

    @timeout(int(os.environ.get("COMPONENT_EXEC_TIMEOUT", 12)))
    def _invoke(self, **kwargs: Any) -> str | None:
        if self.check_if_canceled("DuckDuckGo processing"):
            return

        self.set_output("json", [])
        self.set_output("formalized_content", "")
        query = str(kwargs.get("query") or "").strip()
        if not query:
            return ""
        channel = str(kwargs.get("channel") or self._param.channel).strip().lower()
        limit = kwargs.get("top_n", self._param.top_n)
        self._param.check_positive_integer(limit, "Top N")
        for attempt in range(self._param.max_retries + 1):
            if self.check_if_canceled("DuckDuckGo processing"):
                return
            try:
                with DDGS() as ddgs:
                    if self.check_if_canceled("DuckDuckGo processing"):
                        return
                    search = ddgs.news if channel == "news" else ddgs.text
                    results = search(query, max_results=limit)
                    if self.check_if_canceled("DuckDuckGo processing"):
                        return
                    self._retrieve_chunks(results, get_title=lambda r: r["title"], get_url=lambda r: r.get("href", r.get("url")), get_content=lambda r: r["body"])
                    self.set_output("json", results)
                    return self.output("formalized_content")
            except Exception:
                if self.check_if_canceled("DuckDuckGo processing"):
                    return
                if attempt < self._param.max_retries:
                    time.sleep(self._param.delay_after_error)
                else:
                    raise
        raise RuntimeError("DuckDuckGo search failed")

    def thoughts(self) -> str:
        return """
Keywords: {}
Looking for the most relevant articles.
                """.format(self.get_input().get("query", "-_-!"))
