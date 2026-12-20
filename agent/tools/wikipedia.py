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
import logging
import os
import time
from abc import ABC
from threading import Lock
from typing import Any

import wikipedia

from agent.tools.base import ToolBase, ToolMeta, ToolParamBase
from common.connection_utils import timeout

_language_lock = Lock()


class WikipediaParam(ToolParamBase):
    """
    Define the Wikipedia component parameters.
    """

    def __init__(self):
        self.meta: ToolMeta = {
            "name": "wikipedia_search",
            "description": """A wide range of how-to and information pages are made available in wikipedia. Since 2001, it has grown rapidly to become the world's largest reference website. From Wikipedia, the free encyclopedia.""",
            "parameters": {
                "query": {
                    "type": "string",
                    "description": "The search keyword to execute with wikipedia. The keyword MUST be a specific subject that can match the title.",
                    "default": "{sys.query}",
                    "required": True,
                }
            },
        }
        super().__init__()
        self.top_n = 10
        self.language = "en"

    def check(self):
        self.check_positive_integer(self.top_n, "Top N")
        self.check_valid_value(
            self.language,
            "Wikipedia languages",
            [
                "af",
                "pl",
                "ar",
                "ast",
                "az",
                "bg",
                "nan",
                "bn",
                "be",
                "ca",
                "cs",
                "cy",
                "da",
                "de",
                "et",
                "el",
                "en",
                "es",
                "eo",
                "eu",
                "fa",
                "fr",
                "gl",
                "ko",
                "hy",
                "hi",
                "hr",
                "id",
                "it",
                "he",
                "ka",
                "lld",
                "la",
                "lv",
                "lt",
                "hu",
                "mk",
                "arz",
                "ms",
                "min",
                "my",
                "nl",
                "ja",
                "nb",
                "nn",
                "ce",
                "uz",
                "pt",
                "kk",
                "ro",
                "ru",
                "ceb",
                "sk",
                "sl",
                "sr",
                "sh",
                "fi",
                "sv",
                "ta",
                "tt",
                "th",
                "tg",
                "azb",
                "tr",
                "uk",
                "ur",
                "vi",
                "war",
                "zh",
                "yue",
            ],
        )

    def get_input_form(self) -> dict[str, dict]:
        return {"query": {"name": "Query", "type": "line"}}


class Wikipedia(ToolBase, ABC):
    component_name = "Wikipedia"

    @timeout(int(os.environ.get("COMPONENT_EXEC_TIMEOUT", 60)))
    def _invoke(self, **kwargs: Any) -> str | None:
        if self.check_if_canceled("Wikipedia processing"):
            return

        self.set_output("json", [])
        self.set_output("formalized_content", "")
        query = str(kwargs.get("query") or "").strip()
        if not query:
            return ""

        for attempt in range(self._param.max_retries + 1):
            if self.check_if_canceled("Wikipedia processing"):
                return

            try:
                # The SDK keeps a process-wide language and lazily loads
                # summaries, so collect them before another node changes it.
                with _language_lock:
                    wikipedia.set_lang(self._param.language)
                    pages = []
                    last_error: Exception | None = None
                    for p in wikipedia.search(query, results=self._param.top_n):
                        if self.check_if_canceled("Wikipedia processing"):
                            return

                        try:
                            page = wikipedia.page(p)
                            if summary := page.summary.strip():
                                pages.append({"title": page.title, "url": page.url, "content": summary[:10000]})
                        except wikipedia.exceptions.DisambiguationError as exc:
                            logging.info("Wikipedia disambiguation for %r, options: %s", p, exc.options[:5])
                        except wikipedia.exceptions.PageError:
                            logging.info("Wikipedia page not found: %r", p)
                        except Exception as exc:
                            last_error = exc
                            logging.exception("Unexpected error fetching Wikipedia page %r", p)
                if self.check_if_canceled("Wikipedia processing"):
                    return
                # Keep partial results, but retry a failed fetch when no
                # usable page survived. A search with zero hits is valid.
                if not pages:
                    if last_error is not None:
                        raise RuntimeError("Wikipedia page retrieval failed") from last_error
                    return ""
                self._retrieve_chunks(pages, get_title=lambda r: r["title"], get_url=lambda r: r["url"], get_content=lambda r: r["content"])
                self.set_output("json", pages)
                return self.output("formalized_content")
            except Exception:
                if self.check_if_canceled("Wikipedia processing"):
                    return

                if attempt == self._param.max_retries:
                    raise
                time.sleep(self._param.delay_after_error)

        raise RuntimeError("Search retries exhausted")

    def thoughts(self) -> str:
        return """
Keywords: {}
Looking for the most relevant articles.
        """.format(self.get_input().get("query", "-_-!"))
