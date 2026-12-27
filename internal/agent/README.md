# Go Canvas 的当前能力与接口

Go Canvas 属于 `cmd/`、`internal/` 下的并行实现。生产后端和当前 Web 的
`POST /api/v1/agents/chat/completions` 仍使用 Python；这里没有运行时选择器或隐式代理切换。

## 执行入口

Go 服务在既有 Agent 读取、标签、版本、会话和上传接口之外提供：

| 方法 | 路径 | 行为 |
| --- | --- | --- |
| POST | `/api/v1/agents` | 创建调用者拥有的 draft |
| GET/PUT/DELETE | `/api/v1/agents/{agent_id}` | 读取、保存或删除 draft |
| POST | `/api/v1/agents/{agent_id}/publish` | 原子追加当前 draft 的发布快照 |
| DELETE | `/api/v1/agents/{agent_id}/versions/{version_id}` | 删除该 Agent 的指定快照 |
| POST | `/api/v1/agents/{agent_id}/reset` | 重置草稿运行状态，保留节点、连线和已发布快照 |
| POST | `/api/v1/agents/chat/completions` | 按调用者、Agent 和会话执行或恢复；支持原生事件和 OpenAI 格式 |
| POST | `/api/v1/agents/{agent_id}/run` | 执行或恢复指定运行 |
| POST | `/api/v1/tasks/{task_id}/cancel` | 取消该会话正在执行或等待输入的任务 |

创建要求 `title`、对象形态的 `dsl`；创建和更新接受 `description`、`permission`
（`me` 或 `team`）、`canvas_type`。调用者身份与 ID 不从请求体读取。
修改、发布、删除均仅限 owner；有效 TEAM 成员可以读取和执行共享 Canvas。
禁用 owner/tenant、邀请或已撤销成员不能借 TEAM 权限访问。

发布请求可以省略 body 或传 `{}`，只发布已保存的 draft。版本、父 Canvas
更新和级联删除在同一 SQL 事务内完成；保存新 DSL 会清除 draft 的发布标记。
发布快照不随后续 draft 编辑覆盖。此入口不等同于 Python 的自动保存版本策略。

首次执行示例：

```json
{"query":"hello","inputs":{},"version_id":"optional-version-id"}
```

`version_id` 省略时执行当前 draft，提供时必须属于路径中的 Agent。
执行接受有界的 `components` DSL。保存和读取使用 `NormalizeForCanvas`，保留
`obj.component_name`、用户布局、节点 ID 和精确数字，补齐缺失的编辑器图与普通手柄。
`NormalizeForRun` 在独立副本上转换旧子节点和 Iteration 别名。空名称或首尾带空白的 `component_name` 会在工厂执行前拒绝。`upstream` 与 `downstream` 必须互认，未知、重复及不一致的边会拒绝。
`user_id`、`state` 和内部字段不能通过 `inputs` 覆盖身份或引擎状态。
显式 run 支持 `user_input` 和 `version` 查询参数。chat/completions 接受 `agent_id`、`session_id`、`query` 或最后一条 user 消息。有发布快照时优先使用快照。Redis 记录会话与运行的关联。

执行返回 SSE，每帧为 `data: <JSON>\n\n`，带有 `event`、`run_id`、`task_id`、`session_id`、本次响应的 `message_id`、Unix 秒时间戳 `created_at` 和可选 `data`。

- `workflow_started`：实际运行开始。
- `message`：终端 Message 节点的真实文本，含 `content`、`component_id`，启用音频时带 `audio` 或 `audio_error`。
- `node_started`、`node_finished` 记录组件的执行。终端 Message 发送内容后还会发送 `message_end`。
- `waiting_for_user` 携带 `interrupt_id` 和 `input_spec`。若同时等待多个表单，`interrupts` 按中断 ID 提供各自的输入定义，按项执行的表单还携带 `item_index`。
- `workflow_finished`、`error` 或 `cancelled`：本次执行的终态。

恢复请求必须使用等待事件返回的 ID：

```json
{"run_id":"32-hex-id","interrupt_id":"returned-interrupt-id","resume":{"answer":"value"}}
```

UserFillUp 在首次执行时等待明确提交的表单。Canvas 恢复会将命名字段映射到节点输出，file 字段传递原始描述符。直接调用组件级 Invoke 解析文件字段仍返回未实现错误。

Agent 聊天请求的顶层 `files` 接受一维描述符列表和二维列表的第一组。服务校验上传者、服务端描述符和对象，按顺序将文本或图像 data URL 写入 `sys.files`。恢复沿用首次执行的附件。文本、UTF-8 标记文件和可用的 Office 解析器受支持；PDF 解析在此 Go 入口返回未实现。

同一路由设置 `openai-compatible: true` 时，非流式返回 `chat.completion`，流式返回 `chat.completion.chunk`。以 Agent ID 作为响应模型标识，使用会话 ID 关联后续请求。问题按 `question`、`query`、最后一条 user 消息的文本顺序选择。成功流以 `stop` 和 `[DONE]` 收尾。等待、取消和失败各自给出终止原因，等待中的流可以用同一会话继续。首次兼容调用省略会话 ID，后续使用 Go 已绑定到当前调用者和 Agent 的会话。

