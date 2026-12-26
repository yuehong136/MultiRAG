# Agent Harness 与 Canvas 持久执行计划

> 2026-12-23 · V4.3 R1 项目版。含九笔已合入修复与 H0-05.1 隔离实现，后续内容仍待决策。
> [交接与复验](HARNESS-HANDOFF.md)记录基线、合入点与证据。实施状态见[路线图](ROADMAP.md)，
> 已生效的约束见[决策](DECISIONS.md)与[契约](CONTRACT.md)。

## 交接起点

下一位维护者先判断一件事。**同一张待填表单被两个进程同时提交，或工具收到请求后进程重启，会不会再次调用工具？**
v1 仍可能重复执行。**H0-05.1** 在隔离 API 和同一 PostgreSQL 主库内验证一次受理、一次等待消费与无主关闭。
该保证止于稳定点。工具发送前的唯一许可、结果未知时的对账、旧入口隔离和对外接入由后来的 05.2、05.3 实现，状态见[试点合同](PILOT.md)。
工具循环简化 D12 独立决策。**在 05.2 写通用图恢复代码前，必须先裁定哪些能力交给图执行器。**

| 要找的内容 | 从这里开始 |
|---|---|
| 下一步能做什么、现有代码在哪 | [两仓核验](HARNESS-HANDOFF.md)、本文的提交链和分期 |
| 哪一层可以复用，如何决定是否引入 LangGraph | 本文的职责边界、分支反例和六个月成本对照 |
| 如何判定表单只消费一次，取消、丢包和恢复怎样验 | [H0-05 事务、协议与 G01–G23 验收](HARNESS-ACCEPTANCE.md) |
| 既有专项覆盖哪些能力，哪些仍待核实 | [74 项能力索引](HARNESS-COVERAGE.md) 与 [现有项目映射](../enterprise-identity-mcp/RAGFLOW_PORTING_MAP.md) |

### Windows 与 Claude Code

1. 在 MultiRAG 仓库根目录打开项目。读 [CLAUDE.md](../../CLAUDE.md) 引入的 [AGENTS.md](../../AGENTS.md)，
   再读本文、[路线图](ROADMAP.md) 和受影响模块。按需在另一个工作目录打开 Web 仓库。
   文内 `web/` 表示该仓库的根，`ragflow/` 表示上游仓库的根，均不要求固定盘符或相邻目录。
2. 分别记录本机分支、完整 HEAD、工作区差异、锁文件以及已安装的 SDK 版本。先确认本机实际有哪个提交。
   示例在 PowerShell 中按仓执行，只读，不切分支、不拉取、不运行服务。

```powershell
# 在 MultiRAG 仓库
git --no-optional-locks status --short --branch
git rev-parse HEAD
git diff --stat
git diff --cached --stat
git --no-lazy-fetch cat-file -e "6083ff8bc8f83f69e54dd08770d9a6403f80ecac^{commit}"
# 仅在上条成功时检查候选父链
git log --first-parent --format="%H %P %s" d10caa1bfd18cfc49488e80332d24b6afe636354..6083ff8bc8f83f69e54dd08770d9a6403f80ecac

# 在 Web 仓库
git --no-optional-locks status --short --branch
git rev-parse HEAD
git --no-lazy-fetch cat-file -e "bf9fcf928f13f7a8b099ff08494d57a2fbd4509c^{commit}"
# 仅在上条成功时检查候选父链
git log --first-parent --format="%H %P %s" 3fac78bb38fefffd6acc760a4fd98ea118ac1c9a..bf9fcf928f13f7a8b099ff08494d57a2fbd4509c
```

3. 两仓都需要完整历史。用[交接中的祖先检查](HARNESS-HANDOFF.md)确认实际包含，不能只看对象存在。
   浅克隆、仓库选错或主分支尚未同步时先标记缺证据。无需本机候选分支、历史报告或其他会话。
