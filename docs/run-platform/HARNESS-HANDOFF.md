# 从两仓主分支接手 Agent Harness

2026-12-23 UTC，V4.3 R1。**九笔业务修复和 H0-05.1 已分别合入本地主线。**
05.1 只在隔离宿主上受理和关闭无外发的运行。生产仍用 v1，两个进程仍有机会重复调用工具。
**05.2 的图执行归属已评审**，已批准并实现 S0 到 S5，当前状态见[进度合同](PROGRESS.md)、[执行合同](EXECUTION.md)和[命令合同](COMMANDS.md)。
05.3 已批准并实现 05.3a 到 05.3d，默认关闭，没有上线，见[试点合同](PILOT.md)。D12 和上线需另行批准。

从 [协作规范](../../AGENTS.md) → [平台入口](README.md) → [设计与原始九笔 SHA](HARNESS-PLAN.md) →
[实际受理合同](ADMISSION.md) → [分期验收](HARNESS-ACCEPTANCE.md) 阅读。
Web 从 `CLAUDE.md` → `AGENTS.md` → `docs/agent-guidance/runtime.md` 的 Client Platform →
`docs/client-platform/CONTRACTS.md` 进入。两仓独立克隆，本文所有命令均在注明的仓库根目录运行。

## 一、先判断是否已有改动

| 位置 | 锁定的合入点与父链 | 当前结论 |
|---|---|---|
| MultiRAG main，原六笔 | `97b1c6621c82539648dcc2e5a3fb9bd06a6e7ca3`。第一父 `37852eabf`，第二父 `d337d94cb`，包含 `d10caa1bf..6083ff8bc` | 动态图、Home、失败重提、原子赋值、失败投影与模型回退。保留六笔原提交 |
| Web master，原三笔 | `607b14f9a8178c24903ea4222b4b8d7e30788371`。第一父 `79fda740`，第二父 `f99f015a`，包含 `3fac78bb..bf9fcf92` | Home、恢复后的会话和列表刷新。整合补丁 `f99f015a78c96b164f1f1238dc540fd4c429f8fb` 收紧状态类型，保留异常分支恢复语义 |
| MultiRAG main，05.1 | `6769ec4b77a252288ba0f65bd1712809d45526d5`。第一父 `fd4c47775` 已含前六笔，第二父 `7b9c421c2` | 组合树 `d1b9e412711ab56bb31be66183e4ad4161c492ed`。只引入隔离受理、迁移、协议、样本与验证。Web 业务代码无变化 |
| Web 文档 | `13a8874e675675f8121443e263a674e9a9fe2366` 接 `8654aabd` | 仅增加跨仓指引。MultiRAG 的交接文档提交用下方命令查询 |

这两组历史均可从完整主分支追溯。无需再合分支、复制本地工作树或逐笔 cherry-pick。
受测组合之后的文档提交不改变受测执行代码。要验证未来的 HEAD，另比对其间的运行输入。

在用户自行推送、Windows 同步后，分仓执行下列 PowerShell 命令。每个祖先判断都必须返回 0。
若失败，先查浅克隆、远端进度和分支名。不能把本地验收当成远程 CI 结果。

```powershell
# MultiRAG main
git status --short --branch
git rev-parse HEAD
foreach ($sha in @("97b1c6621c82539648dcc2e5a3fb9bd06a6e7ca3","6769ec4b77a252288ba0f65bd1712809d45526d5","7b9c421c2254e28d424ded7becc42f072f26df3a")) {
  git merge-base --is-ancestor $sha HEAD
  if ($LASTEXITCODE -ne 0) { throw $sha }
}
git log -1 --format="%H %s" -- docs/run-platform/HARNESS-HANDOFF.md
git diff --stat 6769ec4b77a252288ba0f65bd1712809d45526d5 HEAD

# Web master
git status --short --branch
git rev-parse HEAD
foreach ($sha in @("607b14f9a8178c24903ea4222b4b8d7e30788371","13a8874e675675f8121443e263a674e9a9fe2366")) {
  git merge-base --is-ancestor $sha HEAD
  if ($LASTEXITCODE -ne 0) { throw $sha }
}
git diff --stat 607b14f9a8178c24903ea4222b4b8d7e30788371 HEAD
```

