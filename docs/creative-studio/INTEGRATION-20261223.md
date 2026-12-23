# 合并前检查记录 · 2026-12-23 UTC

[返回创作平台](README.md) · [数据库迁移](../database-migration.md) · [Canvas 与 Harness](../run-platform/HARNESS-PLAN.md)

用于换机前核对两仓内容。**只检查了本地提交图、补丁和迁移脚本。** 本页不记录远端已推送、用户已经决定采用的分支、最终合并结果或数据库已升级。合并人请把最终两仓 SHA、实际分支名、迁移 head 和测试记录交给 Windows 接手者。旧分支即使仍在列表中，也可能已用其他提交引入。

## 先处理两件事

1. **保存各工作树里的修改**。检查时 Web `master` 的 `package-lock.json`、`src/locales/ko-KR/status.ts` 有未提交变化。Web 的 R0–R11 还改了同一统计文件，包含上述三个计数及其他变化。等合并后的实际词条确定，再核对韩语统计和锁文件。后端 R0–R11 工作树当时也有未提交的 Milvus、模型目录和测试修改。分支合并和推送都不会携带这些工作区内容。由各修改者判断哪些要提交。
2. **复核 Alembic 是否只有一个 head**。以当时两个后端候选合在一起的脚本调用 Alembic，已复现 `get_current_head()` 因多个 head 失败。两支各自都能和主线自动合并。单独看 Git 冲突会漏掉此问题。

## 当时的候选

基线为 MultiRAG `main` 的 `97b1c6621`、Web `master` 的 `607b14f9`。下表是当时所有未成为各自 HEAD 祖先的本地分支。使用 `git merge-tree --write-tree --name-only` 将每支与固定基线分别比较，在临时对象目录完成。计数按冲突**路径**，没有推演全部合并次序。分支前缀均为 `codex/`。

| 仓库与分支 | 当时的提交 | 冲突路径数 | 合并时要核对 |
| --- | --- | ---: | --- |
| MultiRAG · `cairvo-r0-r11` | `d2a472fc4` | 0 | 登记模型、解析、文档存储及 P3 配音变化。与 Web 成对验收，重查 SDK 锁文件和下方迁移。 |
| Web · `cairvo-r0-r11` | `2fa61c2e` | 0 | 同步模型选择、语音目录、场次请求与回执，以及多语言统计。保留 P10A 最后的源骨架焦点、接触证据跳转和回归。 |
| MultiRAG · `h0-05-1-run-admission` | `6956611ab` | 0 | H0-05.1 隔离受理与等待试点，带独立迁移。若采用，按该提交的 `docs/run-platform/ADMISSION.md` 核对。尚不能据此把创作任务切到通用执行器。 |
| MultiRAG · `go-1.25-excelize-partial` | `83a2b35ab` | 2 | `go.mod` 和 `go.sum`。比较当前 Go 工具链、Excelize、gRPC、OTLP 依赖图与可观测性回归，保留已生效的更新。 |
| MultiRAG · `python-sdk-v1` | `ed38de7f4` | 57 | 涉及 REST、SDK、MCP、路由注册、CI 等。逐项对照现行调用方和业务响应，先判断是否已有替代实现。整支覆盖可能恢复旧接口。 |
| Web · `web-http-home-fixture-20261108` | `89997da1` | 7 | `git cherry` 两项均为 `-`。逐一比较稳定补丁 ID，`958f17c9` 对应主线 `929a9965`，`89997da1` 对应 `98c89d23`。建议先验证普通 HTTP 下的 UUID 和浏览器夹具，避免重复引入旧实现。 |

`git cherry` 衡量补丁等价性。它不能发现全部重构、压缩合并或后来被回退的行为。冲突数为零也没有验证接口、配置、锁文件、数据库和消费者。未列为候选的本地分支，检查时其 tip 已在各自主线的提交历史内。

## 两条迁移如何相交

```text
b327cd6f8ea4  Studio P6
├─ f4e38281c95a  document_parse_requests
│  └─ 4c97fdb1135b  dataset_retirement
└─ 1adf052be406  run_admission
```

从三个提交的 `configs/alembic` 提取文件到临时目录，校验重名文件相同。基线 95 份修订，两个候选分别为 97、96 份。合在一起共 98 份，`ScriptDirectory.get_heads()` 返回 `1adf052be406` 和 `4c97fdb1135b`。[启动检查](../../api/db/schema_bootstrap.py)调用 `get_current_head()` 要求单头。检查期间没有连接业务数据库。

- 在**最终组合**重新运行 `uv run --no-sync alembic heads`。若已有合并修订且只剩一个预期 head，核对父链，不再增加同样的修订。只采用其中一支时同样按实际父链判断。
- 如果两个分支都采用且仍为上图双头，由负责合并的人核对 DDL、依赖和回退保护。两边没有互相依赖或命名冲突时，新增一条明确引用两端的 Alembic 合并修订。保留已经发布或运行过的父修订。不得靠删迁移、直接改版本表、改为接受任意多头或强制 stamp 让启动检查通过。
- 按[迁移指南](../database-migration.md)和[集成测试说明](../../tests/README.md)在隔离环境验证空库初始化、共同父版和两个旧头各自升级、重复启动、非空保留及回退保护。至少检查候选带入的 `test_run_admission_migration.py`、`test_dataset_retirement_migration.py`、`test_document_parse_requests.py`，另验最终合并点和正常 API 启动。此记录未执行迁移。

## 推送前与换机后的检查

在每个仓库分别运行。先确认目录和实际目标分支。`git remote show -n` 只使用本地信息，远端默认分支与目标分支需由合并人确认。下方命令不改变工作区。

```sh
git status --short --branch
git worktree list
git remote show -n origin
git branch --no-merged HEAD
git log -1 --format="%H %s"
git diff --stat
git diff --cached --stat
```

对每个仍有工作区的候选另跑 `git -C "<工作树目录>" status --short --branch`。用 `git log --left-right --cherry-mark --oneline HEAD...<候选>`、`git diff --name-status HEAD...<候选>` 和 `git cherry -v HEAD <候选>` 查看缺口。只在对象存在时执行这些比较。浅克隆、被删除的远端分支或只推送了合并结果，都可能让候选不可见。

本次 Studio 源码基准为 MultiRAG `1fa29d695` 和 Web `b1a6751b`，对应文档为 `37852eabf` 和 `79fda740`。正常保留父链时用 `git merge-base --is-ancestor <基准> HEAD` 检查。返回 0 表示包含该提交，1 表示不在父链，其他错误先排查对象与仓库。对压缩合并、变基或拣选，比较最终内容并重跑相关测试。两仓各自记录结果。

| 交接时补录 | MultiRAG | Web |
| --- | --- | --- |
| 目标分支与确认已推送的完整 SHA | 待合并人确认 | 待合并人确认 |
| 采用、等价、暂缓的分支及原因 | 待确认 | 待确认 |
| 合并后检查与 CI 链接 | 单一 head、迁移路径、HTTP、模型与 SDK | 锁文件、i18n、构建、浏览器与真实接口 |
| Windows 实际拉取与验证 | 待 Windows 读回 | 待 Windows 读回 |

后续的提交或合并如已改变上述事实，保留这份带日期的快照，按最终提交另记结果。
