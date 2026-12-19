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
import ipaddress
import json
import logging
import os
import re
import time
from abc import ABC
from functools import partial
from typing import Any
from urllib.parse import urlsplit

import requests

from agent.component.base import ComponentBase, ComponentParamBase
from common.connection_utils import timeout
from common.ssrf_guard import assert_url_is_safe, pin_dns
from deepdoc.parser import HtmlParser

_MAX_RESPONSE_BYTES = 8 << 20


class _ResponseTooLarge(Exception):
    """The decoded response cannot be retained in a canvas result."""


class InvokeParam(ComponentParamBase):
    """
    Define the Invoke component parameters.
    """

    def __init__(self):
        super().__init__()
        self.proxy = None
        self.headers = ""
        self.method = "get"
        self.variables = []
        self.url = ""
        self.timeout = 60
        self.clean_html = False
        self.datatype = "json"

    def check(self):
        self.check_valid_value(self.method.lower(), "Type of content from the crawler", ["get", "post", "put"])
        self.check_empty(self.url, "End point URL")
        self.check_positive_integer(self.timeout, "Timeout time in second")
        self.check_boolean(self.clean_html, "Clean HTML")
        self.check_valid_value(self.datatype.lower(), "Data post type", ["json", "formdata"])  # Check for valid datapost value