### 05.1 逐笔定位

首笔从 `9a3750c45f97dd7448bf57f1eba35f5ffded80d6` 分出，以下每行的父提交为上一行。
原链与九笔修复分别受验，最后在同一棵树上组合。

| 提交 | 查证入口 |
|---|---|
| `69b268c3fba939ae5ef16d9680124d42ce6ae6ed` | 先冻结 H2a 截止未决、H3a 双向版本差、H4a 主体与 05.2 批准前竞争 |
| `2853068f9aebb76f28766cad41030a8942df281a` | [七张表与约束](../../api/db/run_models.py)、[增量迁移](../../configs/alembic/versions/1adf052be406_run_admission.py) |
| `6956611ab70fa8104583b3eb34d432e00e1698ee` | [命令](../../api/run_platform/commands.py)、[票据](../../api/run_platform/tickets.py)、[首组表单](../../api/run_platform/forms.py)、[样本](../../tests/fixtures/run_platform/v2/admission.json) |
| `ca67c96373502eed33b190f2d4b7927e3a0a25d9` | [来源](../../api/run_platform/canvas.py)、[预约](../../api/run_platform/reservations.py)、[受理](../../api/run_platform/admission.py)、[状态写入](../../api/run_platform/ledger.py)、[保留与关闭](../../api/run_platform/maintenance.py) |
| `3e7b9517b51e88d5e3de23b044e6e6179244a2f9` | [独立 HTTP 工厂](../../api/run_platform/http.py)、[Web 会话授权](../../api/db/services/canvas_run_access.py)。生产应用未注册 |
| `7b9c421c2254e28d424ded7becc42f072f26df3a` | [HTTP 与故障注入](../../tests/integration/test_run_admission.py)、[双进程竞争](../../tests/integration/test_run_admission_competition.py)、[迁移](../../tests/integration/test_run_admission_migration.py) |

本组合的 Alembic 单头为 `1adf052be406`，父级 `b327cd6f8ea4`。另线
[迁移风险记录](../creative-studio/INTEGRATION-20261223.md)中的 `4c97fdb1135b` 未包含在本受测组合。
若后续引入那条迁移，先检查 heads、从各分支旧库升级和空库等价性。禁止在业务库上临时 stamp 或删除修订。
非空试点拒绝直接降级。应先停新写、排空并保持查回和必要保留。没有在共享库上执行迁移。

## 二、哪些检查实际通过

本轮在 macOS arm64 做本地组合验收。下表中嵌套或重复的测试不能相加。
旧失败和负例均保留真实退出码。未在 Windows、线上业务库或真实供应商环境运行。

| 受测对象 | 结果与边界 |
|---|---|
| 九笔合入前后 | 后端从 `9a3750c45` 的单测 1607 过、1 败和 HTTP 721 过、11 败，到 `d337d94cb` 的 1774 过、1 败与 1140 过、10 败。四次均退出 1。原用例没有丢失。`test_agent_model_routing` 的 LLM 传输替身问题随 `6083ff8bc` 消除。`97b1c6621` 保留受测代码及并行文档 |
| 最终组合 `6769ec4b7` | 重新执行扩大的单测和 HTTP，与九笔逐个用例、参数及失败断言位置相同。仅用仓库文件复跑单测 1736 过、1 败，另外 38 项是上次的临时 02A 截断及 02B 纯模型探针，未入库。单测首次缺这两个文件退出 4，补齐同版探针后重跑。HTTP 1140 过、10 败，无新增失败或跳过 |
| 九笔定向回归 | 同输入两次均为单测 600、HTTP 261、表单重提 14 全过，命令各退出 0。表单在 `97b1c6621` 与 `6769ec4b7` 分别记录 34 SSE + 34 JSON，其中 20 次拒绝均未改写 SQL 与副本。额外采集器只记录请求及状态，仓库测试保留业务断言 |
| Web `f99f015a` → `607b14f9` | 整合前新出现两处类型 lint 错误，已修正。完整定向集 Node 561、jsdom 763 通过。合入点 4197 个非 Markdown 条目相同，复跑 Node 253、jsdom 255、严格类型、类型 lint 和 build 均退出 0，lint 留 128 个警告。早期构建后的 Git 短号搜索失败，单独复跑 build 退出 0 |
| Web 真实消费者 | 同一批留存输入分别回放到两次 Web 组合。Canvas 376 条实录与 5 条计数断言、Home 27 条、SQL 历史 496 条含 64 条已恢复，结果一致。这是生产消费代码、jsdom 和原受控记录回放。本次未新开浏览器，原回放材料不随仓库分发 |
| 05.1 单项 `7b9c421c2` 与组合 `6769ec4b7` | 两次各 264 单测，609 集成，均退出 0。后者包括 520 个有序竞争、60 个 HTTP 与故障用例、10 个迁移检查和 19 个建库检查。两次 Ruff 与格式 25 文件、机器契约漂移、异步 DB、9 项依赖约束、mypy 16 / 238 / 9 文件检查均通过 |
| v1 所有权反例 | [现有手工探针](../../tests/manual/agent_resume_ownership.py)在最终组合再次退出 **1**。19 组中 14 组重复、8 组双成功、10 组覆盖，有交集。32 条违反项的案例和原因与前一轮相同。另有历史冷启动收件后 4/4 重复及 2 组未派单暂停对照，本次没有重新跑这两组矩阵。05.1 不能解除 v1 的执行风险 |

