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
import json
import logging
import os
from collections.abc import Callable
from io import BytesIO
from os import PathLike
from typing import Any, cast

from deepdoc.parser.mineru_parser import MinerUParser
from deepdoc.parser.mistral_parser import MistralParser
from deepdoc.parser.opendataloader_parser import OpenDataLoaderParser
from deepdoc.parser.paddleocr_parser import SUPPORTED_PADDLEOCR_ALGORITHMS, AlgorithmType, PaddleOCRParser, ParseResult
from deepdoc.parser.somark_parser import SoMarkParser


class Base:
    def __init__(self, key: str | dict, model_name: str, **kwargs):
        self.model_name = model_name

    def parse_pdf(self, filepath: str, binary=None, **kwargs) -> tuple[Any, Any]:
        raise NotImplementedError("Please implement parse_pdf!")


class MinerUOcrModel(Base, MinerUParser):
    _FACTORY_NAME = "MinerU"

    def __init__(self, key: str | dict, model_name: str, **kwargs):
        Base.__init__(self, key, model_name, **kwargs)
        config = {}
        if key:
            try:
                config = json.loads(key)
            except Exception:
                config = {}
        config = config["api_key"]
        self.mineru_api = config.get("mineru_apiserver", os.environ.get("MINERU_APISERVER", ""))
        self.mineru_output_dir = config.get("mineru_output_dir", os.environ.get("MINERU_OUTPUT_DIR", ""))
        self.mineru_backend = config.get("mineru_backend", os.environ.get("MINERU_BACKEND", "pipeline"))
        self.mineru_server_url = config.get("mineru_server_url", os.environ.get("MINERU_SERVER_URL", ""))
        self.mineru_delete_output = bool(int(config.get("mineru_delete_output", os.environ.get("MINERU_DELETE_OUTPUT", 1))))

        # Redact sensitive config keys before logging
        redacted_config = {}
        for k, v in config.items():
            if any(sensitive_word in k.lower() for sensitive_word in ("key", "password", "token", "secret")):
                redacted_config[k] = "[REDACTED]"
            else:
                redacted_config[k] = v
        logging.info(f"Parsed MinerU config (sensitive fields redacted): {redacted_config}")

        MinerUParser.__init__(self, mineru_api=self.mineru_api, mineru_server_url=self.mineru_server_url)

    def check_available(self, backend: str | None = None, server_url: str | None = None) -> tuple[bool, str]:
        backend = backend or self.mineru_backend
        server_url = server_url or self.mineru_server_url
        return self.check_installation(backend=backend, server_url=server_url)

    def parse_pdf(self, filepath: str, binary=None, callback=None, parse_method: str = "raw", **kwargs):
        ok, reason = self.check_available()
        if not ok:
            raise RuntimeError(f"MinerU server not accessible: {reason}")

        sections, tables = MinerUParser.parse_pdf(
            self,
            filepath=filepath,
            binary=binary,
            callback=callback,
            output_dir=self.mineru_output_dir,
            backend=self.mineru_backend,
            server_url=self.mineru_server_url,
            delete_output=self.mineru_delete_output,
            parse_method=parse_method,
            **kwargs,
        )
        return sections, tables


