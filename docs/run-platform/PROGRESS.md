# H0-05.2 · 图预检、工具批次、进度与继续

2026-12-24 · [RUN-ADR-15](DECISIONS.md#run-adr-15--保留-canvas按批次保存进度) 的合同。取舍依据见[评审](HARNESS-05.2-REVIEW.md)。
本页是 S0 到 S2。领取、租约、接管、结束和投递见[执行合同](EXECUTION.md)。Agent 的每一轮见[命令合同](COMMANDS.md#逐轮保存)。主应用不注册任何入口。

| 片 | 内容 | 状态 |
|---|---|---|
| S0 | 本页的字段、唯一键和规则 | 已冻结 |
| S1 | [受理前图预检](#受理前图预检)、[工具批次](#工具批次) | 已实现，本机验证通过 |
| S2 | [进度与继续](#进度与继续) | 已实现，本机验证通过 |
| S3 | [领取、租约、接管、结束与投递](EXECUTION.md) | 已实现，本机验证通过 |
| S4 | [逐轮保存、命令、许可、发送与审批](COMMANDS.md) | 已实现，本机验证通过 |
| S5 | [取消与收尾](COMMANDS.md#取消与收尾)、[到期清理](COMMANDS.md#到期清理)、[组合验收](COMMANDS.md#组合验收) | 已实现，本机验证通过 |

## 受理前图预检

受理 Run 的同一事务里、写入任何记录之前，对冻结快照检查一次。不通过返回 422 `RUN_OPERATION_UNSUPPORTED`，请求键不消费。
`details.reason` 只取下表的值，另带组件 ID，不带正文、配置或异常文本。

| reason | 含义 | 附带 |
|---|---|---|
| `component_not_supported` | 从 Begin 可到达的节点不在当前可恢复清单内，或 Agent 用到[还不放行的功能](COMMANDS.md#放行的-agent) | `component_id` |
| `tool_not_declared` | Agent 用到宿主没有声明的工具 | `component_id` |
| `branch_dependency_not_selected` | 某个 Switch 选项一旦选中就必然失败，因为后续节点引用了没有完成的节点 | `switch_id`、`component_id`、`requires` |
| `dependency_not_completed` | 不论怎么选，都会走到引用未完成节点的那一步 | `component_id`、`requires` |

- **不补选，不猜。** 用户把依赖的节点也选上即可通过。模板引用不当作连线。这是与 Go `branchTargetDependencies` 的有意差异。
- **只拒绝必然失败的选项。** 一个选项只要在任何一种前置路线下还能走完，就放行，由运行时逐批检查兜底。
  只有连线、没有引用的跳过是合法图。
- **看值才知道的引用不提前拒绝。** Switch 与循环条件按需求值，VariableAssigner 的 `set` 模板是否读取取决于原值，
  选项目标全被删除、普通回路和超出检查步数的大图也一样。它们都在运行时逐批检查。
- 就绪顺序由真实的 [`MultiBranch`](../../agent/multibranch.py) 给出，预检不另写调度规则。
- 与 Begin 不相连的草稿节点不参与检查，也不会被构造。
- 图结构本身无法解析时仍返回同一错误码，但不带 `details`。
- 当前可恢复清单只含没有外部效果的组件：Begin、UserFillUp、Switch、VariableAssigner、Loop、LoopItem、ExitLoop、
  Iteration、IterationItem，以及不写记忆、不朗读、不导出文件的 Message。

## 工具批次

模型一次返回的全部工具调用是一个批次。**同一批要么全部开始，要么一条都不开始。** 规则对 v1 和 v2 同时生效。

| 输入 | 结果 |
|---|---|
| JSON 损坏、含 NaN 或 Infinity、任一层对象有重复字段 | 整批不执行，本轮以错误结束 |
| 工具调用 ID 缺失或重复，流式分片给同一槽位换了 ID、名称或类型，工具分片来自不同选项 | 整批不执行，本轮以错误结束 |
| 参数是合法 JSON 但不是对象 | 整批不执行。逐条把原因返回模型，由模型改正后重新提交 |

重复字段按解码后的名称判断，因此转义写法不能绕过。分片省略身份、重复相同身份、索引交错都是合法输入。
未知工具名沿用现状：该条返回错误，其余照常执行。

**不向 v2 带动作运行开放的组合**，因为 SDK 在我们检查之前已经抹掉了冲突：

- LiteLLM 接 OpenAI 协议的流式响应。它解析不了的分片只记日志，再换成空分片交给我们，例如中途改变的调用类型。
- 参数由供应商直接给出对象、而不是 JSON 文本的协议，例如 Anthropic 与 Gemini 原生接口。重复字段在解析时已经消失。

反例在 [test_llm_tool_batch.py](../../tests/unit/test_llm_tool_batch.py)，从受控传输走真实的 OpenAI SDK 与 LiteLLM。升级任一 SDK 都要重跑。

## 进度与继续

**批次边界存进度，批内每个节点另存结果。** 继续时加载最近的边界，已有结果的节点不再执行，只补跑其余节点。

- [执行侧](../../agent/progress.py)决定存什么、怎样还原。`Canvas(progress=…)` 才启用，不传时 v1 的行为不变。
  它与宿主之间传递的类型在 [`agent/journal.py`](../../agent/journal.py)，不加载图，收尾进程也能用。
- [受信宿主](../../api/run_platform/progress.py)决定能不能写。[领取](../../api/run_platform/lease.py)取得执行权，`load` 重新验权后读出进度，
  `advance` 执行到下一张表单、图走完、节点出错或被要求停下为止。
- [两张表](../../api/db/run_models.py)由[迁移](../../configs/alembic/versions/7c30e5a9d418_run_progress.py)创建。

### 存储

| 表 | 主键 | 内容 |
|---|---|---|
| `t_ai_run_progress` | `run_id` | 每个 Run 一行。`step`、`graph_digest`、载荷与摘要、已应用的回答编号、保存时的事件序号 |
| `t_ai_run_node_results` | `run_id, step, node_id` | 当前批次里已完成的节点。进到下一步时同事务清除 |

- 等待记录只引用 `step`，不再另存位置。这样的等待是 `v = 2`。05.1 由宿主指定位置的等待仍是 `v = 1`，两者互不接手。
- 载荷存文本，不用 JSONB。JSONB 会改变字段顺序，还会把 `1e+22` 这样的小数变成整数，两者都会改变后续结果。
- 摘要不符、版本不认识、图不一致、缺行或组件对不上时停止，不回退到最新草稿，也不从头重跑。
- 擦除历史范围时同时删除这两张表里的行。表非空时迁移拒绝降级。

### 载荷

`v`、`graph`、`step`、`pending`、`completed`、`last`、`message_id`、`answer`、全局变量、对话历史、检索与记忆、每个组件的输入输出值。
`v` 就是[调度版本](EXECUTION.md#调度版本)。`answer` 是到这一步为止的全部回答文字，结束时由它生成公开答案。
S2 时是 `v = 1`，没有 `answer`，也没有启用过，所以不转换。
图配置从冻结快照取，不进载荷。**不存**可调用对象、连接、凭据、线程和进程内时钟，遇到无法原样还原的值直接报错。
单份载荷或节点结果超过 4 MiB 时报错停止，不截断。

容器按对象编号存放，两个变量指向同一个列表时，恢复后仍指向同一个。实测如果只做普通 JSON 往返，
`y` 先被赋成 `x`、随后向 `x` 追加，`y` 会从 `[1, 5]` 变成 `[1]`。
变量也可能直接指向图配置里的列表，例如 Loop 的常量。这类容器按冻结图重新取得，执行中被改动则报错。

节点结果保存该节点的输入输出、它就地修改的容器，以及 VariableAssigner 尚未发布的写入。
这些写入仍等整批结束后按原顺序一起发布。已由节点自身配置处理的错误算结果，未处理的错误和取消不算。

### 步骤

| 时刻 | 同一事务内 |
|---|---|
| 开始 | 校验授权、来源和版本，`queued → running`，`fence` 加 1，写租约，建立 `step = 0` 的行，表示尚未开始 |
| 批次边界 | 锁 Run 并核对 `running` 与 `fence`，`step` 加 1，写载荷，清除上一批节点结果。上一组回答在此标记为已应用 |
| 节点完成 | 核对 `running` 与 `fence`，写一行节点结果 |
| 表单等待 | 写边界进度、标记上一组回答、新建等待、写事件与 outbox，`fence` 加 1，转 `waiting_input` |
| 图走完 | 写一次 `pending` 为空的进度。[结束](EXECUTION.md#结束)是之后的另一个事务 |

开始一轮只做一次，会追加用户输入、增加轮次和检索槽。继续一轮不重复这些动作。
同组表单的回答按组件 ID 交给各自的表单，同名字段不会串用。

**事件按步骤整组替换。** 没有提交的步骤在继续时会重发它的全部事件，消费者用 `step` 覆盖旧的一组，不要追加。
表单提示事件 `user_inputs` 可能在等待提交之后丢失，要不要填表以同事务写下的等待记录为准。
图走完后再次加载只重发 `workflow_finished`，不调用任何节点。

每次写入都核对 `fence` 和租约，过期或已被接管的执行者写不进任何内容，见[执行合同](EXECUTION.md#状态)。
受理仍只接受 Begin 直连一组表单的图。

### 验证

| 证据 | 覆盖 |
|---|---|
| [test_run_progress.py](../../tests/unit/test_run_progress.py) | 逐次丢失每一笔写入，在每个事件处离开，与不中断运行比较变量、别名、事件和节点调用次数。另有 100 张随机赋值图 |
| [test_run_progress.py（integration）](../../tests/integration/test_run_progress.py) | 一个 Run 分五段走完，相邻两段都在不同进程，其中一次在批内强杀。逐表拒绝写入、旧代晚写、进度损坏、图被改动或撤下、撤权和擦除 |
| [test_run_progress_migration.py](../../tests/integration/test_run_progress_migration.py) | 增量迁移与空库初始化结构一致，拒绝弱化过的表，非空时拒绝降级 |

没有验证：流式模型、真实供应商和数据库主从切换。

## 命令与许可

字段、唯一键和规则已移到[命令合同](COMMANDS.md)，与原先冻结的差别见 [RUN-ADR-17](DECISIONS.md#run-adr-17--先存模型回复一条命令最多一个许可)。