### 05.1 的独立读回

每轮两个独立 Uvicorn 进程共用一座临时 PostgreSQL。真实 HTTP 和 Web 会话认证经过实际依赖和授权适配器，
会话工厂定向到隔离数据库。管理员授权和受托服务身份由受控宿主供给。在办和已完成的外发状态用受信数据构造。
无模型、工具、业务发送或 MCP 审批。每轮记录 5116 个 HTTP 结果、979 次独立 SQL 状态读回、136 次请求行读回，
确认 1275 次数据库阻塞。包含进程重启在内，各轮启动和停止各 9 个 API 进程。

- 13 类竞争各交换先后 20 次。原票、同键变参、同组回答、本人和不同主体取消、终态、撤权、到期、封存都按实际锁序判断。
  每轮 184 个过期但未决的 GET 返回 503 和 `retry_lookup`。提交后能查受理，回滚后只有封存提交才确认未用。
- 24 次应答丢失。另对 8 个并发请求在提交前后分别强杀、暂停再继续。通知全部丢失时仍按原票或引用查回。
  无主取消只写一个意图、一个原截止和唯一终态。首次取消观察 7 或 12 对版本 8 均冲突，刷新后原键可用。
  管理权限不授予他人键、回执或正文。不同主体必须各自取键，结果只有一次取消。
- 初测碰到锁升级死锁、越权主体由非法版本识别目标、过早回收已封存但仍绑定活跃 Run 的回执。
  已修复并保留竞争、拒绝及保留边界回归。每轮核对了试点临时库的清理记录。
- 回档测试将部分逻辑快照导入另一座临时库，包括旧 open 世代、缺行和旧状态。依赖**库外宿主**切换可信世代。
  不能据此声称自动发现任意回档、真实切主完成或旧主的外部副作用可回收。

### 十一个留存失败如何定位

