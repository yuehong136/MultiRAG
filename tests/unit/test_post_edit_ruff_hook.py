"""Claude Code 编辑钩子 scripts/hooks/post_edit_ruff.py 的退出码、输出通道、编码与检查范围。

除「ruff 起不来」外都跑真实 ruff，配置取自仓库的 pyproject.toml。
"""

import io
import json
import os
import shutil
import sys
import sysconfig
from dataclasses import dataclass
from pathlib import Path

import pytest

from scripts.hooks import post_edit_ruff as hook

ROOT = Path(__file__).resolve().parents[2]
# F401 可自动修复，F821 不能：前者用来看文件是否被改写，后者用来看残留诊断
BAD_SOURCE = "import os\n\nprint(undefined_name)\n"


@dataclass(frozen=True)
class HookResult:
    exit_code: int
    stdout: str
    stderr: str


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """带真实 pyproject 的临时仓库；直接调用当前环境的 ruff，不经 uv 解析临时项目。"""
    shutil.copy(ROOT / "pyproject.toml", tmp_path)
    monkeypatch.setattr(hook, "REPO_ROOT", tmp_path.resolve())
    monkeypatch.setattr(hook, "UV", [])
    monkeypatch.setenv("PATH", sysconfig.get_path("scripts") + os.pathsep + os.environ["PATH"])
    return tmp_path


def run_hook(monkeypatch: pytest.MonkeyPatch, path: Path) -> HookResult:
    """按 Claude Code 的方式传入 UTF-8 JSON；标准流初始为 GBK，模拟中文 Windows 的管道。"""
    payload = json.dumps({"tool_name": "Edit", "tool_input": {"file_path": str(path)}}, ensure_ascii=False)
    stdout, stderr = io.BytesIO(), io.BytesIO()
    with monkeypatch.context() as patch:
        patch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(payload.encode("utf-8")), encoding="gbk"))
        patch.setattr(sys, "stdout", io.TextIOWrapper(stdout, encoding="gbk", write_through=True))
        patch.setattr(sys, "stderr", io.TextIOWrapper(stderr, encoding="gbk", write_through=True))
        exit_code = hook.main()
        return HookResult(exit_code, stdout.getvalue().decode("utf-8"), stderr.getvalue().decode("utf-8"))


def write_source(path: Path, source: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source, encoding="utf-8")
    return path


def test_remaining_diagnostics_are_fed_back_as_utf8(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = write_source(repo / "agent" / "中文模块.py", BAD_SOURCE)

    result = run_hook(monkeypatch, path)

    assert result.exit_code == 2
    assert "仍有残留问题" in result.stderr
    assert "F821" in result.stderr
    assert "中文模块.py" in result.stderr
    assert result.stdout == ""


def test_clean_file_is_silent(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = write_source(repo / "agent" / "clean.py", "import os\n\nVALUE = 1\n")

    assert run_hook(monkeypatch, path) == HookResult(0, "", "")
    assert "import os" not in path.read_text(encoding="utf-8")


@pytest.mark.parametrize("returncode", [1, 2])
def test_ruff_that_cannot_start_is_reported_as_environment_problem(repo: Path, monkeypatch: pytest.MonkeyPatch, returncode: int) -> None:
    launcher = f"import sys; sys.stderr.write('error: Failed to spawn: `ruff`\\n  cause: program not found\\n'); sys.exit({returncode})"
    monkeypatch.setattr(hook, "UV", [sys.executable, "-c", launcher])
    path = write_source(repo / "agent" / "module.py", BAD_SOURCE)

    result = run_hook(monkeypatch, path)

    # exit 0 时 Claude Code 只解析 stdout 的 JSON，stderr 不会展示
    assert result.exit_code == 0
    assert result.stderr == ""
    output = json.loads(result.stdout)
    message = output["systemMessage"]
    assert output["hookSpecificOutput"] == {"hookEventName": "PostToolUse", "additionalContext": message}
    assert "环境问题，不是代码错误" in message
    assert "docs/development.md" in message
    assert "Failed to spawn: `ruff`" in message
    assert "残留问题" not in message


@pytest.mark.parametrize("directory", ["admin/server", "mcp/server", "deepdoc/server"])
def test_nested_server_directories_are_checked(repo: Path, monkeypatch: pytest.MonkeyPatch, directory: str) -> None:
    path = write_source(repo / directory / "module.py", BAD_SOURCE)

    result = run_hook(monkeypatch, path)

    assert result.exit_code == 2
    assert "F821" in result.stderr
    assert "import os" not in path.read_text(encoding="utf-8")


@pytest.mark.parametrize("directory", ["server", "server/api", "internal"])
def test_root_server_and_internal_stay_excluded(repo: Path, monkeypatch: pytest.MonkeyPatch, directory: str) -> None:
    path = write_source(repo / directory / "module.py", BAD_SOURCE)

    assert run_hook(monkeypatch, path) == HookResult(0, "", "")
    assert path.read_text(encoding="utf-8") == BAD_SOURCE
