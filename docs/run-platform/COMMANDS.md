# H0-05.2 · 逐轮保存、命令、许可与发送

2026-12-25 · [RUN-ADR-17](DECISIONS.md#run-adr-17--先存模型回复一条命令最多一个许可) 的合同。取舍依据和实测见 [S4 方案](HARNESS-05.2-S4.md)。
只接隔离的接收器，默认关闭。**有不明许可的取消要等 S5 收尾，合入后仍不能开放。**

| 子片 | 内容 | 状态 |
|---|---|---|
| S4a | [逐轮保存](#逐轮保存) | 已实现 |
| S4b | 工具声明、命令登记、责任方与旁观者 | 待实现 |
| S4c | 许可、发送、回执与核对 | 待实现 |
| S4d | 审批等待 | 待实现 |
| S4e | 多进程组合验收 | 待实现 |

## 存储

| 表 | 主键或唯一键 | 内容 | 擦除历史时 |
|---|---|---|---|
| `t_ai_run_turns` | `run_id, step, node_id, turn` | 模型回复，第一轮另存初始消息 | 删除 |
| `t_ai_run_tool_calls` | `run_id, step, node_id, turn, slot` | 工具、参数摘要、命令、角色、结果 | 清空结果 |
| `t_ai_run_commands` | `id`。账户、操作、业务键唯一，排除已释放的 | 责任 Run、参数摘要、声明版本、审批引用、状态 | 保留 |
| `t_ai_run_permits` | `id`，每条命令一个 | 代次、参数摘要、审批引用、发送截止 | 保留 |
| `t_ai_run_sends` | `permit_id, attempt` | 代次、开始时间、传输结论 | 保留 |
| `t_ai_run_receipts` | `command_id, source, proof_digest` | 结论、外部引用、时间。只追加 | 保留 |

命令、许可和回执只存摘要与外部引用，不存参数正文和凭据。业务键也只存摘要。

## 逐轮保存

工具循环的一轮是一次模型回复加上它要求的全部调用。回复连同整批调用在**任何调用开始之前**存下，每个调用的结果各存一次。

- **接管后按存下的轮次重放。** 已存的回复逐字使用，不再问模型。有结果的调用不再执行，没有结果的只读调用重做一次。
  所以每次强杀最多多问一次模型。第一轮同时存下发给模型的初始消息，提示词里的时间等内容不会变。
- **整批开始或整批不开始。** 参数不合格、工具不存在或没有声明，这一批的每个调用都存下拒绝原因，交回模型改正。
- 存下新的一轮也算有进展，接管计数和 600 秒看门狗随之归零。
- 已存轮次被改动、缺行，或同一个别名现在指向另一个工具，运行以 `progress_unreadable` 结束，不会继续。
- [模型层](../../core/llm/tool_turns.py)只有一个 `TurnRecorder` 接口，[工具循环](../../core/llm/chat.py)在四处调用它。不传时 v1 的行为不变。
  [执行侧](../../agent/model_turns.py)决定存什么、怎样重放，[宿主侧](../../api/run_platform/turns.py)负责事务。

### 放行的 Agent

| 条件 | 不满足时 |
|---|---|
| 工具全部来自 MCP 服务，没有子 Agent、内置工具、知识库、视觉输入和结构化输出 | 受理时拒绝，`component_not_supported` |
| 每个工具都由宿主[声明](../../api/run_platform/tools.py)为只读且可重复 | 受理时拒绝，`tool_not_declared` |
| 模型走 OpenAI SDK 接口，能看到原始的工具参数 | 运行时 `run.failed`，`model_not_supported` |

- 带进度的 Agent 自己跑完再交给 Message，不逐字输出。v1 的逐字输出不变。
- 声明由可信宿主传入（`create_admission_app(tools=…)`、`Host(tools=…)`），两处必须一致。命令行启动的 worker 没有声明，因此不执行 Agent。
- 受理后宿主改了声明，已受理的运行以 `tool_not_declared` 失败，不会换一个工具继续。

验证见[单测](../../tests/unit/test_run_turns.py)、[数据库](../../tests/integration/test_run_turns.py)和[进程强杀](../../tests/integration/test_run_processes.py)。模型和 MCP 服务是独立进程，自己记录收到了什么。