class MistralOcrModel(Base, MistralParser):
    _FACTORY_NAME = "Mistral OCR"

    def __init__(self, key: str | dict[str, Any], model_name: str = "mistral-ocr-latest", **kwargs: Any) -> None:
        Base.__init__(self, key, model_name, **kwargs)
        # Environment credentials enter through a tenant-bound registration.
        # Never silently use a process key for a missing tenant credential.
        if isinstance(key, dict):
            config = dict(key)
        elif key.lstrip().startswith(("{", "[")):
            try:
                config = json.loads(key)
            except ValueError:
                raise ValueError("Invalid Mistral OCR configuration") from None
            if not isinstance(config, dict):
                raise ValueError("Invalid Mistral OCR configuration")
        else:
            config = {"api_key": key}
        nested = config.get("api_key")
        if isinstance(nested, dict):
            del config["api_key"]
            config.update(nested)

        def option(name: str, default: Any) -> Any:
            field = f"mistral_ocr_{name}"
            return config.get(field, config.get(field.upper(), kwargs.get(field, kwargs.get(field.upper(), default))))

        secret = config.get("api_key", option("api_key", ""))
        base = kwargs.get("base_url") or "https://api.mistral.ai/v1"
        endpoint = option("base_url", base)
        fmt = option("table_format", "html")
        keep = str(option("keep_header_footer", 0)).strip().lower()
        if not all(isinstance(value, str) and value.strip() for value in (secret, endpoint, fmt)):
            raise ValueError("Mistral OCR requires an API key and endpoint")
        if base.rstrip("/") != "https://api.mistral.ai/v1" and endpoint.rstrip("/") != base.rstrip("/"):
            raise ValueError("Conflicting Mistral OCR endpoints")
        if fmt.strip().lower() not in {"html", "markdown"} or keep not in {"1", "true", "yes", "on", "0", "false", "no", "off"}:
            raise ValueError("Invalid Mistral OCR options")
        MistralParser.__init__(self, endpoint, secret, model=model_name, table_format=fmt, keep_header_footer=keep in {"1", "true", "yes", "on"})

    def check_available(self) -> tuple[bool, str]:
        return self.check_installation()

    def parse_pdf(self, filepath: str | PathLike[str], binary: bytes | BytesIO | bytearray | None = None, **kwargs: Any) -> tuple[list[tuple], list[Any]]:
        return MistralParser.parse_pdf(self, filepath, binary=binary, **kwargs)


class PaddleOCROcrModel(Base, PaddleOCRParser):
    _FACTORY_NAME = "PaddleOCR"

    def __init__(self, key: str | dict, model_name: str, **kwargs: Any) -> None:
        Base.__init__(self, key, model_name, **kwargs)
        raw_config: dict[str, Any] = {}
        if key:
            try:
                raw_config = json.loads(key) if isinstance(key, str) else key
            except (TypeError, json.JSONDecodeError) as exc:
                raise ValueError("PaddleOCR model configuration must be a JSON object") from exc
        if not isinstance(raw_config, dict):
            raise ValueError("PaddleOCR model configuration must be an object")

        # nested {"api_key": {...}} from UI
        # flat {"PADDLEOCR_*": "..."} payload auto-provisioned from env vars
        config = raw_config.get("api_key", raw_config)
        if not isinstance(config, dict):
            raise ValueError("PaddleOCR api_key configuration must be an object")

        def _resolve_config(key: str, env_key: str, default: Any = "") -> Any:
            # lower-case keys (UI), upper-case PADDLEOCR_* (env auto-provision), env vars
            return config.get(key, config.get(env_key, os.environ.get(env_key, default)))

        stored_url = config.get("paddleocr_api_url") or config.get("PADDLEOCR_API_URL")
        stored_base = config.get("paddleocr_base_url") or config.get("PADDLEOCR_BASE_URL")
        # Explicit instance endpoint, then saved cloud base or legacy endpoint,
        # then deployment defaults. A saved custom endpoint gets its own token.
        instance_url = kwargs.get("base_url")
        if instance_url:
            self.paddleocr_base_url = ""
            self.paddleocr_api_url = instance_url
        elif stored_base or stored_url:
            self.paddleocr_base_url = stored_base or ""
            self.paddleocr_api_url = stored_url or ""
        elif not raw_config:
            self.paddleocr_base_url = os.getenv("PADDLEOCR_BASE_URL", "")
            self.paddleocr_api_url = os.getenv("PADDLEOCR_API_URL", "")
        else:
            self.paddleocr_base_url = self.paddleocr_api_url = ""
        self.paddleocr_algorithm = config.get(
            "paddleocr_algorithm",
            config.get("PADDLEOCR_ALGORITHM", model_name if model_name in SUPPORTED_PADDLEOCR_ALGORITHMS else os.getenv("PADDLEOCR_ALGORITHM", "PaddleOCR-VL")),
        )
        self.paddleocr_access_token = config.get("paddleocr_access_token", config.get("PADDLEOCR_ACCESS_TOKEN"))
        if not raw_config and not instance_url:
            self.paddleocr_access_token = os.getenv("PADDLEOCR_ACCESS_TOKEN")

        timeout = _resolve_config("paddleocr_timeout", "PADDLEOCR_TIMEOUT", 600)
        if isinstance(timeout, bool) or not isinstance(timeout, (str, int)):
            raise ValueError("PaddleOCR timeout must be a positive integer")
        try:
            request_timeout = int(timeout)
        except (TypeError, ValueError) as exc:
            raise ValueError("PaddleOCR timeout must be a positive integer") from exc
        algorithm_config = config.get("paddleocr_algorithm_config")

        PaddleOCRParser.__init__(
            self,
            base_url=self.paddleocr_base_url,
            api_url=self.paddleocr_api_url,
            access_token=self.paddleocr_access_token,
            sync_auth_scheme=_resolve_config("paddleocr_auth_scheme", "PADDLEOCR_AUTH_SCHEME", "token"),
            algorithm=cast(AlgorithmType, self.paddleocr_algorithm),
            request_timeout=request_timeout,
            algorithm_config=algorithm_config,
        )

    def check_available(self) -> tuple[bool, str]:
        return self.check_installation()

    def parse_pdf(
        self,
        filepath: str,
        binary: BytesIO | bytes | None = None,
        callback: Callable[[float, str], None] | None = None,
        parse_method: str = "raw",
        **kwargs: Any,
    ) -> ParseResult:
        ok, reason = self.check_available()
        if not ok:
            raise RuntimeError(f"PaddleOCR server not accessible: {reason}")

        sections, tables = PaddleOCRParser.parse_pdf(self, filepath=filepath, binary=binary, callback=callback, parse_method=parse_method, **kwargs)
        return sections, tables

    def parse_image(
        self,
        filepath: str | PathLike[str],
        binary: BytesIO | bytes | None = None,
        callback: Callable[[float, str], None] | None = None,
        **kwargs: Any,
    ) -> str:
        ok, reason = self.check_available()
        if not ok:
            raise RuntimeError(f"PaddleOCR server not accessible: {reason}")
        return PaddleOCRParser.parse_image(self, filepath=filepath, binary=binary, callback=callback, **kwargs)


