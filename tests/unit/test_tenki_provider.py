"""The SDK boundary is local. No API keys or external sessions are used."""

from __future__ import annotations

import base64
import json
import stat
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from agent.sandbox import client
from agent.sandbox.providers import tenki
from agent.sandbox.providers.base import SandboxProviderConfigError
from agent.sandbox.result_protocol import RESULT_MARKER_PREFIX


def result(exit_code: int = 0) -> Any:
    encoded = base64.b64encode(json.dumps({"present": True, "type": "json", "value": {"temperature": False}}).encode()).decode()
    return SimpleNamespace(stdout_text="message\n" + RESULT_MARKER_PREFIX + encoded + "\n", stderr_text="warning", exit_code=exit_code, timed_out=False, stdout_truncated=False, stderr_truncated=False)


@pytest.fixture
def remote(monkeypatch: pytest.MonkeyPatch) -> Any:
    sdk = MagicMock()
    monkeypatch.setattr(tenki, "_load_sdk", lambda: sdk)
    monkeypatch.setattr(client, "_provider_manager", None)
    monkeypatch.setenv("SANDBOX_PROVIDER_TYPE", "tenki")
    monkeypatch.setattr(
        client,
        "_load_provider_config_from_settings",
        lambda _: {"api_key": "isolated-key", "image": "repo/test-image", "cpu_cores": 1, "memory_mb": 4096, "disk_size_gb": 10, "timeout": 4, "allow_outbound": True},
    )
    monkeypatch.setenv("TENKI_ALLOW_OUTBOUND", "false")
    box = sdk.Client.return_value.create.return_value
    box.exec.return_value = result()
    box.fs.list.return_value = []
    return sdk


@pytest.mark.parametrize(("language", "program", "ext"), [("python3", "python3", "py"), ("js", "node", "js")])
def test_tenki_execution_contract(remote: Any, language: str, program: str, ext: str) -> None:
    response = client.execute_code("controlled input", language, 20, {"q": "quoted ' and 中文"})
    owner = remote.Client.return_value
    owner.who_am_i.assert_called_once()
    assert remote.Client.call_args.kwargs["auth_token"] == "isolated-key" and remote.Client.call_args.kwargs["base_url"] == "https://api.tenki.cloud"
    owner.create.assert_called_once()
    options = owner.create.call_args.kwargs
    assert options["wait"] is False and options["allow_outbound"] is False and options["allow_inbound"] is False
    assert (options["image"], options["cpu_cores"], options["memory_mb"], options["disk_size_gb"], options["max_duration"]) == ("repo/test-image", 1, 4096, 10, 3600)
    box = owner.create.return_value
    box.wait_ready.assert_called_once()
    box.close.assert_called_once()
    path, script = box.fs.write_text.call_args.args
    assert path.endswith("/main." + ext) and script.startswith("controlled input") and RESULT_MARKER_PREFIX in script
    assert box.exec.call_args.args == (program, path) and box.exec.call_args.kwargs["timeout"] == 4 and path.startswith(box.exec.call_args.kwargs["cwd"] + "/")
    assert response.stdout.strip() == "message" and response.stderr == "warning" and response.metadata["result_value"] == {"temperature": False}
    assert "isolated-key" not in repr(response)


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("api_key", " "),
        ("api_key", False),
        ("base_url", "http://public.example"),
        ("base_url", "https://user:pass@example.test"),
        ("base_url", "https://example.test?token=secret"),
        ("timeout", 0),
        ("timeout", True),
        ("max_lifetime", 1),
        ("max_artifacts", -1),
        ("cpu_cores", 17),
        ("allow_outbound", "nope"),
        ("project_id", "unsupported"),
    ],
)
def test_tenki_rejects_configuration(remote: Any, key: str, value: Any) -> None:
    provider = tenki.TenkiProvider()
    with pytest.raises(SandboxProviderConfigError):
        provider.initialize({"api_key": "isolated-key", key: value})
    remote.Client.assert_not_called()


def test_tenki_missing_sdk(monkeypatch: pytest.MonkeyPatch) -> None:
    def unavailable(name: str) -> None:
        raise ImportError("unavailable")

    monkeypatch.setattr(tenki, "import_module", unavailable)
    with pytest.raises(SandboxProviderConfigError, match="tenki=="):
        tenki.TenkiProvider().initialize({"api_key": "isolated-key"})


