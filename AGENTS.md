# MultiRAG 开发协作规范

用户当次的明确指令优先于本文件、项目 Skills 和其他文档。
实现、版本和命令以当前代码、`pyproject.toml`、[Makefile](Makefile) 与 CI 为准。

## 命令

Windows 开发机通常没有 `make`，这里直接给出各目标实际执行的命令：

```bash
uv sync --group dev --frozen                              # 安装依赖；借用主检出的环境时不要运行
uv run --no-sync ruff check --fix <paths>                 # 限定路径，make fix 会改全库
uv run --no-sync ruff format <paths>
uv run --no-sync mypy                                     # 范围见 pyproject.toml
uv run --no-sync lint-imports                             # 分层依赖契约
uv run --no-sync python scripts/check_async_sync_db.py    # 异步 Session 门禁
uv run --no-sync pytest tests/unit/test_x.py -q
uv run --no-sync python scripts/run_integration.py --suite core --workers 2 -- tests/integration/test_x.py -q
```

- 新建的 worktree 没有依赖，`uv run --no-sync` 只会建出一个空 `.venv`，接着 ruff、pytest 都起不来。先按 [Worktree 与 Windows](docs/development.md#worktree-与-windows) 借用主检出的环境。
- `run_integration.py` 会准备所选文件需要的服务并写报告，缺服务时直接失败。Milvus 不会自动启动。直接用 pytest 跑集成用例时，缺服务只会 skip，不能算通过。
- Windows 上有一批用例在未改动的代码上也会失败。拿同一批文件在基线提交上再跑一遍，比较失败集合，再判断是不是本次引入。

## 工作方式

- 从用户目标和当前上下文确定范围与完成证据，普通的实现选择自行判断。已授权的工作持续到实现、适用验证、回归修复和必要文档都完成；要求运行验收时，实际运行并检查结果。只读审计按审计范围交付。
- 新功能先调研、给方案，用户确认后再写代码。方案说明后端和 Web 各做什么、每个设计选择参照了谁、有哪些取舍、本期不做什么。参照当前主流的开源实现和厂商官方 SDK，不自创体系，也不照搬它们为旧版本保留的兼容逻辑。同时查 RAGFlow 上游的现状，写明以后跟进的合并成本。
- 小修、已确认方案里的后续步骤、账本已写明契约和验收标准的任务、用户点名移植的 RAGFlow 提交，都连续做完，本地编辑、隔离测试和修复本次失败不逐步确认。不确定的地方会改变目标、兼容性或外部影响时才澄清。需要批准的动作先备好具体方案和可审查的结果再问，已有授权不重复索取。
- 开工先看 `git status` 和相关 diff，保留其他任务的改动。格式化、回滚、清理和暂存只涉及本任务的文件。
- 生产操作先查现状、影响和回退方式，遵守用户的只读、暂停与审批边界。
- 修根因，不靠吞异常、伪造成功、削弱断言或放宽门禁换绿。`pyproject.toml` 里的豁免名单（import-linter 的 `ignore_imports`、ruff 的 `ignore`、mypy 的 `exclude`）和 `scripts/async_sync_db_baseline.txt` 只减不增，例外以文件内注释为准；覆盖率下限不下调。质量策略确需调整时单独说明依据与影响。无关的失败只报告，不擅自修复。

## 提交与落地

- 任务分支上可以独立提交。合并进 `main`（Web 仓是 `master`）和推送，都要等用户当次明确说；同意合并不等于同意推送。
- 默认用本地 `--no-ff` 合并落地，标题写 `merge(<scope>): …`，用户要求时才开 PR。多个会话会同时推进 `main`，所以在自己的 worktree 里 `git switch --detach main` 后合并、验证，再用 `git update-ref refs/heads/main HEAD <合并前的 main SHA>` 更新。`main` 已被别人推进时这条命令会失败，重新合并即可。先用 `git worktree list` 看有没有别处检出 `main`，有就改到那里 `git merge --ff-only <合并提交>`。
- 提交标题用 `type(scope): 英文摘要`，有 CHN、EIM、RUN 等任务 ID 时放在末尾括号里，如 `(CHN-P19)`。
- 后端与 Web 的合同一起变时，先推 Web，再把 `.github/consumer-web.json` 指到已推送的提交，最后推后端，否则 consumer 检查取不到那个提交。推送不等于部署，部署顺序按各程序文档。
- Web 仓是公开的。推送前检查待推的提交里有没有密钥、本机路径和账号标识。
- GitHub 没有对 `main` 启用分支保护，CI 失败也拦不住推送。推送后查看这次运行，先用 `gh run view <id> --json jobs` 找到失败的步骤，再判断是不是本次引入：是就修好，不是就写明哪一步、什么原因。
- 交付前停掉自己启动的服务，删除自己创建的测试数据和临时 worktree（先确认没有未合并的提交和要引用的报告），没删的列出来。本机正在运行的服务是否已经用上这次改动，也写清楚。

## 验证

本地按改动范围验证，最终组合由 CI 把关，提交不以全量检查为前提。

| 改动 | 本地验证 |
|---|---|
| 仅文档、注释 | diff、路径、链接，以及与实现是否一致 |
| Python 代码，或影响其行为的配置、依赖 | 改动文件的 ruff、相关单测；按影响面跑 mypy、`lint-imports` 和异步门禁 |
| DB、事务、存储或检索 | 相关文件的定向 integration，独立读回提交结果与失败副作用 |
| 启动流程、路由或健康检查 | 相关端点的鉴权与业务响应，必要时跑 `scripts/smoke.py` |
| Web、SDK、CLI 用到的接口合同（请求参数、响应结构、枚举、错误码、事件） | 受影响的真实消费者；Web 需要跟着改时，同一次交付更新 consumer 固定的提交 |
| `mcp/`、Agent 工具调用、工具报错的类型或文案 | `uv run --no-sync python scripts/check_mcp_compat.py` 和[绑定探针](tests/compat/mcp/README.md) |
| 其他有独立套件的协议或契约，如进程恢复 | 对应专项，通用检查不能代替；见[执行范围](tests/README.md#执行范围) |

- 跨模块、依赖、公共 fixture 的改动，或归因需要时，再扩大范围。用户明确要求离线完整验收或本地合并验收时，对锁定的组合集中跑一次适用全量，中间的修复只做定向验证。
- 除纯文档外，任何改动都会触发全部 CI 检查；`.claude/`、`.agents/` 和模块 README 不算文档。`ci-required` 汇总结果，失败、取消、缺分片或意外 skip 都不算通过，合并前分支的结果也不能代替合并后那个 SHA 的结果。分组与夜间检查见[测试说明](tests/README.md#ci-分层与证据)。
- 同一提交已有通过证据，且检查范围、锁文件、配置、后端和消费者版本都一致时，直接引用，不重跑。正在执行、过时、范围不足或失败的结果不能复用；条件变了只补跑受影响的检查。
- 测试使用隔离资源，不对业务库做破坏性操作。缺少必需环境就报告阻塞，不改成 skip。
- 交付写清提交 SHA（测的是合并结果时写合并后的 SHA）、实际跑了什么及结果、引用的证据、未验证项和环境阻塞。局部通过不称全量通过，没推送的写明 CI 待运行。没有覆盖的生产或真实供应商行为单独列出。
- 审阅多张截图时，先拼成 contact sheet，每格标明文件名、页面或路由、视口，然后只读拼贴图；太多就拆成几张。只有一张图，或某格看不清时，才读原图。

## 按需导航

只读与任务有关的实现、调用方和下表对应的文档。部分 README 很长（模型网关超过 200 KB），先搜标题，再读需要的章节。

| 改动位置 | 先读 / 约定 |
|---|---|
| `api/apps/`（新接口在 `restful_apis/`）、`api/db/services/` | 涉及 DB 或 Session 时读[异步 SQLAlchemy](docs/development.md#异步-sqlalchemy-编码规范) |
| `api/db/*_models.py` | 改表结构时同时新增 Alembic 迁移，`uv run --no-sync alembic heads` 只能有一个 head；[数据库迁移](docs/database-migration.md) |
| `common/app_config.py`、`common/resources.py`、新的进程入口 | [配置与资源](docs/development.md#配置与资源) |
| `core/llm/`、`core/svr/`、`core/graphrag/`、`deepdoc/`、`agent/sandbox/`、`common/data_source/` | 目录内的 README |
| 生图：`common/image_providers/`、`api/db/services/image_*`、`api/media/artwork_*` | [生图](docs/references/image-generation.md)、[画板协议](docs/image-studio/PROTOCOL.md)；厂商接入由平台和网关共用，不在两边各写一份 |
| 创作台：`api/media/studio_*`、`api/db/services/studio_*`、`agent/sandbox/studio/` | [Creative Studio](docs/creative-studio/README.md) |
| 产品技能库 `api/skills/` | [技能资产库](docs/skills/README.md) |
| `api/model_gateway/`、`api/apps/restful_apis/model_gateway_api.py` | [Model Gateway](docs/model-gateway/README.md)；只经 `catalog` 读取模型配置，不依赖 `core/llm` |
| `api/channel*` | [Channel](docs/channel-program/README.md)；按[维护协议](docs/channel-program/PROGRESS.md)更新账本，提交标题带 CHN ID |
| `api/identity*`、`api/web_login/` | [EIM](docs/enterprise-identity-mcp/README.md)；只做当前任务，不扩展相邻任务 |
| `api/run_platform/` | [Run Platform](docs/run-platform/README.md)；只做当前任务，不扩展相邻任务 |
| `cmd/`、`internal/`，或跟进 RAGFlow | 这是持续跟进 RAGFlow 的 Go 实现，尚未部署，生产 Python 不依赖它。规划、移植、验收分别用 `plan-ragflow-batch`、`port-ragflow-commit`、`accept-ragflow-batch`。上游现在只有 Go 源码，适用于生产的能力要同项补齐 Python，需要用户操作或展示时再同项做 Web |
| 测试 | [写测试](docs/development.md#写测试)、[测试说明](tests/README.md) |
| 启动、诊断、部署、MCP | [服务与运行](docs/development.md#服务与运行)、[Docker](docker/README.md)、[MCP](mcp/README.md) |
| 本文件、Skills、派工示例 | [维护协作指令](docs/development.md#维护协作指令) |

容易认错的目录：

- 根目录的 `server/` 已停用，不修改也不引用。`admin/server/`、`mcp/server/`、`deepdoc/server/` 都在使用。
- `workflow/`、`workflow_v2/`、`api/service/` 是仍在提供服务的早期功能。Agent 编排在 `agent/`，新 service 放 `api/db/services/`。
- `api/skills/` 和 `memory/` 是产品功能，与编码工具的 Skills、记忆无关。
- Web 是独立仓，通常检出在同级的 `web` 目录，有自己的 `AGENTS.md`。

## 代码约束

- 新增或修改的 Python 函数写完整的类型注解。`api`、`core`、`deepdoc` 启用了 beartype，注解写错会在运行时抛异常。
- 新 service 使用 `AsyncSession`，对应 handler 用 `async def` + `Depends(get_async_db)`，鉴权依赖也用异步版本。遗留同步链保持请求内事务一致，不为局部修改扩大迁移。
- 本机差异写在已忽略的本地覆盖里（见[配置与资源](docs/development.md#配置与资源)），不为测试改共享配置。不提交密钥，也不在日志里暴露凭据。
- `.gitignore` 会静默忽略一些新文件：`docs/` 顶层的新文件和新目录要先放行，名字里有连续 10 位十六进制字符的文件或目录也会被忽略（Alembic 迁移除外）。新建后用 `git status` 确认能看到。`internal/` 顶层的 `.md` 是本地笔记，不暂存提交。

## 零上下文交接

有任务 ID 时用它定位最新的契约和状态：`CHN` 在 `docs/channel-program/`，`EIM` 在 `docs/enterprise-identity-mcp/`，
`RUN` 和 `H0` 在 `docs/run-platform/`，创作台的 `P` 分期在 `docs/creative-studio/`。
交接写明范围、完成证据、已做工作、待决问题和未入库的事实。
记忆和本地笔记只帮助定位，不能替代当前代码与实际验证。

本文件放跨模块规则，[开发细则](docs/development.md)放按需的工程约定，`docs/<program>/` 放设计、契约和任务状态，
模块 README 放当前行为与排障边界，同一事实只维护一处。上游对照内容的分层见
[CHN-ADR-05](docs/channel-program/DECISIONS.md#chn-adr-05--文档分层入库讲我们的代码本地讲别人的代码)。