class OpenDataLoaderOcrModel(Base, OpenDataLoaderParser):
    _FACTORY_NAME = "OpenDataLoader"

    def __init__(self, key: str | dict, model_name: str, **kwargs: Any) -> None:
        Base.__init__(self, key, model_name, **kwargs)
        raw_config: dict[str, Any] = {}
        if key:
            try:
                raw_config = json.loads(key) if isinstance(key, str) else key
            except (TypeError, json.JSONDecodeError):
                raw_config = {}

        nested = raw_config.get("api_key")
        config = nested if isinstance(nested, dict) else raw_config

        def resolve_config(config_key: str, env_key: str, default: Any = "") -> Any:
            return config.get(config_key, config.get(env_key, os.environ.get(env_key, default)))

        redacted_config = {config_key: "[REDACTED]" if any(sensitive in config_key.lower() for sensitive in ("key", "password", "token", "secret")) else value for config_key, value in config.items()}
        logging.info("Parsed OpenDataLoader config (sensitive fields redacted): %s", redacted_config)

        OpenDataLoaderParser.__init__(self)
        self.api_url = str(resolve_config("opendataloader_apiserver", "OPENDATALOADER_APISERVER", "")).rstrip("/")
        self.api_key = str(resolve_config("opendataloader_api_key", "OPENDATALOADER_API_KEY", "")).strip()
        timeout_value = resolve_config("opendataloader_timeout", "OPENDATALOADER_TIMEOUT", "600") or "600"
        try:
            self.timeout = int(timeout_value)
        except (TypeError, ValueError):
            self.timeout = 600

    def check_available(self) -> tuple[bool, str]:
        available = self.check_installation()
        return available, "" if available else "OpenDataLoader service not reachable"

    def parse_pdf(
        self,
        filepath: str,
        binary: Any = None,
        callback: Any = None,
        parse_method: str = "raw",
        **kwargs: Any,
    ) -> tuple[Any, Any]:
        available, reason = self.check_available()
        if not available:
            raise RuntimeError(f"OpenDataLoader service not accessible: {reason}")

        return OpenDataLoaderParser.parse_pdf(
            self,
            filepath=filepath,
            binary=binary,
            callback=callback,
            parse_method=parse_method,
            **kwargs,
        )


