#
#  Copyright 2026 The InfiniFlow Authors. All Rights Reserved.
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
import os
import re
from typing import Any

import httpx

from agent.tools.base import ToolBase, ToolMeta, ToolParamBase
from common.exceptions import ToolError

QUERIT_SEARCH_URL = "https://api.querit.ai/v1/search"
QUERIT_MAX_ATTEMPTS = 3
QUERIT_RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}
TIME_RANGE_PATTERN = re.compile(r"^([dwmy][1-9][0-9]*|\d{4}-\d{2}-\d{2}to\d{4}-\d{2}-\d{2})$")
_BODY_LIMIT = 8 << 20
_FILTERS = ("site_include", "site_exclude", "country_include", "language_include")
_FIELDS = ("count", "chunks_per_doc", "time_range", *_FILTERS)


class QueritSearchParam(ToolParamBase):
    def __init__(self) -> None:
        self.meta: ToolMeta = {
            "name": "querit_search",
            "displayName": "Querit Search",
            "displayDescription": "Search the web with Querit.",
            "description": "Search the live web with Querit and return the complete Querit API response.",
            "parameters": {
                "query": {
                    "type": "string",
                    "description": "The search query to execute with Querit.",
                    "default": "{sys.query}",
                    "required": True,
                },
                "count": {
                    "type": "integer",
                    "description": "The maximum number of results to return. Defaults to 10.",
                    "default": 10,
                    "required": False,
                },
                "chunks_per_doc": {
                    "type": "integer",
                    "description": "The number of summary chunks per document. Supports values from 1 to 3.",
                    "default": 3,
                    "required": False,
                },
                "site_include": {
                    "type": "array",
                    "description": "Sites that search results must include.",
                    "default": [],
                    "items": {"type": "string"},
                    "required": False,
                },
                "site_exclude": {
                    "type": "array",
                    "description": "Sites that search results must exclude.",
                    "default": [],
                    "items": {"type": "string"},
                    "required": False,
                },
                "time_range": {
                    "type": "string",
                    "description": "A Querit time range such as d7, w1, m3, y1, or YYYY-MM-DDtoYYYY-MM-DD.",
                    "default": "",
                    "required": False,
                },
                "country_include": {
                    "type": "array",
                    "description": "Return results associated with the specified countries.",
                    "default": [],
                    "items": {"type": "string"},
                    "required": False,
                },
                "language_include": {
                    "type": "array",
                    "description": "Languages that search results must include.",
                    "default": [],
                    "items": {"type": "string"},
                    "required": False,
                },
            },
        }
        super().__init__()
        self.api_key = ""

    def check(self) -> None:
        if not isinstance(self.api_key, str):
            raise ValueError("Querit API key must be a string.")
        _validate_search_inputs(**{name: getattr(self, name) for name in _FIELDS})

    def get_input_form(self) -> dict[str, dict[str, str]]:
        return {k: {"name": k.replace("_", " ").capitalize(), "type": "line"} for k in self.meta["parameters"]}


