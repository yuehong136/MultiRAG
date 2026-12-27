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
import logging
import os
import time
from abc import ABC
from typing import Any
from urllib.parse import urlsplit

import requests

from agent.tools.base import ToolBase, ToolMeta, ToolParamBase
from common.connection_utils import timeout


def _base_url() -> str:
    """Resolve the Keenable API base URL from ``KEENABLE_API_URL`` (HTTPS enforced)."""
    base = (os.environ.get("KEENABLE_API_URL") or "https://api.keenable.ai").rstrip("/")
    parsed = urlsplit(base)
    if parsed.hostname and parsed.username is None and parsed.password is None and not parsed.query and not parsed.fragment:
        if parsed.scheme == "https":
            return base
        # Permit plain http only against a loopback host (local dev).
        if parsed.scheme == "http" and parsed.hostname in {"localhost", "127.0.0.1", "::1"}:
            return base
    raise ValueError("KEENABLE_API_URL must use HTTPS with a host or loopback HTTP")


def _request(method: str, public_path: str, keyed_path: str, api_key: str, *, params: dict[str, Any] | None = None, json: dict[str, Any] | None = None, timeout_s: float = 30) -> dict[str, Any]:
    """Call the keyed endpoint with X-API-Key when a key is set, else the keyless public one."""
    api_key = (api_key or "").strip()
    headers = {
        "User-Agent": "keenable-multirag",
        # Attribution header the Keenable backend segments traffic by.
        "X-Keenable-Title": "MultiRAG",
    }
    if api_key:
        path = keyed_path
        headers["X-API-Key"] = api_key
    else:
        path = public_path
    resp = requests.request(method, f"{_base_url()}{path}", headers=headers, params=params, json=json, timeout=timeout_s, allow_redirects=False)
    resp.raise_for_status()
    if not 200 <= resp.status_code < 300:
        raise ValueError("Unexpected search redirect")
    data = resp.json()
    if not isinstance(data, dict) or not isinstance(data.get("results"), list) or not all(isinstance(item, dict) for item in data["results"]):
        raise ValueError("Invalid search response")
    return data


def _result_content(result: dict[str, Any]) -> str:
    """Pull a result's text out of the Keenable response.

    Keenable returns both ``snippet`` and ``description``: ``snippet`` carries
    the page text and ``description`` is frequently empty, so prefer whichever
    has content. The chunks built from this feed retrieval, so the text is kept
    whole; only the newlines it arrives with are normalized.
    """
    snippet = str(result.get("snippet") or "").strip()
    return " ".join(str(snippet or result.get("description") or "").split())


class KeenableSearchParam(ToolParamBase):
    """
    Define the Keenable search component parameters.
    """

    def __init__(self) -> None:
        self.meta: ToolMeta = {
            "name": "keenable_search",
            "description": """
Keenable is a web search API built for AI agents. It returns fresh, relevant web
results for a query and works without an API key by default (keyless free tier).
When searching:
   - Use a focused query of the most important terms (and synonyms).
   - Optionally restrict to a single site/domain.
             """,
            "parameters": {
                "query": {
                    "type": "string",
                    "description": "The search keywords to execute with Keenable. The keywords should be the most important words/terms(includes synonyms) from the original request.",
                    "default": "{sys.query}",
                    "required": True,
                },
                "site": {
                    "type": "string",
                    "description": "default:''. Restrict results to a single domain, e.g. 'techcrunch.com'.",
                    "default": "",
                    "required": False,
                },
            },
        }
        super().__init__()
        # A key is optional: blank uses the keyless public endpoint (free tier);
        # setting one lifts rate limits and enables the 'realtime' mode.
        self.api_key = ""
        self.use_server_key = False
        # "pro" (default, deeper) or "realtime" (low latency; requires a key).
        self.mode = "pro"
        self.top_n = 10

    def search_key(self) -> str:
        # Resolve only at execution time. Do not add server credentials to
        # serialized parameters, task events, or the model's argument schema.
        return ((os.environ.get("KEENABLE_API_KEY") if self.use_server_key else self.api_key) or "").strip()

    def check(self) -> None:
        self.check_valid_value(self.mode, "Keenable search mode should be in 'pro/realtime'", ["pro", "realtime"])
        self.check_positive_integer(self.top_n, "Top N")
        # 'realtime' is not available on the keyless public endpoint, so reject
        # the invalid combination at config time instead of failing at runtime.
        if not isinstance(self.use_server_key, bool) or not isinstance(self.api_key, str):
            raise ValueError("Invalid Keenable credential settings")
        if self.use_server_key and not self.search_key():
            raise ValueError("Keenable server API key is not configured")
        if self.mode == "realtime" and not self.search_key():
            raise ValueError("Keenable 'realtime' mode requires an API key")

    def get_input_form(self) -> dict[str, dict[str, str]]:
        return {
            "query": {
                "name": "Query",
                "type": "line",
            },
            "site": {
                "name": "Site",
                "type": "line",
            },
        }