class SoMarkOcrModel(Base, SoMarkParser):
    _FACTORY_NAME = "SoMark"

    def __init__(self, key: str | dict, model_name: str, **kwargs: Any) -> None:
        Base.__init__(self, key, model_name, **kwargs)
        raw_config: dict = {}
        if isinstance(key, dict):
            # API verify path passes the form dict directly; no JSON to parse.
            raw_config = key
        elif key:
            try:
                raw_config = json.loads(key)
            except ValueError as exc:
                if key.lstrip().startswith("{"):
                    raise ValueError("Invalid SoMark configuration") from exc
                raw_config = {}

        # nested {"api_key": {...}} from UI
        # flat {"SOMARK_*": "..."} payload auto-provisioned from env vars
        if not isinstance(raw_config, dict):
            raw_config = {}
        nested = raw_config.get("api_key")
        config = nested if isinstance(nested, dict) else raw_config

        key_as_secret = key if isinstance(key, str) and key and not key.lstrip().startswith("{") else ""

        def _resolve(ui_key: str, env_key: str, default: Any = "") -> Any:
            return config.get(
                ui_key,
                config.get(
                    env_key,
                    kwargs.get(
                        ui_key,
                        kwargs.get(env_key, default),
                    ),
                ),
            )

        def _resolve_bool(ui_key: str, env_key: str, default: bool) -> bool:
            raw = _resolve(ui_key, env_key, int(default))
            if isinstance(raw, bool):
                return raw
            if isinstance(raw, (int, float)):
                return bool(raw)
            return str(raw).strip().lower() in {"1", "true", "yes", "on"}

        base_url = kwargs.get("base_url") or _resolve("somark_base_url", "SOMARK_BASE_URL", self.SAAS_BASE_URL)
        api_key = config.get("api_key") or _resolve("somark_api_key", "SOMARK_API_KEY", key_as_secret)
        if not isinstance(api_key, str):
            raise ValueError("Invalid SoMark API key")
        image_format = _resolve("somark_image_format", "SOMARK_IMAGE_FORMAT", "url")
        formula_format = _resolve("somark_formula_format", "SOMARK_FORMULA_FORMAT", "latex")
        table_format = _resolve("somark_table_format", "SOMARK_TABLE_FORMAT", "html")
        cs_format = _resolve("somark_cs_format", "SOMARK_CS_FORMAT", "image")
        enable_text_cross_page = _resolve_bool("somark_enable_text_cross_page", "SOMARK_ENABLE_TEXT_CROSS_PAGE", False)
        enable_table_cross_page = _resolve_bool("somark_enable_table_cross_page", "SOMARK_ENABLE_TABLE_CROSS_PAGE", False)
        enable_title_level_recognition = _resolve_bool("somark_enable_title_level_recognition", "SOMARK_ENABLE_TITLE_LEVEL_RECOGNITION", False)
        enable_inline_image = _resolve_bool("somark_enable_inline_image", "SOMARK_ENABLE_INLINE_IMAGE", True)
        enable_table_image = _resolve_bool("somark_enable_table_image", "SOMARK_ENABLE_TABLE_IMAGE", True)
        enable_image_understanding = _resolve_bool("somark_enable_image_understanding", "SOMARK_ENABLE_IMAGE_UNDERSTANDING", True)
        keep_header_footer = _resolve_bool("somark_keep_header_footer", "SOMARK_KEEP_HEADER_FOOTER", False)

        SoMarkParser.__init__(
            self,
            base_url=base_url,
            api_key=api_key,
            image_format=image_format,
            formula_format=formula_format,
            table_format=table_format,
            cs_format=cs_format,
            enable_text_cross_page=enable_text_cross_page,
            enable_table_cross_page=enable_table_cross_page,
            enable_title_level_recognition=enable_title_level_recognition,
            enable_inline_image=enable_inline_image,
            enable_table_image=enable_table_image,
            enable_image_understanding=enable_image_understanding,
            keep_header_footer=keep_header_footer,
        )

    def check_available(self) -> tuple[bool, str]:
        return self.check_installation()

    def parse_pdf(self, filepath: str, binary: bytes | BytesIO | None = None, callback: Callable[..., Any] | None = None, parse_method: str = "raw", **kwargs: Any) -> tuple[list, list]:
        return SoMarkParser.parse_pdf(self, filepath=filepath, binary=binary, callback=callback, parse_method=parse_method, **kwargs)
