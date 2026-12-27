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
from common.exceptions import ToolError
from common.http_client import DEFAULT_TIMEOUT


class GitHubParam(ToolParamBase):
    """
    Define the GitHub component parameters.
    """

    def __init__(self) -> None:
        self.meta: ToolMeta = {
            "name": "github_search",
            "description": """GitHub repository search is a feature that enables users to find specific repositories on the GitHub platform. This search functionality allows users to locate projects, codebases, and other content hosted on GitHub based on various criteria.""",
            "parameters": {
                "query": {
                    "type": "string",
                    "description": "The search keywords to execute with GitHub. The keywords should be the most important words/terms(includes synonyms) from the original request.",
                    "default": "{sys.query}",
                    "required": True,
                }
            },
        }
        super().__init__()
        self.top_n = 10

    def check(self) -> None:
        self.check_positive_integer(self.top_n, "Top N")
        if self.top_n > 100:
            raise ValueError("GitHub Top N cannot exceed 100")

    def get_input_form(self) -> dict[str, dict]:
        return {"query": {"name": "Query", "type": "line"}}


class GitHub(ToolBase, ABC):
    component_name = "GitHub"

    @timeout(int(os.environ.get("COMPONENT_EXEC_TIMEOUT", 12)))
    def _invoke(self, **kwargs: Any) -> str | None:
        self._param.outputs.pop("_ERROR", None)
        self.set_output("formalized_content", "")
        self.set_output("json", [])
        if self.check_if_canceled("GitHub processing"):
            return
        query = kwargs.get("query")
        if not isinstance(query, str) or not query.strip():
            return ""
        for attempt in range(self._param.max_retries + 1):
            if self.check_if_canceled("GitHub processing"):
                return

            try:
                params = {"q": query.strip(), "sort": "stars", "order": "desc", "per_page": self._param.top_n}
                headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
                with requests.get("https://api.github.com/search/repositories", params=params, headers=headers, timeout=DEFAULT_TIMEOUT, allow_redirects=False) as response:
                    data = response.json()
                if self.check_if_canceled("GitHub processing"):
                    return
                if response.status_code != 200 or not isinstance(data, dict) or not isinstance(data.get("items"), list):
                    # GitHub may echo the caller's IP, search text or credentials.
                    # Only expose known public diagnostics to a node or model.
                    message = data.get("message") if isinstance(data, dict) else None
                    detail = "Invalid GitHub search results"
                    if response.status_code == 429 or (isinstance(message, str) and message.startswith("API rate limit exceeded")):
                        detail = "API rate limit exceeded"
                    elif response.status_code == 422 or message in ("Validation Failed", "Invalid query"):
                        detail = "Validation Failed" if message != "Invalid query" else message
                    elif response.status_code != 200:
                        detail = f"GitHub search returned HTTP {response.status_code}"
                    raise ToolError(detail, code="github_search_failed")
                items = data["items"][: self._param.top_n]
                if not all(isinstance(item, dict) and isinstance(item.get("name"), str) and isinstance(item.get("html_url"), str) and "description" in item and "watchers" in item for item in items):
                    raise ToolError("Invalid GitHub repository", code="github_search_failed")
                self._retrieve_chunks(items, get_title=lambda r: r["name"], get_url=lambda r: r["html_url"], get_content=lambda r: str(r["description"]) + "\n stars:" + str(r["watchers"]))
                self.set_output("json", items)
                return self.output("formalized_content")
            except (ToolError, requests.RequestException, ValueError) as error:
                if self.check_if_canceled("GitHub processing"):
                    return
                if attempt == self._param.max_retries:
                    if isinstance(error, ToolError):
                        raise
                    raise ToolError("GitHub search failed", code="github_search_failed") from None
                time.sleep(self._param.delay_after_error)

        raise RuntimeError("Search retries exhausted")

    def thoughts(self) -> str:
        return "Scanning GitHub repos related to `{}`.".format(self.get_input().get("query", "-_-!"))