4. 按当前树确认真实入口。核对最新授权和[路线图](ROADMAP.md)，防止在两台机器重复实施同一片。
   新的实现任务需明确批准范围。
   批准后按 [开发细则](../development.md) 和 [测试说明](../../tests/README.md) 在隔离环境验证。
   不沿用原机器的虚拟环境、绝对路径、缓存、开发库或未提交修改。报告注明 Windows 原生、WSL 或容器。

### Claude Code 首轮请求示例

> 先读 AGENTS.md 和 docs/run-platform/HARNESS-PLAN.md 及其验收、能力索引。
> 读 HARNESS-HANDOFF.md，列两仓 HEAD、历史包含性、05.1 已验证的保证和仍待验证的边界。
> 按 47e831a79 的图例区分显式依赖与模板引用，给出 05.2 图执行分工、切片顺序和失败判据。
> 未获新的实现授权前不改代码、不合并、不动服务和逐 Git 记录。

## 基线与候选

V4.3 核查点为 MultiRAG `1fa29d695397401ccb6fda5b0d429e481f121566` 和 Web
`df297c67005673afaa028204be5cd0aa402531d1`。这些是历史定位点，后续以实际 HEAD 为准。
已合入后端的 01A `de6ef4ffc` 处理静态图与批前依赖，01B `d5a3b8867` 处理共享流和并行结果，
LOG `0ff59cef1` 处理诊断脱敏，02A `570754ae8` 处理模型重试与截断，02B `d10caa1bf` 处理不带工具的辅助请求。
04 的纯模型问题并入 02B。Web 01B 已到 `3fac78bb3`。保留相应回归。

下列两条链在原核查点尚独立。现已整体进入 MultiRAG main `97b1c6621` 与 Web master `607b14f9`。
每组第一笔的父提交为上方命令中的范围左端，后续每笔以上一行为第一父。
Web 另含整合时的状态类型修正 `f99f015a`。保留每一笔供定位，不再逐条应用。

| 仓库与范围 | 已合入的原始 SHA | 需要保留或复核的内容 |
|---|---|---|
| 后端 01C | `b1eee312c156397d658d018cdd612b75e800891b` | 活动路径汇合、循环、表单和异常分支 |
| 后端 03 | `13677635fcafb4d6b5488aaba09cd7fd5c65f63c` | Home 工具会话、真实调用 ID 和零调用收尾 |
| 后端 05 | `168ee9a85e515311f18b37c38e4b778eaf6817d1` | 已执行后继的失败表单重提保护及竞争探针，持久执行权仍缺 |
| 后端 06 | `c0dff550cb80bdc34a9607637ad4e51a24235467` | 同批赋值隔离、冲突与变量别名 |
| 后端 01C | `ae6ae3bd2ecfac5755066d5c0b30df7bfeecd956` | 模型失败、异常转向与安全终帧 |
| 后端 01C | `6083ff8bc8f83f69e54dd08770d9a6403f80ecac` | 注册视觉模型失败与文本回退测试 |
| Web 03 | `69f43f254fe173fea373afb59c1dd8ab721463f7` | Home 同名工具、空结果与当前访问历史 |
| Web 01C | `7b4921bf8aee3015e6072d89159ad5c6749b48df` | 局部节点失败与整轮结果分开 |
| Web 01C | `bf9fcf928f13f7a8b099ff08494d57a2fbd4509c` | 完成及重试后刷新会话列表 |

原受控组合中，单进程保护覆盖 14 组、68 次 HTTP 请求。另有 19 组竞争，14 组出现重复工具调用，
8 组双成功、10 组结果被覆盖，三类有交集。4 组带动作的冷启动均观察到调用从 1 次增到 2 次，另有 2 组纯暂停对照。
这说明末端写入保护无法阻止前面已发生的调用。原组合单测 1774 通过、1 失败，HTTP 1140 通过、10 失败，
两条命令都退出 1。上述数字是历史问题定位依据，不是当前树的通过证明。跨机缺原始报告时需重新取证。

## 真实入口与责任人

