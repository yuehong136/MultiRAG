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

import requests

from agent.tools.base import ToolBase, ToolMeta, ToolParamBase
from common.connection_utils import timeout

BGPT_SEARCH_URL = "https://bgpt.pro/api/mcp-search"


class BGPTParam(ToolParamBase):
    """Define the BGPT component parameters."""

    def __init__(self) -> None:
        self.meta: ToolMeta = {
            "name": "bgpt_search",
            "description": (
                "BGPT searches scientific papers and returns structured evidence extracted from full-text studies: "
                "methods, sample sizes, results, limitations, conflicts of interest, data/code availability, "
                "study blind spots, quality scores, and falsification prompts. "
                "Useful when the agent must judge a scientific claim, not just find abstracts."
            ),
            "parameters": {
                "query": {
                    "type": "string",
                    "description": ("Natural-language scientific search query. Use the most important terms from the user's request."),
                    "default": "{sys.query}",
                    "required": True,
                }
            },
        }
        super().__init__()
        self.top_n = 10
        self.api_key = ""
        self.days_back = None

    def check(self) -> None:
        for name in ("top_n", "days_back"):
            value = getattr(self, name)
            if name == "days_back" and value in (None, ""):
                self.days_back = None
                continue
            if isinstance(value, str) and value.strip().isdecimal():
                value = int(value)
            if type(value) is not int or value <= 0:
                raise ValueError(f"{name} must be a positive integer")
            setattr(self, name, value)

    def get_input_form(self) -> dict[str, dict]:
        return {"query": {"name": "Query", "type": "line"}}


class BGPT(ToolBase, ABC):
    component_name = "BGPT"

    @timeout(int(os.environ.get("COMPONENT_EXEC_TIMEOUT", 30)))
    def _invoke(self, **kwargs: Any) -> str | None:
        if self.check_if_canceled("BGPT processing"):
            return

        self.set_output("json", [])
        self.set_output("formalized_content", "")
        query = kwargs.get("query")
        if not query or not isinstance(query, str) or not query.strip():
            return ""

        payload = {"query": query.strip(), "num_results": self._param.top_n}
        key = kwargs.get("api_key") or self._param.api_key
        if key:
            payload["api_key"] = key
        if self._param.days_back:
            payload["days_back"] = self._param.days_back

        for attempt in range(self._param.max_retries + 1):
            if self.check_if_canceled("BGPT processing"):
                return

            try:
                response = requests.post(BGPT_SEARCH_URL, json=payload, timeout=25, allow_redirects=False)
                response.raise_for_status()
                if response.status_code != 200:
                    raise ValueError("Unexpected BGPT response")
                data = response.json()

                if not data or not isinstance(data, dict):
                    raise ValueError("Invalid response from BGPT")

                results = data.get("results")
                if not isinstance(results, list) or not all(isinstance(row, dict) for row in results):
                    raise ValueError("Invalid results format from BGPT")

                if self.check_if_canceled("BGPT processing"):
                    return

                results = results[: self._param.top_n]
                self._retrieve_chunks(
                    results,
                    get_title=lambda paper: paper.get("title") or "Untitled",
                    get_url=lambda paper: paper.get("url") or paper.get("doi") or "",
                    get_content=lambda paper: self._format_bgpt_paper(paper),
                )
                self.set_output("json", results)
                return self.output("formalized_content")

            except (requests.RequestException, ValueError) as exc:
                if self.check_if_canceled("BGPT processing"):
                    return None
                status = exc.response.status_code if isinstance(exc, requests.HTTPError) and exc.response is not None else None
                if attempt == self._param.max_retries or (status is not None and 400 <= status < 500 and status != 429):
                    # ToolBase reports failures to the builder, without echoing credentials or response bodies.
                    raise RuntimeError(f"BGPT request failed (HTTP {status})" if status else "BGPT request failed") from None
                time.sleep(self._param.delay_after_error)
        raise RuntimeError("BGPT request failed")

    def _format_bgpt_paper(self, paper: dict[str, Any]) -> str:
        def field(*names: str) -> str:
            for name in names:
                value = paper.get(name)
                if value is None:
                    continue
                if isinstance(value, (dict, list)):
                    value = str(value)
                text = str(value).strip()
                if text:
                    return text
            return "-"

        lines = [
            f"Title: {field('title')}",
            f"Authors: {field('authors')}",
            f"Journal: {field('journal')}",
            f"Year: {field('year')}",
            f"DOI: {field('doi')}",
            f"Abstract: {field('abstract')}",
            f"Methods: {field('methods_and_experimental_techniques', 'methods')}",
            f"Sample size / population: {field('sample_size_and_population_characteristics', 'sample_size_and_population')}",
            f"Results: {field('results_and_conclusions', 'results')}",
            f"Limitations: {field('paper_limitations_and_biases', 'limitations')}",
            f"Conflicts of interest: {field('conflict_of_interest_statements', 'conflict_of_interest')}",
            f"Data availability: {field('data_availability_statements', 'data_availability')}",
            f"Blind spots: {field('study_blindspots')}",
            f"How to falsify: {field('how_to_falsify')}",
        ]
        return "\n".join(lines)

    def thoughts(self) -> str:
        return "Searching BGPT for structured scientific evidence on `{}`.".format(self.get_input().get("query", "-_-!"))