class KeenableSearch(ToolBase, ABC):
    component_name = "KeenableSearch"

    @timeout(int(os.environ.get("COMPONENT_EXEC_TIMEOUT", 12)))
    def _invoke(self, **kwargs: Any) -> str | None:
        self.set_output("formalized_content", "")
        self.set_output("json", [])
        self._param.outputs.pop("_ERROR", None)
        if self.check_if_canceled("KeenableSearch processing"):
            return None
        query = kwargs.get("query")
        if not isinstance(query, str) or not query.strip():
            return ""

        payload = {"query": query.strip(), "mode": self._param.mode}
        site = self._param.site
        if site:
            variables = self.get_input_elements_from_text(site)
            site = self.string_format(site, {key: item["value"] for key, item in variables.items()})
        else:
            site = kwargs.get("site")
        if isinstance(site, str) and site.strip():
            payload["site"] = site.strip()

        key = self._param.search_key()
        if (self._param.use_server_key or self._param.mode == "realtime") and not key:
            self.set_output("_ERROR", "Keenable API key is not configured")
            return self.error()
        deadline = time.monotonic() + int(os.environ.get("COMPONENT_EXEC_TIMEOUT", 12))
        error = "Keenable request timed out"
        for attempt in range(self._param.max_retries + 1):
            if self.check_if_canceled("KeenableSearch processing"):
                return None
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                data = _request("POST", "/v1/search/public", "/v1/search", key, json=payload, timeout_s=min(30, remaining))
            except ValueError:
                error = "Invalid Keenable configuration or response"
                break
            except requests.RequestException as exc:
                if self.check_if_canceled("KeenableSearch processing"):
                    return None
                status = exc.response.status_code if exc.response is not None else None
                if isinstance(exc, requests.Timeout):
                    error = "Keenable request timed out"
                else:
                    error = f"Keenable request failed (HTTP {status})" if status else "Keenable request failed"
                if attempt >= self._param.max_retries or (status and status < 500 and status not in (408, 429)):
                    break
                time.sleep(min(self._param.delay_after_error, max(0.0, deadline - time.monotonic())))
                continue

            if self.check_if_canceled("KeenableSearch processing"):
                return None
            if time.monotonic() >= deadline:
                break
            results = data["results"][: self._param.top_n]
            self._retrieve_chunks(
                results,
                get_title=lambda r: r.get("title"),
                get_url=lambda r: r.get("url"),
                get_content=_result_content,
            )
            self.set_output("json", results)
            logging.info("KeenableSearch returned %d results", len(results))
            return self.output("formalized_content")
        if self.check_if_canceled("KeenableSearch processing"):
            return None
        logging.warning("%s", error)
        self.set_output("_ERROR", error)
        return error

    def thoughts(self) -> str:
        return "Searching the web with Keenable."
