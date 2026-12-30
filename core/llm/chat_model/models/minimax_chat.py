import json
from collections.abc import Iterator
from copy import deepcopy
from typing import Any

import requests

from common.token_utils import num_tokens_from_string
from core.llm.chat_model.base import LENGTH_NOTIFICATION_CN, LENGTH_NOTIFICATION_EN, Base
from core.llm.chat_model.minimax_auth import decode_minimax_key, minimax_request_options
from core.llm.chat_model.minimax_content import MiniMaxContent, clean_minimax_content
from core.llm.chat_model.minimax_response import MiniMaxError, check_minimax_response
from core.nlp import is_chinese


class MiniMaxChat(Base):
    def __init__(self, key: str | dict[str, Any], model_name: str, base_url: str | None = "https://api.minimax.chat/v1/text/chatcompletion_v2", **kwargs: Any) -> None:
        api_key, group_id = decode_minimax_key(key)
        self.base_url, self.query = minimax_request_options(base_url or "https://api.minimax.chat/v1/text/chatcompletion_v2", group_id)
        self.extra_headers = dict(kwargs.get("extra_headers") or {})
        super().__init__(api_key, model_name, base_url=self.base_url, **kwargs)
        self.client = self.client.with_options(default_query=self.query, default_headers=self.extra_headers)
        self.model_name = model_name
        self.api_key = api_key

    def _clean_conf(self, gen_conf: dict[str, Any]) -> dict[str, Any]:
        for k in list(gen_conf.keys()):
            if k not in ["temperature", "top_p", "max_tokens"]:
                del gen_conf[k]
        return gen_conf

    @staticmethod
    def _checked_body(response: requests.Response) -> dict[str, Any]:
        try:
            data = response.json()
        except ValueError:
            raise MiniMaxError("invalid response", response.status_code) from None
        check_minimax_response(data, response.status_code)
        return data

    def _chat(self, history: list[dict[str, Any]], gen_conf: dict[str, Any]) -> tuple[str, int]:
        gen_conf = deepcopy(gen_conf) if gen_conf is not None else {}
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
            **self.extra_headers,
        }
        payload = json.dumps({"model": self.model_name, "messages": history, **gen_conf})
        with requests.request("POST", url=self.base_url, params=self.query, headers=headers, data=payload, timeout=self.client.timeout) as result:
            response = self._checked_body(result)
        ans = clean_minimax_content(response["choices"][0]["message"]["content"]).strip()
        if response["choices"][0]["finish_reason"] == "length":
            if is_chinese(ans):
                ans += LENGTH_NOTIFICATION_CN
            else:
                ans += LENGTH_NOTIFICATION_EN
        return ans, self.total_token_count(response)

    def chat_streamly(self, system: str, history: list[dict[str, Any]], gen_conf: dict[str, Any]) -> Iterator[str | int]:
        gen_conf = deepcopy(gen_conf) if gen_conf is not None else {}
        if system:
            history.insert(0, {"role": "system", "content": system})
        for k in list(gen_conf.keys()):
            if k not in ["temperature", "top_p", "max_tokens"]:
                del gen_conf[k]
        total_tokens = 0
        cleaner = MiniMaxContent()
        try:
            headers = {
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
                **self.extra_headers,
            }
            payload = json.dumps({"model": self.model_name, "messages": history, "stream": True, **gen_conf})
            with requests.request("POST", url=self.base_url, params=self.query, headers=headers, data=payload, timeout=self.client.timeout, stream=True) as response:
                if not response.ok or "application/json" in response.headers.get("Content-Type", "").lower():
                    self._checked_body(response)
                    raise MiniMaxError("expected a stream", response.status_code)
                for line in response.iter_lines():
                    if not line.startswith(b"data:"):
                        continue
                    data = line[5:].strip()
                    if data == b"[DONE]":
                        break
                    if not data:
                        continue
                    event = json.loads(data)
                    check_minimax_response(event, response.status_code)
                    choices = event.get("choices") or []
                    text = (choices[0].get("delta") or {}).get("content") if choices else None
                    tol = self.total_token_count(event)
                    if tol:
                        total_tokens = tol
                    elif text:
                        total_tokens += num_tokens_from_string(text)
                    if text and (part := cleaner.feed(text)):
                        yield part
                if tail := cleaner.flush():
                    yield tail
        except MiniMaxError as exc:
            yield f"\n**ERROR**: {exc}"
            yield total_tokens
            return
        except (ValueError, requests.RequestException):
            yield "\n**ERROR**: MiniMax stream failed"
            yield total_tokens
            return
        yield total_tokens
