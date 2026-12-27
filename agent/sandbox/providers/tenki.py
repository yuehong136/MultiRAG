"""Disposable Tenki sandboxes. The SDK is only needed by this provider."""

from __future__ import annotations

import base64
import json
import mimetypes
import posixpath
import stat
import threading
import time
import uuid
from importlib import import_module
from typing import Any
from urllib.parse import urlsplit

from agent.sandbox.result_protocol import build_javascript_wrapper, build_python_wrapper, extract_structured_result

from .base import ExecutionResult, SandboxInstance, SandboxProvider, SandboxProviderConfigError
from .process import ALLOWED_ARTIFACT_EXTENSIONS

DEFAULT_URL = "https://api.tenki.cloud"
_MAX_TOTAL = 64 * 1024 * 1024
_LIMITS = {
    "timeout": ("Execution timeout (seconds)", 30, 1, 600),
    "max_lifetime": ("Maximum lifetime (seconds)", 3600, 60, 86400),
    "cpu_cores": ("vCPUs (0 uses the image default)", 0, 0, 16),
    "memory_mb": ("Memory in MB (0 uses the image default)", 0, 0, 65536),
    "disk_size_gb": ("Disk in GB (0 uses the image default)", 0, 0, 100),
    "max_output_bytes": ("Maximum output in bytes", 1048576, 1024, 10485760),
    "max_artifacts": ("Maximum files", 20, 0, 100),
    "max_artifact_bytes": ("Maximum bytes per file", 10485760, 1024, 104857600),
}


def _load_sdk() -> Any:
    try:
        return import_module("tenki_sandbox")
    except (ImportError, RuntimeError):
        raise SandboxProviderConfigError("Install the optional tenki==1.14.1 SDK with compatible grpcio and protobuf versions.") from None


def endpoint(value: Any) -> str:
    if not isinstance(value, str):
        raise SandboxProviderConfigError("Tenki base_url must be a string.")
    raw = value.strip() or DEFAULT_URL
    try:
        url = urlsplit(raw)
        if (
            url.scheme == "https"
            and url.hostname
            and url.username is None
            and url.password is None
            and url.path in {"", "/"}
            and not url.query
            and not url.fragment
            and url.port != 0
            and not any(c.isspace() or c in "\\?#" or ord(c) < 32 for c in raw)
        ):
            return raw.rstrip("/")
    except ValueError:
        pass
    raise SandboxProviderConfigError("Tenki base_url must be an HTTPS origin without credentials, query or fragment.")


def environment_config(saved: dict[str, Any], overrides: dict[str, Any]) -> dict[str, Any]:
    """An environment credential must not follow an address from a saved form (or vice versa)."""
    if "api_key" in overrides and "base_url" not in overrides and endpoint(saved.get("base_url", "")) != DEFAULT_URL:
        raise SandboxProviderConfigError("Set TENKI_API_URL with TENKI_API_KEY for a custom endpoint.")
    if "base_url" in overrides and "api_key" not in overrides and endpoint(overrides["base_url"]) != endpoint(saved.get("base_url", "")):
        raise SandboxProviderConfigError("Set TENKI_API_KEY when changing TENKI_API_URL.")
    return {**saved, **overrides}


def _failure(exc: Exception) -> Exception:
    # SDK exceptions may include headers, remote logs, source or invocation arguments.
    kinds = {cls.__name__ for cls in type(exc).__mro__}
    if "UnauthorizedError" in kinds:
        return SandboxProviderConfigError("Tenki authentication failed. Check the API key.")
    if "PermissionDeniedError" in kinds:
        return SandboxProviderConfigError("Tenki permission denied.")
    if "QuotaExceededError" in kinds:
        return RuntimeError("Tenki quota exceeded.")
    if "RateLimitedError" in kinds:
        return RuntimeError("Tenki rate limit exceeded.")
    if kinds & {"CommandTimeoutError", "PrimitiveTimeoutError", "TimeoutError"}:
        return TimeoutError("Tenki operation timed out.")
    return RuntimeError("Tenki operation failed.")