| 测试与现场 | 本次能判断的事实和下一步 |
|---|---|
| [模板](../../tests/unit/test_canvas_variable_defaults.py#L124) 1 项 | `test_real_templates_with_legacy_empty_variables_reset[ingestion_pipeline_resume.json]` 在构造期看到 `Extractor.chat_mdl=None`。核对旧模板缺模型字段与运行期默认模型绑定，分开测构造与执行，保留 reset、变量及历史断言 |
| [副本](../../tests/integration/test_agent_runtime_replica.py#L52) 1 + [请求头](../../tests/integration/test_agent_runtime_replica.py#L139) 3 项 | `test_missing_replica_bootstraps_authorized_sql_draft` 与 `test_runtime_question_headers_keep_authenticated_context` 的 `primary-secondary-primary`、`-fallback-fallback`、`None-fallback-fallback`。省略 stream 得到 JSON，原断言寻找 SSE 或 message_end。分测省略、false、true，重新确认授权、字段优先级、上下文和副本 |
| [断连](../../tests/support/agent_completion_close.py#L151) 4 项 | `test_actual_socket_close` 的 `send-finish-{first,continued,published,draft}-openai`。真正断开前绑定已完成但取消键非空。分查 OpenAI 耗尽时的 finally 清理与显式取消的写入顺序、来源和值，当前不能确认唯一写者 |
| [模型开关](../../tests/integration/test_llm_tool_capability.py#L246) 与[凭据](../../tests/integration/test_llm_tool_capability.py#L382) 各 1 项 | `test_save_reload_tool_switch_and_credential_preservation[MiniMax]` 和 `test_instance_credential_patch_rejects_legacy_edit_fields_and_preserves_saved_key` 均在创建阶段返回 400。先核专用 SDK 及测试传输拦截范围，尚不能推断真实供应商或后续保存逻辑有故障 |

这些用例保留原断言和失败状态。未把它们加入跳过列表。扩大回归的旧失败不等于完整 CI 通过。

## 三、在干净检出上复验

下方为 Bash 复验入口。Windows 可在 WSL2 的独立工作区执行，不共享 Windows 虚拟环境或 node_modules。
实测 Python 3.13.14、uv 0.13.10、Node 24.22.3、npm 11.9.0。Windows 原生先读
[平台差异](../../tests/README.md#windows)，无 SIGSTOP 时用 SQL 和传输暂停记录，
不能标成已验操作系统级暂停。原生 PowerShell 需显式展开文件列表，npm 可执行文件用 `.cmd`。
本次只在 macOS 运行，未实测 WSL 或 Windows。

### 后端 · 无业务服务检查

在新环境按项目锁文件准备开发依赖，例如 `uv sync --frozen --group dev`。本次复用预热缓存，
离线同步时加 `--offline --no-install-project`。准备项目要求的本地资产。先查 head，不执行升级。
若继承了 `OTEL_SDK_DISABLED=true`，在专用测试进程清除该变量，否则追踪断言可能不可比较。

```bash
unset OTEL_SDK_DISABLED
uv run --no-sync alembic heads
files=(api/db/db_models.py api/db/run_models.py api/db/services/canvas_run_access.py api/run_platform/{access,admission,canvas,commands,forms,http,ledger,maintenance,reservations,tickets}.py configs/alembic/versions/1adf052be406_run_admission.py scripts/generate_run_platform_schema.py tests/unit/test_db_table_creation_order.py tests/unit/test_run_admission*.py tests/support/run_admission*.py tests/integration/test_run_admission*.py)
uv run --no-sync ruff check "${files[@]}"
uv run --no-sync ruff format --check "${files[@]}"
uv run --no-sync python -m scripts.generate_run_platform_schema --check
uv run --no-sync python scripts/check_async_sync_db.py
uv run --no-sync lint-imports
uv run --no-sync mypy api/run_platform api/db/run_models.py api/db/services/canvas_run_access.py
uv run --no-sync mypy
uv run --no-sync mypy --no-pretty --no-color-output tests/{unit/test_run_admission*,support/run_admission*,integration/test_run_admission*}.py
uv run --no-sync pytest -q --tb=short tests/unit/test_run_{platform*,admission*}.py \
  tests/unit/test_{db_table_creation_order,schema_bootstrap,alembic_upgrade_connection}.py
uv run --no-sync pytest -q --tb=short \
  tests/unit/test_{canvas_routes,assignment_atomicity,agent_completion_async,home_tool_events,deferred_message,canvas_harness,agent_variable_assignment,switch,agent_tool_events,agent_model_routing,canvas_path_reset}.py
```

### 后端 · 隔离集成

先按[服务与隔离](../../tests/README.md#服务与隔离)和[配置](../development.md)准备**全新的**可丢弃服务。
完整私有覆盖文件需显式提供 `postgresql`、`redis`、`minio`、`milvus` 四个 section，使用
`127.0.0.1` 非日常端口，PG 账号有创建临时库权限，Valkey 使用空闲空库。
先确认无环境变量把目标重定向到其他实例，禁止接入开发库或业务库。重跑要用新报告目录。
本次为独立的 PostgreSQL 19、Valkey、MinIO、Milvus 和依赖，不依赖应用现有数据库或 worker。

```bash
: "${MULTIRAG_CONFIG_OVERLAY_FILE:?supply an isolated loopback overlay first}"
test -r "$MULTIRAG_CONFIG_OVERLAY_FILE" || exit 1
export REQUIRE_SERVICES=1 INTEGRATION_NO_TESTCONTAINERS=1
reports=$(mktemp -d) || exit 1
export REST_DOCUMENT_RESOURCE_DIR="$reports/resources"
mkdir "$REST_DOCUMENT_RESOURCE_DIR"
echo "$reports"
uv run --no-sync python scripts/run_integration.py --suite core --workers 0 \
  --report-dir "$reports/pilot" -- tests/integration/test_run_admission*.py \
  tests/integration/test_db_bootstrap.py -q --tb=short
uv run --no-sync python scripts/run_integration.py --suite core --workers 0 \
  --report-dir "$reports/focus" -- \
  tests/integration/test_{home_mcp,canvas_routes,http_assignment_atomicity,agent_model_routing,agent_methods}.py -q --tb=short
uv run --no-sync python scripts/run_integration.py --suite core --workers 0 \
  --report-dir "$reports/guard" -- tests/integration/test_agent_resume_retry.py -q --tb=short
```

按命令分别检查退出码、`junit.xml` 和 `pilot/admission-*/admission.jsonl`。后者由
[双 API 夹具](../../tests/support/run_admission.py)产生，核对进程、HTTP、SQL、阻塞、
答复丢失与退出事件。另看临时库清单中的 `absent`。可用 `-k expired_but_undecided`、
`-k new_cancel_checks` 或 `-k cross_actor_keys` 定向定位，不得拿筛选结果代替未跑的组合。

下面这条[手工负例](../../tests/manual/README.md)必须在另一个专用空 Valkey 库、独立端口及新的输出目录运行。
先设置只指向该组服务的 `H0_V1_OVERLAY`，确认均可销毁。读 `summary.json` 的每条违反项及同名案例的收件记录。
本版退出 1 属已知风险。如果将来退出 0，还要排除工具根本没运行、错误拒绝或测错入口。

```bash
: "${H0_V1_OVERLAY:?supply the disposable v1 overlay first}"
MULTIRAG_CONFIG_OVERLAY_FILE="$H0_V1_OVERLAY" uv run --no-sync python -m tests.manual.agent_resume_ownership \
  --disposable --out "$reports/ownership"
```

<details>
<summary>扩大回归的精确仓库文件集，预期仍有上述 1 + 10 项失败</summary>

沿用上面的隔离设置。两条命令分别运行，保留两个非零退出码。

```bash
unit=(
  tests/unit/test_llm_model_retry.py
  tests/unit/test_llm_tool_reasoning_history.py
  tests/unit/test_llm_empty_choices.py
  tests/unit/test_llm_generation_config.py
  tests/unit/test_llm_clean_conf_whitelist.py
  tests/unit/test_llm_request_context.py
  tests/unit/test_llm_stream_reasoning_content.py
  tests/unit/test_llm_tool_decorator.py
  tests/unit/test_llm_tool_sdk_contract.py
  tests/unit/test_minimax_group_id.py
  tests/unit/test_cohere_chat_routing.py
  tests/unit/test_agent_observation_privacy.py
  tests/unit/test_think_stream_parser.py
  tests/unit/test_sandbox_tool_arguments.py
  tests/unit/test_mcp_tool_binding.py
  tests/unit/test_openai_catalog_verification.py
  tests/unit/test_add_llm_probe_diagnostics.py
  tests/unit/test_mcp_tool_call_conn_compat.py
  tests/unit/test_llm_usage_accounting.py
  tests/unit/test_agent_model_only.py
  tests/unit/test_agent_history_window.py
  tests/unit/test_agentbot_structured_output.py
  tests/unit/test_prompt_jinja_sandbox.py
  tests/unit/test_chat_model_thinking_policy.py
  tests/unit/test_dialog_langfuse.py
  tests/unit/test_llm4tenant_langfuse.py
  tests/unit/test_langfuse_sessions.py
  tests/unit/test_cv_video.py
  tests/unit/test_cv_image_normalization.py
  tests/unit/test_log_sanitize.py
  tests/unit/test_canvas_path_reset.py
  tests/unit/test_agent_variable_assignment.py
  tests/unit/test_canvas_harness.py
  tests/unit/test_agent_tool_events.py
  tests/unit/test_canvas_execution_logging.py
  tests/unit/test_agent_iteration_aliases.py
  tests/unit/test_switch.py
  tests/unit/test_agent_completion_aggregation.py
  tests/unit/test_agent_completion_async.py
  tests/unit/test_canvas_file_refs.py
  tests/unit/test_canvas_variable_defaults.py
  tests/unit/test_canvas_at_split.py
  tests/unit/test_variable_assigner_list_removal.py
  tests/unit/test_agent_run_usage.py
  tests/unit/test_llm_tool_capability_config.py
  tests/unit/test_agent_chat_template_kwargs.py
  tests/unit/test_agent_tool_attachment_output.py
  tests/unit/test_agent_model_routing.py
  tests/unit/test_agent_scientific_tools.py
  tests/unit/test_agent_tool_result_contract.py
  tests/unit/test_deferred_message.py
  tests/unit/test_canvas_routes.py
  tests/unit/test_home_tool_events.py
  tests/unit/test_assignment_atomicity.py
  tests/unit/test_customer_service_template.py
)
http=(
  tests/integration/test_canvas_dag_dependencies.py
  tests/integration/test_agent_runtime_replica.py
  tests/integration/test_agent_runtime_completion.py
  tests/integration/test_agent_completion_close.py
  tests/integration/test_agentbot_structured_output.py
  tests/integration/test_canvas_path_reset.py
  tests/integration/test_llm_tool_capability.py
  tests/integration/test_deferred_message.py
  tests/integration/test_agent_methods.py
  tests/integration/test_delta_model_consumers.py
  tests/integration/test_canvas_routes.py
  tests/integration/test_home_mcp.py
  tests/integration/test_agent_resume_retry.py
  tests/integration/test_http_assignment_atomicity.py
  tests/integration/test_agent_model_routing.py
  tests/integration/test_customer_service_template.py
)
uv run --no-sync pytest -q --tb=short --junitxml="$reports/unit.xml" "${unit[@]}"
uv run --no-sync python scripts/run_integration.py --suite core --workers 2 \
  --report-dir "$reports/http" -- "${http[@]}" -q --tb=short
```

</details>

### Web · 现有消费者

依据 Web 的 `AGENTS.md` 和 `README.md` 在新目录运行 `npm ci` 并确认项目补丁生效。
本轮在隔离目录使用同一锁定依赖树，未借用主工作面的锁文件修改。下列命令按合入点的 22 + 22 个文件复验。
本批没有 05.1 页面或需要启用的生产开关。

```bash
npm run lint:typed
npm run typecheck:agent-strict
npm run build
```

<details>
<summary>两组 Web 测试的完整选择器</summary>

```bash
node_files=(
  src/lib/streaming/__tests__/agent-timeline.test.ts
  src/lib/streaming/__tests__/answer-reducer.test.ts
  src/lib/streaming/__tests__/structured-chat-reducer.test.ts
  src/lib/streaming/__tests__/structured-chat-stream.test.ts
  src/lib/streaming/__tests__/transport.test.ts
  src/pages/agent/adapters/__tests__/adapters.test.ts
  src/pages/agent/adapters/__tests__/list-error-status.test.ts
  src/pages/agent/adapters/__tests__/message-memory-operations.test.ts
  src/pages/agent/explore/__tests__/utils.test.ts
  src/pages/agent/features/log-detail/__tests__/session-recovery.test.ts
  src/pages/agent/features/log-detail/__tests__/use-log-detail.test.ts
  src/pages/agent/features/runtime-workbench/__tests__/runtime-lifecycle.test.ts
  src/pages/agent/features/runtime-workbench/__tests__/runtime-stream.test.ts
  src/pages/agent/features/runtime-workbench/__tests__/utils.test.ts
  src/pages/agent/features/runtime-workbench/__tests__/wait-messages.test.ts
  src/pages/agent/features/trace-workbench/__tests__/trace-workbench.test.tsx
  src/pages/agents/log/hooks/__tests__/use-agent-log-export.test.ts
  src/pages/agents/log/hooks/__tests__/use-agent-log-list.test.ts
  src/pages/home/utils/__tests__/answer-status.test.ts
  src/pages/home/utils/__tests__/chat-reference-helpers.test.ts
  src/pages/home/utils/__tests__/home-context.test.ts
  src/pages/home/utils/__tests__/home-request.test.ts
)
dom_files=(
  src/components/chat/__tests__/run-timeline.test.tsx
  src/pages/agent/explore/__tests__/cancellation.test.tsx
  src/pages/agent/explore/__tests__/execution-contract.test.tsx
  src/pages/agent/explore/__tests__/session-chat-page.test.tsx
  src/pages/agent/explore/__tests__/session-selection.test.tsx
  src/pages/agent/explore/__tests__/stream-ownership.test.tsx
  src/pages/agent/features/runtime-workbench/__tests__/deferred-message.test.ts
  src/pages/agent/features/runtime-workbench/__tests__/runtime-events.test.ts
  src/pages/agent/features/runtime-workbench/__tests__/runtime-tool-calls.test.ts
  src/pages/agent/features/runtime-workbench/__tests__/runtime-transcript.test.ts
  src/pages/agent/features/runtime-workbench/__tests__/task-cancellation.test.tsx
  src/pages/agent/features/runtime-workbench/components/__tests__/runtime-progress.test.tsx
  src/pages/agent/features/runtime-workbench/components/__tests__/runtime-timeline.test.tsx
  src/pages/agent/features/trace-workbench/__tests__/trace-diagnostics.test.tsx
  src/pages/agents/log/components/__tests__/session-list-pane.test.tsx
  src/pages/home/components/__tests__/answer-status-notice.test.tsx
  src/pages/home/components/__tests__/home-mcp-controls.test.tsx
  src/pages/home/hooks/__tests__/use-home-chat-local-threads.test.tsx
  src/pages/home/hooks/__tests__/use-home-chat-outcome.test.tsx
  src/pages/home/hooks/__tests__/use-home-chat-references.test.tsx
  src/pages/home/hooks/__tests__/use-home-chat-stream.test.tsx
  src/pages/home/hooks/__tests__/use-home-retry.test.tsx
)
node_modules/.bin/tsx --tsconfig tsconfig.app.json --import ./scripts/node-test-register.mjs \
  --test --test-concurrency=3 --test-force-exit --test-timeout=30000 "${node_files[@]}"
node_modules/.bin/vitest run --maxWorkers=3 "${dom_files[@]}"
```

</details>

## 四、下一次批准前要决定什么

1. 先读[图执行责任与样本](HARNESS-PLAN.md#052-前的必决项)。分开记录普通 Go 同步、两个实际图故障、
   SDK 和框架升级、排障及退役的投入。按 `47e831a79` 同一份已保存 DSL 分辨显式依赖、纯模板引用与未选分支。
   不得先建设第二套通用恢复再决定是否引入图库。
2. 05.2 要证明 owner、代次、审批责任、整批实参、唯一发送许可、旧入口隔离、未知结果和迟到收据。
   [批准前竞争](ADMISSION.md#验收清单)要区分撤回和进程死亡，观察者不能接管。
   G08 不依赖 D12。05.3 再验正式入口、断线、浏览器、迁移混部与发布。
3. [来源与同步](HARNESS-COVERAGE.md)以 Go 实际消费者和独立 Harness 两条路径为准。
   专项没有移动普通派发或验收游标、补签旧批次、修改 consumer pin，也没有迁移 Studio 或技能领域权威。
   常规跟进若已推进，以仓库新记录为准，不倒退。
4. 此次未运行全量远程 CI、线上变更、真实 MCP 审批与外部派发、HA、跨版本发布、生产性能或新浏览器验收。
   不要把分支包含性、旧样本回放或隔离受理当作上线批准。
