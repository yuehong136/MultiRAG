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
from abc import ABC
from typing import Any

import deepl

from agent.tools.base import ToolBase, ToolMeta, ToolParamBase
from common.connection_utils import timeout
from common.exceptions import ToolError


class DeepLParam(ToolParamBase):
    """
    Define the DeepL component parameters.
    """

    def __init__(self) -> None:
        self.meta: ToolMeta = {
            "name": "deepl_translate",
            "displayName": "DeepL",
            "displayDescription": "Translate text with DeepL.",
            "description": "DeepL translates text into a target language using the DeepL translation service.",
            "parameters": {
                "query": {
                    "type": "string",
                    "description": "The text to translate.",
                    "default": "{sys.query}",
                    "required": True,
                }
            },
        }
        super().__init__()
        self.auth_key = ""
        self.source_lang = "ZH"
        self.target_lang = "EN-GB"

    def check(self) -> None:
        self.check_valid_value(
            self.source_lang,
            "Source language",
            ["AR", "BG", "CS", "DA", "DE", "EL", "EN", "ES", "ET", "FI", "FR", "HU", "ID", "IT", "JA", "KO", "LT", "LV", "NB", "NL", "PL", "PT", "RO", "RU", "SK", "SL", "SV", "TR", "UK", "ZH"],
        )
        self.check_valid_value(
            self.target_lang,
            "Target language",
            [
                "AR",
                "BG",
                "CS",
                "DA",
                "DE",
                "EL",
                "EN-GB",
                "EN-US",
                "ES",
                "ET",
                "FI",
                "FR",
                "HU",
                "ID",
                "IT",
                "JA",
                "KO",
                "LT",
                "LV",
                "NB",
                "NL",
                "PL",
                "PT-BR",
                "PT-PT",
                "RO",
                "RU",
                "SK",
                "SL",
                "SV",
                "TR",
                "UK",
                "ZH",
            ],
        )

    def get_input_form(self) -> dict[str, dict]:
        return {"query": {"name": "Text", "type": "line"}}


class DeepL(ToolBase, ABC):
    component_name = "DeepL"

    @timeout(int(os.environ.get("COMPONENT_EXEC_TIMEOUT", 12)))
    def _invoke(self, **kwargs: Any) -> str | None:
        self.set_output("formalized_content", "")
        self._param.outputs.pop("_ERROR", None)
        if self.check_if_canceled("DeepL processing"):
            return

        text = kwargs.get("query")
        if not text:
            return ""

        if not isinstance(text, str):
            raise ToolError("DeepL requires text", code="invalid_arguments")
        # Never materialize the deployment credential in the canvas or tool metadata.
        key = self._param.auth_key
        if not key or key == "xxx":
            key = os.environ.get("DEEPL_AUTH_KEY", "").strip()
        if not key:
            raise ToolError("DeepL authentication key is not configured", code="missing_credentials")

        try:
            translator = deepl.Translator(key)
            result = translator.translate_text(text, source_lang=self._param.source_lang, target_lang=self._param.target_lang)
        except Exception:
            if self.check_if_canceled("DeepL processing"):
                return None
            # SDK exceptions may contain the request or response body.
            raise ToolError("DeepL translation failed", code="translation_failed") from None

        if self.check_if_canceled("DeepL processing"):
            return None
        self.set_output("formalized_content", result.text)
        return result.text

    def thoughts(self) -> str:
        return f"Translating into {self._param.target_lang} with DeepL."
