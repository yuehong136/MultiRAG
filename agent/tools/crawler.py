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
import os
import socket
from abc import ABC
from typing import Any

from bs4 import BeautifulSoup
from crawl4ai import AsyncWebCrawler, BrowserConfig, CacheMode, CrawlerRunConfig

from agent.tools.base import ToolBase, ToolMeta, ToolParamBase
from common.connection_utils import timeout
from common.safe_crawl import SafeCrawlNetwork
from common.ssrf_guard import assert_url_is_safe


class CrawlerParam(ToolParamBase):
    """
    Define the Crawler component parameters.
    """

    def __init__(self) -> None:
        self.meta: ToolMeta = {
            "name": "web_crawler",
            "description": "Read a public web page as HTML, Markdown or main text.",
            "parameters": {"query": {"type": "string", "description": "Absolute HTTP or HTTPS URL.", "default": "{sys.query}", "required": True}},
        }
        super().__init__()
        self.proxy = None
        self.extract_type = "markdown"

    def check(self) -> None:
        self.check_valid_value(self.extract_type, "Type of content from the crawler", ["html", "markdown", "content"])
        if self.proxy:
            raise ValueError("Crawler uses the guarded browser relay and cannot accept a custom proxy.")

    def get_input_form(self) -> dict[str, dict[str, str]]:
        return {"query": {"name": "URL", "type": "line"}}


class Crawler(ToolBase, ABC):
    component_name = "Crawler"

    @timeout(int(os.environ.get("COMPONENT_EXEC_TIMEOUT", 600)), attempts=1)
    async def _invoke_async(self, **kwargs: Any) -> str | None:
        if self.check_if_canceled("Crawler processing"):
            return None
        url = kwargs.get("query") or kwargs.get("url")
        if not url:
            self.set_output("formalized_content", "")
            return ""
        try:
            result = await self.get_web(url) or ""
            if self.check_if_canceled("Crawler processing"):
                return None
            self.set_output("formalized_content", result)
            return result
        except ValueError:
            message = "URL not valid"
        except Exception as exc:
            logging.warning("Crawler failed (%s)", type(exc).__name__)
            message = "Unable to crawl the requested page."
        if self.check_if_canceled("Crawler processing"):
            return None
        self.set_output("_ERROR", message)
        return message

    async def get_web(self, url: str) -> str | None:
        if self.check_if_canceled("Crawler async operation"):
            return None
        host, ip = await asyncio.to_thread(assert_url_is_safe, url)
        network = SafeCrawlNetwork({host: ip})
        # Chromium resolves independently of the Python process. Only the
        # guarded relay may access the network, including redirected resources.
        with socket.socket() as denied_proxy:
            denied_proxy.bind(("127.0.0.1", 0))
            config = BrowserConfig(
                headless=True,
                verbose=False,
                ignore_https_errors=False,
                proxy_config={"server": f"http://127.0.0.1:{denied_proxy.getsockname()[1]}"},
                extra_args=["--proxy-bypass-list=<-loopback>", "--host-resolver-rules=MAP * ~NOTFOUND", "--force-webrtc-ip-handling-policy=disable_non_proxied_udp"],
            )
            browser = AsyncWebCrawler(config=config)
            browser.crawler_strategy.set_hook("on_page_context_created", network.install)
            async with browser as crawler:
                result = await crawler.arun(url=url, config=CrawlerRunConfig(cache_mode=CacheMode.BYPASS))
        if self.check_if_canceled("Crawler async operation"):
            return None
        if network.blocked or not result.success or (result.status_code or 0) >= 400:
            raise RuntimeError("Crawler request failed")
        if self._param.extract_type == "html":
            return result.cleaned_html
        if self._param.extract_type == "content":
            # Crawl4AI leaves extracted_content empty without an extraction strategy.
            return result.extracted_content or BeautifulSoup(result.cleaned_html or "", "html.parser").get_text(" ", strip=True)
        return result.markdown
