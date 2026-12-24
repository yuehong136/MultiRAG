<!--
维护说明（Claude Code 加载时会去掉这段注释）：
共用规则写在 AGENTS.md，这里只放 Claude Code 特有的内容。根目录有 CLAUDE.md 时，Claude Code 只经下面的导入读到
AGENTS.md，子目录里的 AGENTS.md 不会自动加载。修改后在新会话里用 /context all 确认两个文件都已加载。
-->

@AGENTS.md

## 仅 Claude Code

- 用 Edit 或 Write 修改 `.py` 后，钩子会自动运行 ruff 修复与格式化，mypy 纳管范围内的文件再跑 dmypy，所以文件内容可能与刚写入的不同。
- 用 shell 改的文件不经过钩子；路径里有 `server` 或 `internal` 目录的文件（包括 `admin/server/`、`mcp/server/`、`deepdoc/server/`）也会被跳过。这些文件自己跑 ruff。
- 钩子只报一行以 `ruff` 开头的提示（Windows 上中文是乱码），后面没有诊断，说明 ruff 没能启动，多见于新 worktree 的空 `.venv`，不是代码有错。
- `.agents/skills/` 供 Codex 使用，Claude Code 不会加载。新增或重命名 Go 标识符时，直接读 [go-naming](.agents/skills/go-naming/SKILL.md)。