| 入口 | 核查路径 | 计划中保留的业务行为 |
|---|---|---|
| 草稿、发布及已有会话 | [agent_api.py](../../api/apps/restful_apis/agent_api.py) 的 `save`、`run`、`exp_agent_completion` → [canvas_service.py](../../api/db/services/canvas_service.py) → [agent_execution_service.py](../../api/db/services/agent_execution_service.py) | 首次草稿与后续 session 解析到同一历史，绑定可信来源及冻结版本。保存新草稿不能切换已暂停的图 |
| SQL 与副本 | [api_service.py](../../api/db/services/api_service.py) 的 `append_message`、[CanvasReplicaService](../../api/apps/services/canvas_replica_service.py) | v2 受理和完成需加入调用方事务。副本按已提交的版本刷新，旧失败不能覆盖新结果 |
| 图和事件 | [Canvas._run_impl](../../agent/canvas.py)、[活动路径](../../agent/multibranch.py)、[CanvasRecorder](../../agent/harness.py) | 区分 Begin 可达、活动分支、等待及故障。离线回放不执行工具，不用 trace 恢复业务 |
| 工具与 Home | [ChatAgentAdapter](../../api/apps/llm_app.py) → [LLM](../../agent/component/llm.py) → [LLMBundle](../../api/db/services/llm_service.py) → [模型工具循环](../../core/llm/chat.py) | Home 的 CanvasMock 跳过完整图调度。按真实绑定、调用身份和结束原因计量，换图不自动改善 Home |
| 审批与成果 | [MCP 交互](../../api/identity/mcp_interactions/tool_gate.py)、[EIM](../enterprise-identity-mcp/README.md)、[P8](../skills/P8-SKILLS-HARNESS.md)、[Studio](../creative-studio/README.md) | 原领域拥有委托、审批、命令、收据、预算和成果版本。沿用专业编辑与采用流程 |
| 其他写入口 | SDK、bot、分享、调试、OpenAI 兼容、Webhook、Channel、reset、删除、附件及后台发布 | 同一历史或外部效果的写入口只能受控接入、只读或拒绝。不得通过 v1 回退重启同一请求 |

## 计划与批准边界