恢复仅接受这些字段。认证 actor、路径 Agent 和中断 ID 必须同时匹配；不能用共享
Canvas 的权限接管另一 actor 的 run。恢复使用首次执行保存的 DSL 和输入，不重读新 draft。
取消时，请向 `/api/v1/tasks/{task_id}/cancel` 发起 POST 请求。执行帧中的 `task_id` 与 `session_id` 相同，首次执行未指定会话时由服务器生成。`run_id` 用于恢复中断，保留该次执行独立的检查点。只有发起执行且仍能访问画布的用户可以取消。

## 状态、取消与依赖

Redis 是公开执行的必需依赖。运行元数据、中断快照和取消标记的 TTL 为 24 小时；
每次执行限制为 5 分钟，Redis 6 分钟租约排除并发恢复。暂停不保持后台执行 goroutine。
完成、失败及暂停后的取消会删除 checkpoint；运行元数据保留至 TTL，便于区分终态。取消登记、最终状态、checkpoint 删除和租约释放采用原子 Redis 脚本协调，避免暂停收尾的取消竞态。
请求断开、超时及取消都会向模型与工具传递 context。

运行状态快照深拷贝嵌套值，checkpoint 保留大整数和 Sys/Env/Globals/Outputs。
UserFillUp 通过 Eino 原生 interrupt/resume 恢复，已完成的前驱不会重跑。

数值组件保留 `json.Number` 的整数/十进制精度，包括 checkpoint 恢复后的值。赋值运算对越界、下溢或非终止小数结果报告逐项 `errors`，不写入失败的目标值。列表索引必须为精确整数；排序和去重按实际数值比较。Excel 数字写入仅接受能按 15 个有效位安全往返的值，较大的数值标识应由调用方显式以字符串提供，否则明确拒绝。

模型解析始终使用 Canvas owner 的 tenant，接受现有 numeric tenant model ID 或该 tenant
的默认聊天模型。DSL 中的 driver、API key、base URL 不作为凭据来源。
模型 bridge 使用保存的授权配置；当前非空工具调用和多模态能力会明确拒绝，不能据此
宣称实际供应商已通过 ReAct 工具调用验收。单独工具的受控协议测试也不代表供应商可用性。

## 明确的能力边界

引擎支持 DAG、Switch/Categorize 分支、Loop 和 Parallel 子图。编辑器保存的 Iteration 在运行副本中展开为 Parallel。每项在独立状态上运行，按输入顺序汇总输出。子图可以嵌套，Loop 支持 ExitLoop，UserFillUp 可在子图中暂停和恢复。无效拓扑和通用循环在编译阶段报错。

Retrieval、TavilySearch、Keenable、ExeSQL 使用实际工具适配器。Retrieval 由 Go 服务接入经过
鉴权的数据集关键词检索，混合检索和 GraphRAG 属于后续接线。CodeExec 工具可独立验证，
Canvas 的 CodeExec 使用配置的隔离沙箱，按节点声明验证输出类型。Browser 使用 Canvas 所属租户的兼容聊天模型进行结构化提取。AkShare、Jin10、Wencai 的未支持路径会报告错误。
LLM 支持已授权模型、Top P、历史窗口、有限重试和 JSON 顶层字段校验。
模型桥接的工具调用、多模态及额外模板参数按实际能力报告错误。

DocGenerator 与历史名称 DocsGenerator 共用生成器。PDF 按字体度量排版，
拉丁字体可设置 `MULTIRAG_PDF_LATIN_FONT_PATH`，中文依次检查 `MULTIRAG_PDF_FONT_PATH`、
`MULTIRAG_PDF_CJK_FONT_PATH` 和系统候选字体。字形缺失会报错。
服务入口提供可信的附件所有者，写入对象存储并读回成功后才发布下载元数据。
消息终态与会话保存去重的附件。分享页下载提交 `agent_id` 和 `session_id`，
只读取对应助手消息中已提交的生成物。离线执行未提供所有者时不生成虚假的下载地址。
Keenable 从保存配置和当前运行变量取值，当前轮次的引用写入消息及会话。

编辑器保存的子 Agent 可用作工具。委派只接受声明的提示、推理和上下文字符串，
最多嵌套八层。子节点按自己的模型引用重新解析租户配置，不能从调用参数传入凭据。
邮件节点可从当前轮次解析日期、收件人、标题和正文，使用现有 SMTP 传输。

Go 运行入口支持 SSE 文本和受控音频结果。生产部署仍使用 Python 执行与持久化路径。

HTTP 工具与 Invoke/Browser 使用有界响应、超时、公共地址校验和 DNS pinning，
禁止代理与重定向。ExeSQL 的连接配置与运行 SQL 分开。执行前检查整批语句，保留字面量，在只读事务中查询并回滚。
工具凭据没有自动从 tenant secret store 注入；不能将部署环境的共享密钥当作 tenant 凭据。

Harness 的 `telemetry` 中间件使用进程的全局 OpenTelemetry tracer provider。未配置 provider 时不会导出 span。

## 验证入口

按 [开发细则](../../docs/development.md#go-并行实现的本地验证) 使用已登记的运行器。
核心定向包为 `./internal/agent/...`、`./internal/harness/core/middlewares/telemetry`，公共链验证覆盖
`./internal/service`、`./internal/handler`、`./internal/router`。
SQL/Redis 专项使用全新的 scratch 数据库与随机独占 key，检查独立读回、事务失败和清理。
本机 race、受控 HTTP 和存储合同通过不替代远程 `ci-required`、真实供应商或生产验收。
