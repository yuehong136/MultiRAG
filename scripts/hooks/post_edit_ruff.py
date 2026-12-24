"""Claude Code PostToolUse 钩子：AI 每次编辑 .py 文件后即时 lint + 类型检查。

从 stdin 读取钩子 JSON，提取被编辑的文件路径：
- 非 .py 文件或仓库外的文件 → 直接放行（exit 0）
- 对该单个文件跑 ruff format + ruff check --fix（毫秒级）；排除范围由 ruff 按
  pyproject 的 extend-exclude + force-exclude 判定，这里不另存一份
- 自动修复后仍有残留诊断 → 输出到 stderr 并 exit 2
  （exit 2 会把错误回灌给模型，促使其当场修复）
- ruff 没能运行（多见于新 worktree 的空 .venv）→ exit 0，用 stdout 的 JSON 说明环境问题：
  systemMessage 给用户看，additionalContext 给模型看。exit 0 时 stderr 对两者都不可见，
  exit 2 又会被当成代码错误，见 https://code.claude.com/docs/en/hooks#exit-code-output
- 文件在 mypy 纳管范围内（pyproject [tool.mypy] files/exclude，动态读取零漂移）
  → 追加 dmypy 增量类型检查（daemon 首跑建缓存较慢，之后秒级）；
  类型错误同样 exit 2 回灌。daemon 损坏时 dmypy stop 后重试一次，
  仍失败则放行（fail-open，钩子不因基建故障阻塞编辑）。
- 纳管范围外的文件静默跳过类型检查。

仅作用于单个文件，绝不触发全库扫描。

输入输出一律 UTF-8：Windows 上 Python 默认按 GBK 读写管道，Claude Code 按 UTF-8 解读。
"""

import io
import json
import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

UV = ["uv", "run", "--no-sync"]


def run_tool(*args: str, timeout: float | None = None) -> subprocess.CompletedProcess[str]:
    """在项目环境里运行工具，按 UTF-8 读取输出（dmypy 是 Python 程序，需另行指定它的输出编码）。"""
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    return subprocess.run([*UV, *args], cwd=REPO_ROOT, capture_output=True, encoding="utf-8", errors="replace", env=env, timeout=timeout)


def report_ruff_unavailable(rel: Path, result: subprocess.CompletedProcess[str]) -> None:
    """ruff 没能运行时说明环境问题，同时告知用户和模型，不算代码错误。"""
    detail = " ".join(result.stderr.split())[-300:] or "无输出"
    message = f"ruff 没能运行，{rel.as_posix()} 未经检查；这是环境问题，不是代码错误。多半是当前 worktree 的 .venv 没装依赖，准备方法见 docs/development.md。（退出码 {result.returncode}：{detail}）"
    print(json.dumps({"systemMessage": message, "hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": message}}, ensure_ascii=False))


def in_mypy_scope(rel: Path) -> bool:
    """编辑的文件是否在 pyproject [tool.mypy] 的纳管范围内（files 命中且不被 exclude）。"""
    try:
        mypy_cfg = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")).get("tool", {}).get("mypy", {})
    except (OSError, tomllib.TOMLDecodeError):
        return False
    posix = rel.as_posix()
    roots = mypy_cfg.get("files", [])
    if not any(posix == root or posix.startswith(root.rstrip("/") + "/") for root in roots):
        return False
    return not any(re.search(pattern, posix) for pattern in mypy_cfg.get("exclude", []))


def run_dmypy(path: Path) -> subprocess.CompletedProcess[str] | None:
    """dmypy run 单文件；daemon 损坏（退出码 ≥2）时 stop 后重试一次，超时/仍损坏返回 None。

    dmypy 不支持 pyproject 里的 follow_imports=silent，故命令行覆盖为 normal；
    由此连带报告的 import 图内其他文件的错误在调用方过滤掉，
    对被编辑文件本身的诊断与 CI（silent）完全一致。

    最坏耗时 50+15+50 秒；.claude/settings.json 里钩子的 timeout 要留得比它长，否则输出会被丢弃。
    """
    cmd = ["dmypy", "run", "--", "--follow-imports=normal", str(path)]
    try:
        result = run_tool(*cmd, timeout=50)
        if result.returncode >= 2:  # 0=通过 1=类型错误 ≥2=daemon 异常
            run_tool("dmypy", "stop", timeout=15)
            result = run_tool(*cmd, timeout=50)
        return result if result.returncode < 2 else None
    except subprocess.TimeoutExpired:
        return None


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(encoding="utf-8")
    try:
        payload = json.loads(sys.stdin.buffer.read())
    except ValueError:  # JSONDecodeError 与 UnicodeDecodeError
        return 0

    file_path = (payload.get("tool_input") or {}).get("file_path", "")
    if not file_path or not file_path.endswith(".py"):
        return 0

    path = Path(file_path)
    if not path.is_file():
        return 0
    try:
        rel = path.resolve().relative_to(REPO_ROOT)
    except ValueError:
        return 0  # 仓库外的文件不管

    run_tool("ruff", "format", "--quiet", str(path))
    run_tool("ruff", "check", "--fix", "--quiet", str(path))

    # 自动修复后复查，残留问题回灌给模型
    result = run_tool("ruff", "check", "--output-format", "concise", str(path))
    if result.returncode == 1 and result.stdout.strip():  # 1=有诊断，且诊断在 stdout
        print(f"ruff 在自动修复后仍有残留问题，请修复：\n{result.stdout}", file=sys.stderr)
        return 2
    if result.returncode != 0:  # uv 找不到 ruff、ruff 配置错误等都是 2 且 stdout 为空
        report_ruff_unavailable(rel, result)
        return 0

    if in_mypy_scope(rel):
        dmypy_result = run_dmypy(path)
        if dmypy_result is not None and dmypy_result.returncode == 1:
            # 只回灌被编辑文件自身的诊断（follow-imports=normal 连带的他文件错误滤除）
            own_lines = [line for line in dmypy_result.stdout.splitlines() if line.startswith(rel.as_posix())]
            if own_lines:
                print("dmypy 类型检查未通过，请修复：\n" + "\n".join(own_lines), file=sys.stderr)
                return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