class Invoke(ComponentBase, ABC):
    component_name = "Invoke"
    header_variable_ref_patt = r"\{([a-zA-Z_][a-zA-Z0-9_.@-]*)\}"

    @staticmethod
    def _coerce_json_arg_if_possible(key: str, value: object) -> object:
        raw_value = value
        if isinstance(value, str):
            try:
                value = json.loads(value)
                logging.debug(
                    "Invoke JSON arg coercion succeeded. key=%s parsed_type=%s",
                    key,
                    type(value).__name__,
                )
            except json.JSONDecodeError:
                logging.info(
                    "Invoke JSON arg coercion skipped; value is not valid JSON. key=%s",
                    key,
                )
                return raw_value

        try:
            json.dumps(value, allow_nan=False)
        except (TypeError, ValueError) as exc:
            logging.warning(
                "Invoke JSON arg is not JSON-serializable. key=%s value_type=%s",
                key,
                type(value).__name__,
            )
            raise ValueError(f"Invoke JSON argument '{key}' is not JSON-serializable.") from exc

        return value

    def get_input_form(self) -> dict[str, dict]:
        res = {}
        for item in self._param.variables or []:
            if not isinstance(item, dict):
                continue
            ref = (item.get("ref") or "").strip()
            if not ref or ref in res:
                continue

            elements = self.get_input_elements_from_text("{" + ref + "}")
            element = elements.get(ref, {})
            res[ref] = {
                "type": "line",
                "name": element.get("name") or item.get("key") or ref,
            }
        return res

    def _resolve_variable_value(
        self,
        variable_name: str,
        kwargs: dict[str, Any] | None = None,
    ) -> Any:
        kwargs = kwargs or {}
        if variable_name in kwargs:
            value = kwargs[variable_name]
        else:
            value = self._canvas.get_variable_value(variable_name)
        if isinstance(value, partial):
            value = "".join(value())
            self.set_input_value(variable_name, value)
        return "" if value is None else value

    def _render_template(
        self,
        content: str,
        pattern: str,
        kwargs: dict[str, Any] | None = None,
        *,
        flags: int = 0,
    ) -> str:
        content = content or ""
        if not content:
            return content

        def replace_variable(match_obj: re.Match[str]) -> str:
            return str(self._resolve_variable_value(match_obj.group(1), kwargs))

        return re.sub(pattern, replace_variable, content, flags=flags)

    def _resolve_template_text(self, content: str, kwargs: dict[str, Any] | None = None) -> str:
        return self._render_template(content, self.variable_ref_patt, kwargs, flags=re.DOTALL)

    def _resolve_header_text(self, content: str, kwargs: dict[str, Any] | None = None) -> str:
        return self._render_template(content, self.header_variable_ref_patt, kwargs)

    def _resolve_arg_value(self, para: dict[str, Any], kwargs: dict[str, Any]) -> Any:
        ref = (para.get("ref") or "").strip()
        if ref and (ref in kwargs or self._canvas.get_variable_value(ref) is not None):
            return self._resolve_variable_value(ref, kwargs)

        if para.get("value") is not None:
            value = para["value"]
            if isinstance(value, str):
                return self._resolve_template_text(value, kwargs)
            return value

        if ref:
            return self._resolve_variable_value(ref, kwargs)

        return ""

    def _is_json_mode(self) -> bool:
        return self._param.datatype.lower() == "json"

    def _build_request_args(self, kwargs: dict[str, Any]) -> dict[str, Any]:
        args: dict[str, Any] = {}
        for para in self._param.variables:
            key = para["key"]
            value = self._resolve_arg_value(para, kwargs)
            if self._is_json_mode():
                value = self._coerce_json_arg_if_possible(key, value)
            args[key] = value

            if para.get("ref"):
                self.set_input_value(para["ref"], value)
        return args

    def _build_url(self, kwargs: dict[str, Any]) -> tuple[str, str, str]:
        url = self._resolve_template_text(self._param.url.strip(), kwargs).strip()
        if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", url):
            url = "http://" + url
        # Validate the IDNA/escaped authority Requests will actually use. Keep
        # the pin local to this attempt, including concurrent canvas executions.
        prepared = requests.Request(self._param.method, url).prepare().url
        if not prepared or urlsplit(prepared).username is not None:
            raise ValueError("Invalid Invoke URL")
        hostname, ip = assert_url_is_safe(prepared)
        if ipaddress.ip_address(ip).is_multicast:
            raise ValueError("Invalid Invoke URL")
        return prepared, hostname, ip

    def _build_headers(self, kwargs: dict[str, Any]) -> dict[str, Any]:
        if not self._param.headers:
            return {}

        headers = json.loads(self._param.headers)
        if not isinstance(headers, dict):
            raise ValueError("Invoke headers must be a JSON object.")

        return {key: self._resolve_header_text(value, kwargs) if isinstance(value, str) else value for key, value in headers.items()}

    def _normalize_proxy_url(self) -> str | None:
        proxy = (self._param.proxy or "").strip()
        if not proxy:
            return None
        if "://" not in proxy:
            proxy = "http://" + proxy
        prepared = requests.Request("GET", proxy).prepare().url
        if not prepared:
            raise ValueError("Invalid Invoke proxy")
        parsed = urlsplit(prepared)
        if parsed.username is not None or parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
            raise ValueError("Invalid Invoke proxy")
        return prepared.rstrip("/")

    def _build_proxies(self) -> dict[str, str] | None:
        proxy = self._normalize_proxy_url()
        if proxy is None:
            return None
        return {"http": proxy, "https": proxy}

    @staticmethod
    def _read_response(response: requests.Response, **_kwargs: Any) -> None:
        # Read before Requests computes Response.next. Even with redirects
        # disabled that step can otherwise buffer an unbounded redirect body.
        with response:
            body = bytearray()
            for chunk in response.iter_content(65536):
                if len(body) + len(chunk) > _MAX_RESPONSE_BYTES:
                    raise _ResponseTooLarge
                body.extend(chunk)
            response._content = bytes(body)

    def _send_request(
        self,
        url: str,
        args: dict[str, Any],
        headers: dict[str, Any],
        proxies: dict[str, str] | None,
    ) -> requests.Response:
        method = self._param.method.lower()
        request_kwargs: dict[str, Any] = {
            "url": url,
            "headers": headers,
            "proxies": proxies,
            "timeout": self._param.timeout,
            "allow_redirects": False,
            "stream": True,
            "hooks": {"response": self._read_response},
        }

        if method == "get":
            request_kwargs["params"] = args
        else:
            body_key = "json" if self._is_json_mode() else "data"
            request_kwargs[body_key] = args
        with requests.Session() as session:
            # Neither ambient proxies nor .netrc may override canvas settings.
            session.trust_env = False
            return session.request(method, **request_kwargs)

    def _format_response(self, response: requests.Response) -> str:
        if not self._param.clean_html:
            return response.text

        sections = HtmlParser()(None, response.content)
        return "\n".join(sections)

    @timeout(int(os.environ.get("COMPONENT_EXEC_TIMEOUT", 3)))
    def _invoke(self, **kwargs: Any) -> str | None:
        if self.check_if_canceled("Invoke processing"):
            return

        args = self._build_request_args(kwargs)
        headers = self._build_headers(kwargs)

        for attempt in range(self._param.max_retries + 1):
            if self.check_if_canceled("Invoke processing"):
                return

            try:
                url, hostname, ip = self._build_url(kwargs)
                proxies = self._build_proxies()
                if proxies:
                    proxy_hostname, proxy_ip = assert_url_is_safe(proxies["http"])
                    # A forward proxy resolves a hostname itself, outside our
                    # local DNS pin. Only literal public IPs can be forwarded.
                    if ipaddress.ip_address(proxy_ip).is_multicast or ipaddress.ip_address(hostname) != ipaddress.ip_address(ip):
                        raise ValueError("Invalid proxy destination")
                    if any(key.lower() == "host" for key in headers):
                        raise ValueError("Cannot override the proxy destination")
            except (ValueError, requests.RequestException):
                logging.warning("Invoke blocked an invalid or unsafe destination or proxy")
                self.set_output("_ERROR", "URL not valid")
                return "Http request error: URL not valid"

            try:
                with pin_dns(hostname, ip):
                    if proxies:
                        with pin_dns(proxy_hostname, proxy_ip):
                            response = self._send_request(url, args, headers, proxies)
                    else:
                        response = self._send_request(url, args, headers, proxies)
                result = self._format_response(response)
                self.set_output("result", result)
                return result
            except _ResponseTooLarge:
                self.set_output("_ERROR", "Response exceeds 8 MiB")
                return "Http request error: Response exceeds 8 MiB"
            except Exception as e:
                if self.check_if_canceled("Invoke processing"):
                    return

                # Requests errors may contain the query string or credentials.
                logging.warning("Invoke request failed (%s)", type(e).__name__)
                if attempt < self._param.max_retries:
                    time.sleep(self._param.delay_after_error)

        self.set_output("_ERROR", "Request failed")
        return "Http request error: Request failed"

    def thoughts(self) -> str:
        return "Waiting for the server respond..."