@pytest.mark.parametrize("stage", ["who_am_i", "create", "wait_ready", "mkdir", "write_text", "exec", "list", "close"])
def test_tenki_failures_close_without_secret_disclosure(remote: Any, stage: str, caplog: pytest.LogCaptureFixture) -> None:
    owner = remote.Client.return_value
    box = owner.create.return_value
    target = owner if stage in {"who_am_i", "create"} else box.fs if stage in {"mkdir", "write_text", "list"} else box
    getattr(target, stage).side_effect = RuntimeError("provider echoed isolated-key")
    with pytest.raises((RuntimeError, SandboxProviderConfigError)) as caught:
        client.execute_code("controlled input")
    assert "isolated-key" not in str(caught.value) + caplog.text
    assert box.close.call_count == int(stage not in {"who_am_i", "create"})
    assert owner.create.call_count <= 1


@pytest.mark.parametrize(("kind", "label"), [("UnauthorizedError", "authentication"), ("RateLimitedError", "rate limit"), ("QuotaExceededError", "quota"), ("PermissionDeniedError", "permission")])
def test_tenki_control_plane_failures(remote: Any, kind: str, label: str) -> None:
    remote.Client.return_value.create.side_effect = type(kind, (Exception,), {})("isolated-key")
    with pytest.raises((SandboxProviderConfigError, RuntimeError), match=label) as caught:
        client.execute_code("controlled input")
    assert "isolated-key" not in str(caught.value)


def test_tenki_timeout_nonzero_and_truncation(remote: Any) -> None:
    box = remote.Client.return_value.create.return_value
    box.exec.return_value = result(9)
    assert client.execute_code("controlled input").exit_code == 9
    box.exec.return_value.timed_out = True
    with pytest.raises(TimeoutError):
        client.execute_code("timed out")
    box.exec.return_value = result()
    box.exec.return_value.stdout_truncated = True
    with pytest.raises(RuntimeError, match="output"):
        client.execute_code("truncated")
    box.exec.return_value = result()
    box.exec.return_value.stderr_text = "x" * 1048576
    with pytest.raises(RuntimeError, match="output"):
        client.execute_code("over budget")
    assert box.close.call_count == 4


def entry(path: str, is_dir: bool = False, mode: int = 0o644, size: int = 2) -> Any:
    return SimpleNamespace(path=path, size=size, mode=mode, is_dir=is_dir, is_symlink=False)


def test_tenki_artifacts_and_idempotent_disposal(remote: Any) -> None:
    box = remote.Client.return_value.create.return_value
    box.fs.list.side_effect = [[entry("a.csv"), entry("nested", True)], [entry("a.csv")]]
    box.fs.read_stream.side_effect = [[b"OK"], [b"AB"]]
    response = client.execute_code("controlled input")
    assert [(item["name"], base64.b64decode(item["content_b64"])) for item in response.metadata["artifacts"]] == [("a.csv", b"OK"), ("nested/a.csv", b"AB")]
    provider = client.get_provider_manager().get_provider()
    assert provider is not None and provider.destroy_instance(response.metadata["instance_id"])
    box.close.assert_called_once()


@pytest.mark.parametrize("problem", ["symlink", "path", "duplicate", "slash", "oversize", "bad_type", "special", "too_many", "too_deep", "partial", "changed", "read_error"])
def test_tenki_unsafe_artifacts_never_return_partial_data(remote: Any, problem: str) -> None:
    box = remote.Client.return_value.create.return_value
    entries = {
        "symlink": [entry("a.csv", mode=stat.S_IFLNK)],
        "path": [entry("../a.csv")],
        "duplicate": [entry("a.csv"), entry("a.csv")],
        "slash": [entry("d\\a.csv")],
        "oversize": [entry("a.csv", size=10485761)],
        "bad_type": [entry("evil.py")],
        "special": [entry("a.csv", mode=stat.S_IFIFO)],
        "too_many": [entry(str(i) + ".csv") for i in range(21)],
        "too_deep": [entry("a", True)],
    }
    box.fs.list.return_value = entries.get(problem, [entry("a.csv")])
    if problem == "read_error":
        box.fs.read_stream.side_effect = OSError("isolated-key")
    else:
        box.fs.read_stream.return_value = [{"partial": b"x", "changed": b"xyz"}.get(problem, b"OK")]
    with pytest.raises(RuntimeError) as exc:
        client.execute_code("controlled input")
    assert "isolated-key" not in str(exc.value)
    box.close.assert_called_once()
