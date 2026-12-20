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
import itertools
import os
import time
from abc import ABC
from typing import Any

from scholarly import scholarly

from agent.tools.base import ToolBase, ToolMeta, ToolParamBase
from common.connection_utils import timeout


class GoogleScholarParam(ToolParamBase):
    """
    Define the GoogleScholar component parameters.
    """

    def __init__(self) -> None:
        self.meta: ToolMeta = {
            "name": "google_scholar_search",
            "description": """Google Scholar provides a simple way to broadly search for scholarly literature. From one place, you can search across many disciplines and sources: articles, theses, books, abstracts and court opinions, from academic publishers, professional societies, online repositories, universities and other web sites. Google Scholar helps you find relevant work across the world of scholarly research.""",
            "parameters": {
                "query": {
                    "type": "string",
                    "description": "The search keyword to execute with Google Scholar. The keywords should be the most important words/terms(includes synonyms) from the original request.",
                    "default": "{sys.query}",
                    "required": True,
                }
            },
        }
        super().__init__()
        self.top_n = 12
        self.sort_by = "relevance"
        self.year_low = None
        self.year_high = None
        self.patents = True

    def check(self) -> None:
        self.check_positive_integer(self.top_n, "Top N")
        self.check_valid_value(self.sort_by, "GoogleScholar Sort_by", ["date", "relevance"])
        self.check_boolean(self.patents, "Whether or not to include patents, defaults to True")

    def get_input_form(self) -> dict[str, dict]:
        return {"query": {"name": "Query", "type": "line"}}


class GoogleScholar(ToolBase, ABC):
    component_name = "GoogleScholar"

    @timeout(int(os.environ.get("COMPONENT_EXEC_TIMEOUT", 12)))
    def _invoke(self, **kwargs: Any) -> str | None:
        if self.check_if_canceled("GoogleScholar processing"):
            return

        self.set_output("json", [])
        self.set_output("formalized_content", "")
        query = str(kwargs.get("query") or "").strip()
        if not query:
            return ""
        limit = kwargs.get("top_n", self._param.top_n)
        options = {key: kwargs.get(key, getattr(self._param, key)) for key in ("patents", "year_low", "year_high", "sort_by")}
        self._param.check_positive_integer(limit, "Top N")
        self._param.check_boolean(options["patents"], "Include patents")
        self._param.check_valid_value(options["sort_by"], "Sort order", ["date", "relevance"])
        for year in ("year_low", "year_high"):
            if options[year] is not None:
                self._param.check_positive_integer(options[year], year)
        for attempt in range(self._param.max_retries + 1):
            if self.check_if_canceled("GoogleScholar processing"):
                return
            try:
                scholar_client = scholarly.search_pubs(query, **options)
                if self.check_if_canceled("GoogleScholar processing"):
                    return
                results = list(itertools.islice(scholar_client, limit))
                if self.check_if_canceled("GoogleScholar processing"):
                    return
                self._retrieve_chunks(
                    results,
                    get_title=lambda r: r["bib"]["title"],
                    get_url=lambda r: r.get("pub_url", ""),
                    get_content=lambda r: "\n author: " + ",".join(r["bib"].get("author", [])) + "\n Abstract: " + r["bib"].get("abstract", "no abstract"),
                )
                self.set_output("json", results)
                return self.output("formalized_content")
            except Exception:
                if self.check_if_canceled("GoogleScholar processing"):
                    return
                if attempt < self._param.max_retries:
                    time.sleep(self._param.delay_after_error)
                else:
                    raise
        raise RuntimeError("Google Scholar search failed")

    def thoughts(self) -> str:
        return "Looking for scholarly papers on `{}`,” prioritising reputable sources.".format(self.get_input().get("query", "-_-!"))