def _settings(config: dict[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in config.items():
        name = key.lower()
        if name == "api_url":
            name = "base_url"
        if name in result or name not in {*_LIMITS, "api_key", "base_url", "image", "allow_outbound"}:
            raise SandboxProviderConfigError("Invalid or duplicate Tenki configuration field.")
        result[name] = value
    for field in ("api_key", "image"):
        value = result.get(field, "")
        if not isinstance(value, str) or "\n" in value or "\r" in value:
            raise SandboxProviderConfigError(f"Invalid Tenki {field}.")
        result[field] = value.strip()
    if not result["api_key"]:
        raise SandboxProviderConfigError("Tenki API key is required.")
    result["base_url"] = endpoint(result.get("base_url", ""))
    flag = result.get("allow_outbound", False)
    if isinstance(flag, str) and flag.strip().lower() in {"true", "false"}:
        flag = flag.strip().lower() == "true"
    if not isinstance(flag, bool):
        raise SandboxProviderConfigError("Tenki allow_outbound must be true or false.")
    result["allow_outbound"] = flag
    for key, (_, default, low, high) in _LIMITS.items():
        value = result.get(key, default)
        if isinstance(value, str) and value.strip().isdecimal() and len(value.strip()) <= 10:
            value = int(value)
        if type(value) is not int or not low <= value <= high:
            raise SandboxProviderConfigError(f"Tenki {key} must be an integer from {low} to {high}.")
        result[key] = value
    if 0 < result["memory_mb"] < 256 or 0 < result["disk_size_gb"] < 5:
        raise SandboxProviderConfigError("Tenki memory must be at least 256 MB and disk at least 5 GB, or zero for provider defaults.")
    return result


def _language(value: str) -> str:
    normalized = value.strip().lower()
    if normalized in {"python", "python3"}:
        return "python"
    if normalized in {"node", "nodejs", "js", "javascript"}:
        return "nodejs"
    raise ValueError("Tenki supports Python and JavaScript.")


class TenkiProvider(SandboxProvider):
    def __init__(self) -> None:
        self._config: dict[str, Any] = {}
        self._client: Any = None
        self._instances: dict[str, tuple[Any, str, str]] = {}
        self._lock = threading.Lock()

    @staticmethod
    def get_config_schema() -> dict[str, dict[str, Any]]:
        return {
            "base_url": {"type": "string", "label": "API URL", "default": DEFAULT_URL, "description": "Changing this address requires a new API key."},
            "api_key": {"type": "string", "label": "API key", "required": True, "secret": True},
            "image": {"type": "string", "label": "Image", "default": ""},
            "allow_outbound": {"type": "boolean", "label": "Allow outbound traffic", "default": False},
            **{key: {"type": "integer", "label": name, "default": default, "min": low, "max": high} for key, (name, default, low, high) in _LIMITS.items()},
        }

    def validate_config(self, config: dict[str, Any]) -> tuple[bool, str | None]:
        try:
            _settings(config)
        except SandboxProviderConfigError as exc:
            return False, str(exc)
        return True, None

    def get_supported_languages(self) -> list[str]:
        return ["python", "javascript"]

    def initialize(self, config: dict[str, Any]) -> bool:
        values = _settings(config)
        sdk = _load_sdk()
        try:
            client = sdk.Client(auth_token=values["api_key"], base_url=values["base_url"], timeout=float(values["timeout"]), warning_handler=None)
            client.who_am_i()
        except Exception:
            raise SandboxProviderConfigError("Tenki authentication or connection failed. Check the API key and URL.") from None
        self._client = client
        self._config = values
        return True

    def health_check(self) -> bool:
        if self._client is None:
            return False
        try:
            self._client.who_am_i()
        except Exception:
            return False
        return True

    def create_instance(self, template: str = "python") -> SandboxInstance:
        if self._client is None:
            raise SandboxProviderConfigError("Tenki provider is not initialized.")
        language = _language(template)
        identity = uuid.uuid4().hex
        work = f"/home/tenki/multirag-{identity}"
        config = self._config
        options = {key: config[key] for key in ("image", "cpu_cores", "memory_mb", "disk_size_gb") if config[key]}
        try:
            # Own the handle before waiting. A failed readiness check still
            # leaves an allocated session which must be terminated.
            box = self._client.create(wait=False, allow_inbound=False, allow_outbound=config["allow_outbound"], max_duration=config["max_lifetime"], **options)
        except Exception as exc:
            raise _failure(exc) from None
        try:
            box.wait_ready(timeout=config["timeout"])
            box.fs.mkdir(work + "/artifacts")
        except BaseException as exc:
            self._terminate(box)
            if not isinstance(exc, Exception):
                raise
            raise _failure(exc) from None
        with self._lock:
            self._instances[identity] = (box, work, language)
        return SandboxInstance(identity, "tenki", "running", {"language": language})

    @staticmethod
    def _terminate(box: Any) -> None:
        try:
            box.close()
        except Exception as exc:
            if type(exc).__name__ not in {"SessionNotFoundError", "SessionTerminatedError", "SessionExpiredError"}:
                raise RuntimeError("Tenki sandbox cleanup failed.") from None

    def destroy_instance(self, instance_id: str) -> bool:
        with self._lock:
            current = self._instances.pop(instance_id, None)
        if current:
            self._terminate(current[0])
        return True

    def execute_code(self, instance_id: str, code: str, language: str, timeout: int = 10, arguments: dict[str, Any] | None = None) -> ExecutionResult:
        with self._lock:
            current = self._instances.get(instance_id)
        if current is None:
            raise RuntimeError("Unknown Tenki instance.")
        box, work, lang = current
        if _language(language) != lang or type(timeout) is not int or timeout < 1:
            raise ValueError("Invalid execution language or timeout.")
        seconds = min(timeout, self._config["timeout"])
        args = json.dumps(arguments or {}, ensure_ascii=False, allow_nan=False)
        executable, filename, wrapper = ("python3", "main.py", build_python_wrapper) if lang == "python" else ("node", "main.js", build_javascript_wrapper)
        started = time.monotonic()
        limit = self._config["max_output_bytes"]
        try:
            box.fs.write_text(work + "/" + filename, wrapper(code, args))
            result = box.exec(executable, work + "/" + filename, cwd=work, timeout=seconds, max_output_bytes=limit)
        except Exception as exc:
            raise _failure(exc) from None
        if result.timed_out:
            raise TimeoutError("Tenki execution timed out.")
        stdout, stderr = result.stdout_text, result.stderr_text
        if result.stdout_truncated or result.stderr_truncated or len(stdout.encode()) + len(stderr.encode()) > limit:
            raise RuntimeError("Tenki output limit exceeded.")
        stdout, structured = extract_structured_result(stdout)
        if result.exit_code == 0 and not structured.get("present"):
            raise RuntimeError("Tenki main() did not return a structured result.")
        try:
            files = self._artifacts(box.fs, work + "/artifacts")
        except Exception:
            raise RuntimeError("Tenki artifacts could not be collected safely.") from None
        return ExecutionResult(
            stdout,
            stderr,
            result.exit_code,
            time.monotonic() - started,
            {
                "instance_id": instance_id,
                "language": lang,
                "timeout": seconds,
                "status": "ok" if result.exit_code == 0 else "error",
                "result_present": structured.get("present", False),
                "result_type": structured.get("type"),
                "result_value": structured.get("value"),
                "artifacts": files,
            },
        )

    def _artifacts(self, fs: Any, root: str) -> list[dict[str, Any]]:
        files: list[dict[str, Any]] = []
        total = 0
        limit = self._config["max_artifact_bytes"]

        def visit(folder: str, depth: int) -> None:
            nonlocal total
            if depth > 16:
                raise ValueError("Artifact nesting exceeds 16 levels.")
            seen: set[str] = set()
            for entry in sorted(fs.list(posixpath.join(root, folder) if folder else root, include_hidden=True), key=lambda item: item.path):
                name = entry.path
                if not name or name in {".", ".."} or name in seen or any(c in name for c in ("\\", "/", "\x00")):
                    raise ValueError("Invalid or duplicate artifact name.")
                seen.add(name)
                relative = posixpath.join(folder, name)
                mode = stat.S_IFMT(entry.mode)
                if entry.is_symlink or mode not in (0, stat.S_IFDIR if entry.is_dir else stat.S_IFREG):
                    raise ValueError("Artifact links and special files are not allowed.")
                if entry.is_dir:
                    visit(relative, depth + 1)
                    continue
                if len(files) >= self._config["max_artifacts"] or posixpath.splitext(name)[1].lower() not in ALLOWED_ARTIFACT_EXTENSIONS or not 0 <= entry.size <= min(limit, _MAX_TOTAL - total):
                    raise ValueError("Invalid artifact type, count or size.")
                content = bytearray()
                for chunk in fs.read_stream(posixpath.join(root, relative), length=entry.size + 1):
                    if len(content) + len(chunk) > entry.size:
                        raise ValueError("Artifact changed during download.")
                    content.extend(chunk)
                if len(content) != entry.size:
                    raise ValueError("Incomplete artifact.")
                total += len(content)
                files.append(
                    {"name": relative, "content_b64": base64.b64encode(content).decode("ascii"), "mime_type": mimetypes.guess_type(name)[0] or "application/octet-stream", "size": len(content)}
                )

        visit("", 0)
        return files