class QueritSearch(ToolBase):
    component_name = "QueritSearch"

    def trace_arguments(self, arguments: dict[str, Any]) -> dict[str, Any]:
        # A model may supply fields outside its schema, including api_key.
        return {key: arguments[key] for key in ("query", *_FIELDS) if key in arguments}

    def _invoke(self, **kwargs: Any) -> str | None:
        return asyncio.run(self._invoke_async(**kwargs))

    async def _invoke_async(self, **kwargs: Any) -> str | None:
        self._param.outputs.pop("_ERROR", None)
        self.set_output("formalized_content", "")
        self.set_output("json", {})
        if self.check_if_canceled("QueritSearch"):
            return None
        query = kwargs.get("query")
        if not isinstance(query, str):
            raise ToolError("Querit query must be a string.")
        if not query.strip():
            return ""
        api_key = self._param.api_key.strip() or os.getenv("QUERIT_API_KEY", "").strip()
        if not api_key or not api_key.isascii() or not api_key.isprintable():
            raise ToolError("Querit API key is required. Configure api_key or set QUERIT_API_KEY.")
        values = {name: kwargs.get(name, getattr(self._param, name)) for name in _FIELDS}
        try:
            _validate_search_inputs(**values)
        except ValueError as error:
            raise ToolError(str(error)) from None
        try:
            async with asyncio.timeout(float(os.getenv("COMPONENT_EXEC_TIMEOUT", "12"))):
                response = await self._search(_build_payload(query, **values), api_key)
        except TimeoutError:
            raise ToolError("Querit search timed out.") from None
        if response is None or self.check_if_canceled("QueritSearch"):
            return None
        results = response.get("results", {})
        if not isinstance(results, dict) or not isinstance(results.get("result", []), list):
            raise ToolError("Querit results must contain a result array.")
        references = [item for item in results.get("result", []) if isinstance(item, dict)]
        if references:
            self._retrieve_chunks(
                references,
                get_title=lambda item: _querit_text(item.get("title")),
                get_url=lambda item: _querit_text(item.get("url")),
                get_content=lambda item: _querit_text(item.get("snippet")),
            )
        self.set_output("json", response)
        return self.output("formalized_content")

    @staticmethod
    def _client() -> httpx.AsyncClient:
        return httpx.AsyncClient(timeout=30, follow_redirects=False)

    async def _search(self, payload: dict[str, Any], key: str) -> dict[str, Any] | None:
        headers = {"Accept": "application/json", "Authorization": f"Bearer {key}"}
        async with self._client() as client:
            for attempt in range(QUERIT_MAX_ATTEMPTS):
                if self.check_if_canceled("QueritSearch"):
                    return None
                try:
                    async with client.stream("POST", QUERIT_SEARCH_URL, headers=headers, json=payload) as response:
                        status = response.status_code
                        if 200 <= status < 300:
                            return await _read_response(response)
                        if status not in QUERIT_RETRYABLE_STATUS_CODES or attempt + 1 == QUERIT_MAX_ATTEMPTS:
                            raise ToolError(f"Querit returned HTTP {status}.")
                except httpx.TransportError:
                    if attempt + 1 == QUERIT_MAX_ATTEMPTS:
                        raise ToolError("Querit request failed.") from None
                if self.check_if_canceled("QueritSearch"):
                    return None
                await asyncio.sleep(self._param.delay_after_error)
        raise ToolError("Querit request failed.")

    def thoughts(self) -> str:
        return "Searching Querit."


def _invalid_number(_: str) -> None:
    raise ValueError("Non-finite JSON number")


async def _read_response(response: httpx.Response) -> dict[str, Any]:
    body = bytearray()
    async for chunk in response.aiter_bytes():
        if len(body) + len(chunk) > _BODY_LIMIT:
            raise ToolError("Querit response exceeds the size limit.")
        body.extend(chunk)
    try:
        data = json.loads(body, parse_constant=_invalid_number)
    except (ValueError, RecursionError):
        raise ToolError("Querit returned invalid JSON.") from None
    if not isinstance(data, dict) or data.get("error") is not None or data.get("_ERROR") is not None:
        raise ToolError("Querit returned an invalid search response.")
    return data


def _build_payload(query: str, **values: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "query": query,
        "count": values["count"],
    }
    if values["chunks_per_doc"] is not None:
        payload["chunksPerDoc"] = values["chunks_per_doc"]

    filters: dict[str, Any] = {}
    if values["site_include"] or values["site_exclude"]:
        filters["sites"] = {}
        if values["site_include"]:
            filters["sites"]["include"] = values["site_include"]
        if values["site_exclude"]:
            filters["sites"]["exclude"] = values["site_exclude"]
    if values["time_range"]:
        filters["timeRange"] = {"date": values["time_range"]}
    if values["country_include"]:
        filters["geo"] = {"countries": {"include": values["country_include"]}}
    if values["language_include"]:
        filters["languages"] = {"include": values["language_include"]}
    if filters:
        payload["filters"] = filters
    return payload


def _validate_search_inputs(
    count: Any,
    chunks_per_doc: Any,
    time_range: Any,
    site_include: Any,
    site_exclude: Any,
    country_include: Any,
    language_include: Any,
) -> None:
    if type(count) is not int or count < 1:
        raise ValueError("Querit count must be an integer greater than or equal to 1.")
    if chunks_per_doc is not None and (type(chunks_per_doc) is not int or not 1 <= chunks_per_doc <= 3):
        raise ValueError("Querit chunks_per_doc must be an integer from 1 to 3.")
    if type(time_range) is not str:
        raise ValueError("Querit time_range must be a string.")
    if time_range and not TIME_RANGE_PATTERN.fullmatch(time_range):
        raise ValueError("Querit time_range must use dN, wN, mN, yN, or YYYY-MM-DDtoYYYY-MM-DD.")
    for name, value in (
        ("site_include", site_include),
        ("site_exclude", site_exclude),
        ("country_include", country_include),
        ("language_include", language_include),
    ):
        if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
            raise ValueError(f"Querit {name} must be an array of strings.")


def _querit_text(value: Any) -> str:
    return "" if value is None else str(value)