当前 [领域模型](../../api/run_platform/domain.py)、[事件投影](../../api/run_platform/events.py) 与
[模式定义](../../api/run_platform/schemas.py)仍是协议核心。按 [ADR-14](DECISIONS.md#run-adr-14--无发送受理试点)
先用 Canvas UserFillUp 验证了 F1b/F2 的必要子集。Dialog 仍需独立验证，完整 F3–F5、桌面与 Channel 均未启用。
下表为初始预算，不能据此倒推实际工时。

| 范围 | 目标和停止点 | 计划人日 |
|---|---|---:|
| **05.1 隔离子集已验证** | 两 API、同一历史、一次消费、原票查回、封存、无主取消。见[范围与限制](ADMISSION.md)。禁止实际外发 | 10–16 |
| **05.2 执行和收尾** | 先通过下节的职责评审。用独立 worker、投递、代次、检查点、受控命令、原域回执与限权收尾者验证接管。G08 独立必验 | 16–27 |
| **05.3 正式入口与界面** | 在 05.1 合同冻结后准备消费者，和 05.2 组合验证。覆盖 REST、SSE、浏览器、旧入口、混部与真实断线。仅试点范围可作结论 | 9–17 |
| **D12 独立选型** | 先做原状和轻量化隔离对照。另审框架接入、依赖升级、候选合验、切流和删除旧路径 | 初筛 3–6 |

05 合计预留 35–60 人日，属于评审估算。共用设施只计一次，图专用部分在 05.2 前拆估。未含生产迁移、真实供应商验收或运维。
具体决策 D1–D11、事务边界、验收与回退见 [验收设计](HARNESS-ACCEPTANCE.md)。各片和 D12 可分别批准。

## 05.2 前的必决项

在编写通用检查点、恢复、重入或调度代码之前，先交一张职责表。逐项列出当前实现、拟接管方、
能删除的代码、仍需维护的适配、一次性成本、后续成本、回退方式和证据。评审时按以下边界逐项裁定。

| 唯一责任方 | 应承担的工作 | 防止重复建设的约束 |
|---|---|---|
| Run Platform | 身份、请求与等待的一次消费，执行者与代次，发布权、取消、事件、事务 outbox 和恢复指针 | 复用现有状态机与数据库。禁止另建 Canvas worker 群、审批系统或第二套会话事实 |
| 原业务域 | 授权、真实命令唯一性、最终发送、目标幂等、回执、对账和撤销 | 图任务完成不能充当收据。未决动作不得靠换 Run、工具名或键重发 |
| Canvas 适配 | DSL 校验、分支意图、依赖、变量与共享引用、表单和历史兼容 | 允许编译时转换。业务预检要在同批任何节点开始前完成，检查顺序与最终输出一致 |
| 单一图执行器 | 计算就绪任务、并行汇合、子图、循环重入、中断、任务写入与恢复 | 现有 Canvas 或经验证的 LangGraph 接手。每次执行只有一份可写图进度。换库后仍需在运行时重算整套就绪队列则止步 |
| 模型与工具层 | 保留 Base、LiteLLMBase、LLMBundle、SDK、工具会话和 MCP。拆清解析、一次模型请求与整轮控制 | 禁止新增模型注册表、通用消息总线或第二个工具派发器。框架层不得重放已派工具 |

**决策结果应当可执行。** 若保留 Canvas，只补试点必需的进度和恢复，列出下一次重评条件。
若有意改用 LangGraph，先以公开接口对照一个真实图族。记录执行器和语义版本，以受信 Run、子图、
代次、检查点和写集合定位恢复，主库只发布校验通过的不可变进度引用。晚到的任务写入不能改变已发布分支。
不能假设第三方 saver 与 SQLAlchemy 的业务写入同事务。需要私有补丁、自写完整 saver、双写可变历史或按最新线程猜恢复点时停止。
证据不足时保留现状，暂缓可替代的通用设施。平台必需的执行权与原域防重始终独立。

### 两个能改变结论的图样本

**分支依赖差异，跟进标识 `47e831a790b51f952f18ed3167320594cbe0631d`。** 在普通 Switch 的同一层保存
`S → A`、`S → B`、`A → B`。S 只选 B，B 的 `upstream` 明确包含 A，且 B 使用 A 的输出。
本地 [Go 分支处理](../../internal/agent/canvas/multibranch.go) 的 `branchTargetDependencies` 会把同组声明的前驱加入选择集。
已合入的 Python 01C 中，[`MultiBranch._successors`](../../agent/multibranch.py) 读取 `_next`，`Canvas._run_impl` 在批前检查引用已完成。
Web 的 `src/pages/agent/operators/serializers.ts` 分别保存条件目标与图连线。存在静态差异，尚未证实生产缺失。

1. 从真实编辑器保存并回读，再用相同 DSL 从 API 预置。先比较 graph、components、条件目标、上下游和执行快照，
   然后比较 Go、生产 Python、候选及获准的图库对照。记录所选分支、开始顺序、实际调用数、输入来源、结果及事件。
2. 正例用只读 A。若合同要求补选，须证明 A 先完成、B 只读本轮结果且各执行一次。若业务明确不允许补选，
   必须记录偏离理由并在执行前明确拒绝。只有模板引用、未连接草稿、另一条异常路径均不能隐式激活 A。
3. 加入循环换路、暂停恢复和有外部效果的 A。选中依赖不授予执行权限，未获许可时实际外发为零。
   未查清前不得默认补跑，不能只靠静态多前驱等待或串行化全部节点通过。

**并行一成一败。** 同一步内 A 成功、B 失败，持久化后换进程恢复。分别覆盖 A 的合法结果已发布、
任务写入尚未发布、旧代晚写、A 含已发送但结果未知的动作。把继续当前运行和从较早检查点回放分成两组。
前者追踪成功任务及其待提交写入能否复用，后者验证不会把回放当成新的业务授权。离线回放禁止真实外发。
分别统计可复用的成功任务、实际重算、许可与外发，不能用一组结果推断另一组。
库能保留已完成任务、且团队能移除相应调度和恢复逻辑时计入收益。若暂停节点从头运行，等待前只做可重入准备，
已完成动作读原收据。恢复时不能重选另一条路或重复应用表单答案。

## D12 选型和长期维护

**先试轻量方案。** 现有 `_ToolRun` 已共享历史、派发、批次预检与回收。
让 `async_chat_with_tools` 与 `async_chat_streamly_with_tools` 共享一份轮次、预算、重试、总结和结束决策。
保留非流式完整请求与流式真实增量、背压、关闭和用量。已公开内容不能整轮重放，已完成的工具结果按声明顺序只追加一次。
若仍有两份控制决定、出现额外转换或第二位维护者排障更慢，允许保留原状。

**每次只换一个变量。** 固定同一工具循环再比较 Canvas 与 LangGraph，Home 作为换图不应改变的对照。
固定 Canvas 再单独评估 LangChain `create_agent`。如评估 Google ADK，先用只升级 SDK 的版本作对照。
每个组合都要说明可退役职责、公开接口、依赖锁变化和旧版恢复能力。不得同时长期维持两套执行器。
没有完成 D12 也要在 05.2 做整批工具身份和实参校验。

### 同口径的开源选型

2026-12-23 UTC 复核。这里是公开实现与发版信息，未在项目中安装、接入或运行候选库。
[两条 RAGFlow 路径](HARNESS-COVERAGE.md#051-的跟进入口)始终是跟进基准。05.1 共用的受理、授权与事务不计作换图节省。

| 选择 | 能少维护什么，仍须自己负责什么 | 继续或停止条件 |
|---|---|---|
| 保持现状或轻量化 | 现状便于回查。轻量化有机会删除两套传输的重复控制，保留各自解码、现有 SDK、LLMBundle、工具会话和权限。Home 跳过完整 Canvas，不能靠换图修复工具循环 | 先用 02A、Home 03 做真实故障对照。若完全相同的工具和传输语义下控制代码仍未减少，先留现状 |
| 只在现有 Python 宿主嵌入 LangGraph | [1.3.6](https://github.com/langchain-ai/langgraph/releases/tag/1.3.6) 的[中断语义](https://github.com/langchain-ai/langgraph/blob/2d0dc8c66c5b11e74e58dbe7fa01a09b28158d26/libs/langgraph/langgraph/types.py#L976-L997)会重入节点。候选承担通用就绪、超步、汇合、中断、成功任务写入和恢复。项目保留 DSL、授权、外部效果与唯一可信提交 | 正式入口和恢复均能走公开 API，才删除相应自研职责。要重算 ready、再存一份可写进度、改私有实现或另开执行平台时停止 |
| 只换 Agent 循环 | [DeerFlow 架构](https://github.com/bytedance/deer-flow/blob/18113de7ae1eb4246291ce836448dfd15914d8d7/docs/ARCHITECTURE.md#L18-L43)与[子包约束](https://github.com/bytedance/deer-flow/blob/18113de7ae1eb4246291ce836448dfd15914d8d7/backend/packages/harness/pyproject.toml#L31)显示它采用嵌入式图。主、子 Agent 分别调用 [create_agent](https://github.com/bytedance/deer-flow/blob/18113de7ae1eb4246291ce836448dfd15914d8d7/backend/packages/harness/deerflow/agents/lead_agent/agent.py#L1419) 与[子任务构造器](https://github.com/bytedance/deer-flow/blob/18113de7ae1eb4246291ce836448dfd15914d8d7/backend/packages/harness/deerflow/subagents/executor.py#L1425)，[worker](https://github.com/bytedance/deer-flow/blob/18113de7ae1eb4246291ce836448dfd15914d8d7/backend/packages/harness/deerflow/runtime/runs/worker.py#L1921)驱动 astream。业务中间件、沙箱和上下文仍归项目 | 它的子包约束小于 1.3，不能拿它替 1.3.6 签收。固定原图，只有 LangChain 能退役整套循环且无重复重试才采用。图与循环分开选择 |
| SDK 联升和 ADK | [项目约束](../../pyproject.toml)为 `google-genai>=1.41.0,<2.0.0`，[当前锁](../../uv.lock)为 1.55.0。[ADK 2.17.1](https://pypi.org/project/google-adk/2.17.1/)和[主干依赖](https://github.com/google/adk-python/blob/08a2a4af92fabb497ce709442b9ef5d023abe809/pyproject.toml#L40)要求 2.34 以上、低于 4。[Gen AI 3.12.0](https://pypi.org/project/google-genai/3.12.0/)在版本范围内 | 允许评估升级至届时最新兼容稳定版。先在单独锁上只升级 SDK，验 [聊天](../../core/llm/chat.py)、[视觉](../../core/llm/cv.py)、鉴权、代理、结构化、工具、流、重试和用量。再加 ADK 单独对照。基础回归不通过就退原锁。05.1 未改依赖 |
| 只借鉴行为 | [DeepSeek 预览实现](https://github.com/deepseek-ai/deepseek-harness/blob/9e7a0955611d0ce6ad198b8b750cbb90ee1d120b/packages/core/session/src/repair.ts#L14-L28)区分工具未开始与结果未知。[Agents SDK 主干等待示例](https://github.com/openai/openai-agents-python/blob/d351ab7810d889a164f8165c4ed264301426651b/examples/agent_patterns/scheduled_wait.py#L7-L16)把原子领取留给宿主，[正式版 0.29.0](https://github.com/openai/openai-agents-python/releases/tag/v0.29.0)与该示例分开判断。[Temporal Python](https://github.com/temporalio/sdk-python/blob/93fc7628e7dffbc14f5e97157a7af50a7bada570/temporalio/workflow/_activities.py#L112-L122)把心跳与活动取消选项分开，[正式版为 1.38.0](https://github.com/temporalio/sdk-python/releases/tag/1.38.0) | 保留唯一 Run 所有者和原域发送者。框架检查点、取消信号或模型判断都不能证明外部未执行。首期不增加第二套引擎、通知或集群 |

[Codex 主干](https://github.com/openai/codex/blob/bd37f2316d609b9437d954aa30efa218f3a3b90d/codex-rs/core/src/tasks/mod.rs#L317-L447)展示活动任务与子取消令牌，和[正式版 0.180.0](https://github.com/openai/codex/releases/tag/rust-v0.180.0)分开记录。
[Claude Code 更新记录](https://github.com/anthropics/claude-code/blob/c0b4966359f4063b7c3fbf190e8fa3aa31c10c60/CHANGELOG.md#L15-L45)及[正式版 2.1.357](https://github.com/anthropics/claude-code/releases/tag/v2.1.357)
只作恢复交互参考，不能推出其内部租约或派单算法。此次未接入这些产品。

### 一次投入与持续维护分账

| 对照输入 | 测量什么 |
|---|---|
| B49 初次输入与恢复，B47 空闲与活动轮上下文、B48 取消升级，`b38e69f6f` 末轮总结 | 分别记录 Go 路径、Python 生产入口、适配和消费者核验时间。B47 和 B48 独立签证。初始 10，恢复附带 100 时初始仍为 10，明确的加法表单答案才可使结果为 110 |
| 已合入的 02A 和 Home 03 | 02A 净改 7 个执行文件，截断补丁仅涉及 1 个执行文件。Home 03 涉及后端 3 个、Web 7 个。按实际删除的控制决定计收益，不能把会话、授权和界面工作一并抵扣 |
| 已合入的 `b1eee312c`、`168ee9a85`、`c0dff550c` 与上述两张图 | 分别计动态汇合与循环重入、失败表单重提、并行变量冲突与别名、分支依赖和成功任务恢复。将图专用工作与平台、业务适配分开 |

估算以人时为单位，六个月总投入为一次适配、迁移、双读和退役工时，加上各类事件次数乘每次实测工时。
单列日历等待、最差一次排障、值守、升级、回退和无法自行止损的时间。让第二位维护者独立定位并撤回新流量。
无真实频率时给低、中、高假设和转折点。未发生的费用留空，已花费的比较工时不再计入后续采用决策。

原状基线 1–2 人日，轻量初筛另 2–4，入围合验每条另 2–4。仅轻量入围合计 5–10 人日。
再加 LangGraph 初筛 3–5 人日且两者都入围时合计 10–19 人日。新增的 5–9 人日若按每天 8 小时、
每次净省 4 小时计算，约需 10–18 次同类修复才覆盖这部分比较投入。该例不含迁移，也不预测实际发生率。
若图调度成本占主导、能完整撤掉对应通用逻辑且六个月总成本更低，再建议改选。尚未试验的方案保留待验状态。

## 两个独立待修项

**Web 原生 LLM 保存。** 前一轮在五份 API 预置图的编辑器记录中看到连接和节点位置仍在，
保存请求、可执行副本与 SQL 的 `components` 已少了 LLM。此前用 Explore 验过运行，不能替编辑器签收。
从 Web `src/pages/agent/operators/serializers.ts` 查 `buildDslComponentsByGraph` 的算子注册判断，
对比 `isPersistedGraphOperator`、`serializeGraphToDsl` 和 [Python 加载入口](../../agent/canvas.py)。
先阻止保存、试跑、复制或发布时静默丢配置，保留无损导出和返回选项。再对照旧版本与原生建图，检查授权模型、
提示、输入输出、异常连线、空对象和未知扩展。逐一比保存请求、读回、运行副本、历史和实际调用。
未获新授权前勿将缺组件当成调度失败，也勿对存量图原地覆盖。

**Go B42 覆盖包装。** 历史非 CGO 探针在 [通道聚合器](../../internal/harness/graph/channels/binop.go)
观察到非空指针得 99，值包装却报告 changed 并保留 3，带类型的空指针还会 panic。
[上游 B42](https://github.com/infiniflow/ragflow/blob/df9bee34a6bfae5c2adc154c81185233f05e221a/internal/harness/graph/channels/binop.go#L108)
分别识别值与空指针。本地重复覆盖时标量未发布的对照已通过。另验普通输入、显式覆盖为空、
GetValue 与 map、混排、可变 reducer、[引擎](../../internal/harness/graph/pregel/engine.go)传递与恢复。
目前没有证据证明整条引擎都有这两处差异。与 Python 06 的 DSL 赋值语义分开处理，待 Go 负责人另验 native 和 race。

## 后续路线与退出条件

- H1–H2 接通通用 Run、Dialog、通知与恢复。H3 以第二个真实消费者检验循环抽象。
  H4 保留权限范围、上下文、Skill 版本和记忆撤销，检查点与长期记忆分离。
- H5 复用共享客户端和任务视图。H6 在单 Agent 可靠后验证子任务的授权收窄、深度、并发、取消和费用上限。
  H7 由成果原域确认版本与采用。H8 区分离线评估、同一 Run 继续和新执行。H9 按真实入口逐一扩面。
- 独立处理原生 LLM 节点保存后可执行配置丢失、Go 覆盖值类型和历史失败用例。先验证安全保存与无损回读，
  不能把编辑器丢节点误判为调度差异。未授权不得顺带修改 P8、P9、Channel、模型或既有专项行为。
- 跟进每项能力时核对新增、替换、撤销和淘汰。已退役实现同步清理注册、依赖、默认配置、旧入口、文档和消费者，
  先证明存量可迁移、旧路径不再可达且可安全排空。仍有真实消费者的兼容路径列明退出条件。按仓库双端规则记录证据，
  不另建批次体系，不回写既有派工、游标、验收或 consumer pin。
