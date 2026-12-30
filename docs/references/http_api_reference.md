---
sidebar_position: 2
slug: /http_api_reference
---

# HTTP API 参考

本文档提供 MultiRAG HTTP API 的完整参考。

## 基本信息

### 基础 URL

```
http://<your-server>:8123/api/v1
```

### 认证

受保护接口通过 `Authorization: Bearer` 提供该端点支持的 API Key 或会话 JWT，具体见各小节：

```
Authorization: Bearer <your-api-key>
```

### 请求格式

- Content-Type: `application/json`
- 请求体使用 JSON 格式

### 分页

REST 列表的 `page_size` 最大为 100。超限、负数、空值、非整数或重复的分页参数返回 HTTP 422，
不会静默截断。省略参数时沿用各端点的默认值：

| 端点 | 默认 `page_size` | 是否接受 `page_size=0` |
|---|---:|---|
| 数据集、文档、文档分块 | 30 | 否 |
| 文件列表、Connector 同步日志 | 15 | 否 |
| Memory 列表与消息 | 50 | 否 |
| Agent、Chat、Search、MCP Server 列表；数据集摄取日志 | 0 | 是，保留原不分页语义 |
| Agent 与 Chat 会话 | 30 | 是，沿用各自服务语义 |

`POST /retrieval` 的 JSON `page_size` 默认为 30，只接受 1–100 的整数，不接受字符串或布尔值。
分页读取完整目录时逐页请求；数据集列表在顶层 `total_datasets` 返回总数。
MCP 数据集发现与管理 CLI 的用户数据集列表使用每页 100 条并读取全部页。

`GET /api/v1/datasets?type=filter` 按拥有者汇总当前用户可见的全部知识库。返回的 `data.filter.owner` 数组中，每一项包含租户 ID `id`、昵称 `label` 和知识库数量 `count`。同名拥有者按 ID 区分。结果按数量降序、ID 升序排列，`data.total` 是各项数量之和。没有可见知识库时返回空数组和 0。搜索词和当前页不影响汇总。

普通列表可重复传入 `owner_ids`，例如 `GET /api/v1/datasets?owner_ids=a&owner_ids=b&page=1&page_size=20`。服务端先在可见范围内筛选，再计算 `total_datasets` 和分页。

### 响应格式

多数业务端点使用 JSON 信封。二进制响应和端点专用错误格式以各小节为准。常见成功响应结构：

```json
{
  "code": 0,
  "message": "success",
  "data": { ... }
}
```

常见错误响应示例；文档 PATCH 的专用格式见[更新文档解析配置](#更新文档解析配置)：

```json
{
  "code": 1001,
  "message": "Error description"
}
```

## Task API

### 提交取消请求

接受当前 Web 会话 JWT 或 API Key（`Authorization: Bearer ...`）。
两种请求执行相同的授权与取消逻辑：

| 方法与完整路径 | 请求体 |
|---|---|
| `POST /api/v1/tasks/{task_id}/cancel` | 无需请求体 |
| `PATCH /api/v1/tasks/{task_id}` | `{"action":"stop"}`，不接受额外字段 |

`task_id` 为 1–32 个字母、数字、下划线或连字符。没有公开的 GET Task 接口。

| 运行类型 | 可取消的 ID 与授权依据 |
|---|---|
| 文档解析 | SQL Task ID；有效文档、知识库与当前已加入的 owner/normal/admin 成员 |
| GraphRAG、RAPTOR、MindMap | 启动结果的 `task_id`；由有效知识库登记的任务字段反查归属 |
| Agent | 运行 SSE 的 `task_id`，与 `message_id` 不同；服务器在首帧前登记本次尝试与画布归属 |
| DataFlow 调试 | 运行响应 `data.message_id` 就是 Task ID；服务器在真实入队前登记本次尝试与画布归属 |

Agent/DataFlow 的 owner 可取消；其他当前已加入成员还需要画布为 team。
请求中的 `user_id`、`tenant_id`、DSL 与仅持有 UUID 均不构成授权。
取消按单次尝试隔离，不取消同一画布的其他并发运行，也不改草稿或发布版本。

Python 返回既有 `retcode/retmsg` 结构；Go 返回 `code/message`，业务码相同：

```json
{"retcode":0,"retmsg":"success","data":true}
```

- `0`：已提交取消请求，或已结束/已取消/不存在的任务无需变更。成功不证明 worker 已停止。
- `109`、`data:false`：已知任务无权限、资源无效，或 DataFlow 调试任务没有可信归属。
- `100`、`data:false`：SQL、Redis 或补偿失败，不能当作取消成功。
- Python 缺失/无效认证为 HTTP 401；ID、PATCH action 或额外字段错误为 HTTP 422。
  Go 使用现有鉴权及参数错误响应，调用方同时检查 HTTP 状态和 `code`。

文档 Task 变为 `progress=-1` 并追加一次取消记录；正在运行/排队的文档变为 CANCEL、
`progress=0`。图谱和 DataFlow 哨兵不作为文档 ID 更新。
迟到的 Task 进度与文档启动写入不能覆盖此次取消，普通失败任务仍可重试。
Redis 与 SQL 不构成分布式事务；提交失败尝试仅撤销本次请求的 Redis nonce，
补偿不能确认时仍返回失败，需要重新检查任务状态。

服务器运行归属登记与取消标志有效期为 24 小时，运行结束保留有限期终态；
取消通过 CAS 与结束竞争，重复取消不重复写日志。旧 Agent ID 无登记或登记已过期时
无副作用成功；仍存在但没有可信登记的旧 DataFlow 调试任务返回 `109`。
当前没有额外任务查询 API，可从运行流的错误/终态和已有解析进度确认运行结果。

Agent 在成功助手消息写入前，原子判定结束与取消的胜负。取消获胜时记录本次用户输入与
错误，轮数只增加一次，不追加本次成功助手，也不发送成功 `workflow_finished`、
`message_end` 或 `[DONE]`。结束获胜后到达的取消是幂等操作。运行登记的 finished 表示
不再接收取消，后续消息写入或传输仍可能失败；不能据此推断答案已交付。
取消、执行或收尾失败的会话保留已有成功历史及本轮用户输入；本轮助手答案不进入
SQL DSL 的 `history`、`globals.sys.history` 或下次运行的 `get_history` 模型输入。
不会为失败清空此前历史、改写 Agent 定义/发布版本或编辑器副本。
流式取消前已发送的内容片段无法收回。客户端在组件等待或帧发送处断连时，响应负责
关闭整个执行迭代链，记录尚未提交的失败轮次；关闭期间不发送错误帧，关闭与取消仍向外传播。
已经提交的轮次不重复改写，断连后不保证错误帧送达。无 SQL 会话的编辑器调试运行
从可信运行登记起负责收尾，包括响应头尚未发送、执行迭代尚未开始时的发送失败或取消。
此时不启动 Canvas；响应关闭回调与执行 finally 共用一次收尾，失败不保存副本，
原取消胜方及 nonce/TTL 保持不变；已提交的成功副本保持原值。
API 取消 nonce 保留 24 小时；无 API nonce 时运行清理的内部标记 `x` 保留 1 小时，
清理采用 SET NX，不替换 API nonce 或缩短其有效期。

旧 `PUT /v1/canvas/cancel/{task_id}` 已退役，返回 HTTP 404，OpenAPI 不再列出此路径。
Web 的 Agent/DataFlow 取消均已迁移到上述 POST；PATCH `action: "stop"` 合同继续保留。
旧路径不执行取消服务，不修改任务、文档、运行登记或取消标志。

## Agent API

### 更新与发布画布

**PUT** `/agents/{agent_id}`（完整路径 `/api/v1/agents/{agent_id}`）。
接受 owner 的 web 会话 JWT 或 API Key，其他用户不能更新。
请求采用增量更新，`null` 字段忽略；`dsl` 可以是 JSON 对象或对象的 JSON 字符串。

| 请求 | 行为 |
|---|---|
| `dsl` 加 `release: true` | 保存当前画布并发布对应版本 |
| `dsl` 加 `release: false`，或省略/置空 `release` | 保存草稿，保留此前的发布快照 |
| 只有 `release: true/false` | 发布当前 DSL 或保存当前 DSL 的草稿版本 |
| 只有标题、描述、头像、权限等元数据，省略/置空 `release` | 更新元数据，保留当前发布标志，不改版本历史 |
| 空对象或只有 `null` 字段 | 无变更 |

`release` 推荐传布尔值。兼容字符串 `true`/`false`/`1`/`0`/空字符串，
忽略大小写和两侧空白；`false`/`0`/空字符串映射为 `false`，不会因字符串非空而发布。
其他字符串、数字、数组或对象返回 HTTP 422，JSON `detail` 指明 `body.release`。

此组既有 Agent 路由使用 `retcode/retmsg` 响应。更新成功为 HTTP 200：

```json
{"retcode": 0, "retmsg": "success", "data": true}
```

业务失败检查非零 `retcode`；缺失/无效认证为 HTTP 401、`code=401`。
版本写入、清理和 Canvas 更新处于同一数据库事务，任一步失败均回滚。
数据库提交后的 Redis 副本同步失败返回非零 `retcode` 与
`agent saved, but replica sync failed.`；数据库内容已保存，可重试同一请求同步副本。
数据库与 Redis 不构成分布式事务。

**GET** `/agents/{agent_id}` 的 `data.release` 表示当前画布的发布状态；
`last_publish_time` 表示已有发布版本的最近更新时间。保存草稿后，前者变为 `false`，
后者仍可存在。`/agents/{agent_id}/versions` 中每个版本的 `release` 独立表示该快照是否发布。
相同 DSL 重复保存复用最新版本；发布快照后的草稿保存另建版本，发布快照始终保留，
未发布版本只保留最新 20 个。

创建 `/agents/{agent_id}/sessions` 或首次调用 `/agents/chat/completions` 时传
`release: true`，使用最新发布快照，即使当前画布已有新草稿。已有会话继续使用创建时保存的 DSL。

### 运行发布版本的授权与错误

普通 **POST** `/agents/chat/completions` 首次传 `release: true`，或传已有 `session_id` 时，
先验证当前认证身份能访问该 Agent，再固定本次要运行的 DSL。
owner 可以运行；其他用户需要已加入 owner 的团队（成员关系 `status=1`，角色为
`normal` 或 `admin`），且画布 `permission` 为 `team`。
未接受邀请的 `invite` 角色和失效成员关系即使已有记录也不能运行，首次运行与已有会话均返回 403。
私有画布即使有团队 membership 也不能由其他用户运行。
更新/发布画布及显式 **POST** `/agents/{agent_id}/sessions` 仍只允许 owner。

准备阶段的失败在 SSE 响应头发送前返回 JSON，流式与非流式请求行为相同：

| 情况 | HTTP 状态 | 响应 |
|---|---|---|
| 缺失、无效或失效认证身份 | 401 | `code=401`，`message` |
| Agent 或会话不存在 | 404 | `retcode=102`，`retmsg`，`data=false` |
| 无运行权限 | 403 | `retcode=103`，`retmsg`，`data=false` |
| 首次发布运行找不到发布版本 | 409 | `retcode=102`，`retmsg=No available published version`，`data=false` |
| 其他准备失败 | 500 | `retcode=100`，`retmsg`，`data=false` |

调用方同时检查 HTTP 状态与业务码；此处是普通 Agent 运行路径的合同。
选中的发布 DSL 与版本标题由同一条快照记录取得，运行直接消费这些准备结果。
即使准备后出现新发布版本，本次也继续运行选中的快照；已有会话继续使用自己的 DSL。

运行中的错误在非流式请求中返回非零 `retcode`，不返回成功答案。
流式请求已经开始时，返回 `event=error`、`code=100`、`message` 及 `data.error`，
随后结束传输，不发送 `[DONE]`；成功流式完成才发送 `data:[DONE]`。
未处理的组件错误、显式 error 事件和运行异常不会被事件过滤吞掉。
失败会话记录错误和本次用户输入，不追加本次的成功助手答案；已有历史答案保留。
成功的 `message_end` 在运行结果持久化后才发送。

### 会话变量默认值与重置

Agent DSL 的 `variables` 保存定义，例如
`{"items": {"type": "array<string>", "value": ["seed"]}}`；
`globals["env.items"]` 保存本次运行值，组件通过 `{env.items}` 引用。
重置只恢复运行值，不改写 `variables.items.value`。`value` 非 `null` 时直接采用，
包括 `false`、`0`、`""`、`{}`、`[]`；object/list 在运行前深拷贝，append 不会污染默认值。
缺少 `value` 或为 `null` 时，number/boolean/object/array 分别恢复为
`0`/`false`/`{}`/`[]`，string、未知或缺少类型恢复为 `""`。
定义已存在但 `globals` 尚无对应键时也会初始化；序列化会保存这些运行值。

历史无变量 DSL 可省略 `variables`，或保留 `{}`、`[]`。其中空列表仅在 Canvas
运行视图中按空映射处理，保存的 DSL 仍为 `variables: []`，无需改写模板或已存会话。
reset 将无定义的 `env.*` 运行键恢复为 `""`；已有会话继续运行时保留这些运行值。
有变量定义时仍须使用名称到定义的映射；非空列表、`null`、字符串和数字不在此兼容范围内，
reset 不会将它们静默转换为空变量。

| 操作 | 变量与会话状态 |
|---|---|
| **POST** `/agents/{agent_id}/sessions`，body `{"release": false}` 或 `{"release": true}` | 从草稿或最新发布快照创建新会话，恢复默认值、清空 history/path；成功 `retcode=0`，新 ID 为 `data.id` |
| 普通 **POST** `/agents/chat/completions`，首次传 `release: true` | 首次运行发布快照并创建会话，恢复默认值；`stream` 可为 true/false |
| 同一路径传 `agent_id`、`session_id`、`query`、`stream` | 装载该会话保存的 DSL，继续运行值和历史；`release` 不替换已有会话 DSL |
| **POST** `/agents/{agent_id}/reset`，空 body | SQL Canvas 恢复变量默认值并清空运行状态，成功返回 `retcode=0` 和 `data` DSL；既有会话、版本和 Redis 编辑器副本保持原状态 |
| **DELETE** `/agents/{agent_id}/sessions/{session_id}` | 删除会话，连同只有它还在用的运行时文件（见下）；成功 `retcode=0`、`data=1` |
| **DELETE** `/agents/{agent_id}`（仅 owner） | 先逐个删除该 Agent 的会话及其文件，再删除 Agent；版本快照不在此删除；成功 `retcode=0`、`data=true` |
| **POST** `/agents/{agent_id}/components/{component_id}/debug`，body `{"params": {}}` | 从 SQL Canvas 建立临时运行实例并 reset；返回组件输出，不保存 Canvas 或会话状态 |

普通会话运行的 SSE 成功帧带本次 `session_id`，非流式成功响应为
`{"retcode": 0, "data": {"data": {"content": "..."}, "session_id": "..."}}`。
前端应将 Explore 当前选择的会话 ID 放入运行请求；切换选择后仍把在途结果归属到
发起请求的会话，禁止用该流返回的 ID 覆盖另一个已选会话。新建会话后使用 `data.id`。
运行失败沿用上一节的 HTTP/业务码及 SSE error 语义。

无 `session_id` 且 `release` 非 true 的普通运行使用 Redis 编辑器副本，并在运行前创建
`source=agent` 的 SQL 会话与不可变执行来源。后续用返回的 `session_id` 继续该会话保存的
DSL；草稿编辑、重新发布和请求身份字段不会替换其执行来源。显式创建草稿会话的入口仍可用。
`openai-compatible: true` 的消息适配路径另用 OpenAI 响应形状，不能套用普通 SSE 会话 ID 合同。

### 列表操作组件与历史 DSL

`ListOperations` 的参数位于 `components[component_id].obj.params`。
新建节点须显式保存整数 `operations_version: 2`，例如：

```json
{"query": "{begin@items}", "operations_version": 2, "operations": "nth", "n": -1, "strict": false}
```

| v2 操作 | `strict: false`（默认） | `strict: true` |
|---|---|---|
| `nth` | 正数按 1 起算，负数从末尾起算，返回单项数组；0 或越界返回 `[]` | 要求 `n != 0` 且 `abs(n) <= 列表长度`，否则报错 |
| `head` | 返回前 N 项；N < 1 返回 `[]`，N 超过长度返回全部 | 要求 `1 <= N <= 列表长度`，否则报错 |
| `tail` | 返回后 N 项，保持原顺序；N < 1 返回 `[]`，N 超过长度返回全部 | 要求 `1 <= N <= 列表长度`，否则报错 |

v2 省略或清空 `operations` 时默认 `nth`；旧名 `topN`（忽略大小写和两侧空白）
作为 `head` 的别名。`n` 默认 0，按 Python `int` 转换：整数、整数字符串、有限小数
（向 0 截断）和布尔值兼容；无法转换时按 0 处理，再执行上述范围规则。
`strict` 推荐传布尔值；字符串 `true/1/yes/on` 为真，忽略大小写与两侧空白，
其他字符串（包括 `false/0/no/off`）为假。

`operations_version` 缺失或为整数 1 时，始终保留历史语义：

| 历史操作 | 执行结果 | 显式转换为 v2 时的等价规则 |
|---|---|---|
| `topN` 或省略 `operations` | 前 N 项；N < 1 返回 `[]`，超长返回全部 | 改为 `head`，保留 n，`strict: false` |
| `head` | 第 N 项的单项数组；非正数或越界返回 `[]` | 改为 `nth`；转换后的 N > 0 时保留，否则置 0；`strict: false` |
| `tail` | 倒数第 N 项的单项数组；非正数或越界返回 `[]` | 改为 `nth`；转换后的 N > 0 时取 -N，否则置 0；`strict: false` |

历史参数中的冗余 `strict` 不改变执行。转换 n 时采用上面的 `int` 规则；
不能把历史负数 `head/tail` 直接改成负数 `nth`，否则会把原空结果改为有效单项。
保持版本 1 即可继续编辑和运行历史节点，无需转换或批量改写存储。
其他版本值（包括字符串 `"2"` 和布尔值）被拒绝，不能依据操作名或 strict 字段猜版本。

编辑器加载旧节点时应先确定版本 1，再合并默认字段，避免新建默认版本 2 覆盖历史语义。
导入、复制、保存和发布保留该标记。运行只在 DSL 副本中补齐历史版本 1，
会话序列化保留标记；运行及组件 debug 不改写原草稿、发布快照或 Redis 编辑器副本。
显式 reset 会保存重置后的 SQL Canvas，不改已有会话、版本和 Redis 副本。

输入值为 `null` 时按空列表处理，其他非列表值报 `TypeError`；strict 越界报 `ValueError`。
`filter/sort/drop_duplicates` 保持原行为。输出字段仍为 `result/first/last`，
空结果的 first/last 为 `null`。失败清空结果，不复用上一轮输出。
普通会话运行的错误沿用上一节非零业务码和 SSE error 合同；
普通发布运行在构造 Canvas 时发现无效版本，开流前返回 HTTP 500、`retcode=100`，不创建会话。
OpenAI 消息适配的 strict 失败返回 `{"error":{"message":"...","type":"server_error","code":100}}`；
流式失败发送同形状的 SSE 后结束，不发送成功 choices 或 `[DONE]`，非流式失败也不返回 choices。
失败会话保存本次用户输入及错误，不追加成功助手答案。

### Agent 草稿 runtime 结果

**POST** `/agents/chat/completions`，省略 session_id/release 时执行 owner 的草稿副本。
缺失副本从已授权 SQL 草稿初始化；已有副本保留运行状态。`query` 非空时优先，
否则使用 `question`；`custom_header` 传入 Canvas，身份仍由认证和服务端执行上下文确定。
`user_id` 仅选择隔离副本，不授予资源访问权，也不填入模型可见的 `sys.user_id`。
运行前保存认证用户、本次输入与固定执行来源；流式事件及非流式结果携带新 `session_id`。
失败或无事件也返回可恢复的 ID，保存本次输入和错误，不保存成功助手答案。

默认 `stream: true`；`stream: false` 返回 `retcode/retmsg` 信封，data 为终态事件，
其中 data.content 合并 message，data.reference 保留引用，data.structured 按组件 ID
归集；`return_trace: true` 才提供节点 trace。workflow_finished 保留 outputs，
user_inputs 表示已保存的等待输入状态，调用者提交 inputs 后继续，不表示工作流已全部完成。

执行结束、取消/完成 CAS、SQL 会话与 replica 提交确认后才发送成功终态与 `[DONE]`；
存储读取失败不当作副本缺失，非法副本不自动覆盖。异常、无结果或仅计时/空 structured、
取消获胜、提交锁/写入失败都不会返回业务成功。流式可已发送部分正文，失败后发送 error，
不发送成功终态或 `[DONE]`；断连仍按既有取消/终态竞态与运行资源清理处理。
成功日志保存正文、思考分隔标记、引用、DSL、structured、可选 trace 和等待输入状态；
SQL 失败不更新 replica，replica 失败会将同轮日志改记为失败后返回错误。SQL 与 Redis
仍是顺序提交，不提供两者之间的崩溃原子性。DataFlow 调试继续使用 Task/message_id 合同。

已有 session 分支在 SQL 保存成功后才交付终态/表单，每轮引用追加保存，读取兼容历史
单包/数组/按序号的字典；chunk citation map 保留 citation_id。会话不提交草稿 replica。

**会话的文件随会话删除。** 会话里的运行时文件有两类：用户消息附带的上传（消息的 `files`），以及运行中工具产出的文件
（图像工具的图片、MCP 工具返回的图片），后者在产出时记在该轮回答的 `generated_files` 上
（`id`、`name`、`mime_type`、`size`、`created_by`；没有留下回答的失败运行记在该轮的用户消息上）。归属在写入时记录，
不靠事后解析回答正文里的链接，与 Dify 的 `message_files`、LobeHub 的做法一致。

- 删除会话时，先确认删掉这两类文件里已没有其他会话（Agent 会话或普通对话）引用的那些，再删会话行。
  文件删除不能确认时会话保留，返回非零 `retcode` 和 `Session file cleanup could not be confirmed; retry deletion.`，可重试。
- 删谁名下的文件，由服务端记录的执行来源决定：会话由登录用户的运行创建时是该用户，否则是 Agent 的 owner；
  另加当前删除者自己。消息里的 `created_by` 只用来在这些归属内筛选，不能指向别人的文件；
  对象存储里的归属描述不符的文件不删。
- 删除 Agent 时逐个会话照此清理并各自提交；某个会话的文件删除不能确认时停下，已删的会话不回滚，
  Agent 和余下的会话保留，可重试。
- 两种情况不清理：没有执行来源记录的旧会话里，其他成员留下的文件；以及本功能之前的会话里只以链接写在回答正文中的图片。

### Agent 运行的进度事件

流式运行除正文外发送进度事件，让调用方在答案写出之前知道运行到哪一步、在等什么。
三条浏览器路径都发送：草稿运行、已有 `session_id` 或 `release: true` 的运行（**POST** `/agents/chat/completions`），
以及分享与嵌入（**POST** `/agentbots/{agent_id}/completions`）。

| 事件 | 时机 | `data` |
|---|---|---|
| `node_started` | 节点开始 | `component_id`、`component_name`、`component_type`、`thoughts` |
| `node_finished` | 节点结束 | 同上，另有 `inputs`、`outputs`、`error`、`elapsed_time` |
| `tool_call` | Agent 节点开始调用一个工具 | `call_id`、`component_id`、`tool`、`tool_type`、`status: "running"`、`args`、`args_truncated`、`expected_output` |
| `tool_result` | 该调用结束 | `call_id`、`component_id`、`tool`、`tool_type`、`status: "completed"` 或 `"failed"`、`duration_ms`、`error`、`error_code`、`files` |
| `node_warning` | 节点照常运行，但有一项配置没有生效 | `component_id`、`type`、`feature`、`model` |

- 一次调用的两条事件用同一个 `call_id`；`tool` 是对话模型调用的函数名，`tool_type` 是工具种类（画布组件名，MCP 工具为 `MCP`）。
  事件名与字段取上游 RAGFlow Chat 路径的工具事件（`tool_call` → `tool_result`，同一调用 ID 原地更新），
  与 AI SDK、LibreChat 的工具生命周期一致。
- `tool_result` 只说结果的状态，不带工具的返回内容；内容仍由模型写进正文，事后可在运行日志里看。
- `args` 是脱敏后的调用参数，序列化超过 2048 字符时截断并置 `args_truncated: true`；`error` 最长 500 字符。
- `expected_output` 可选，由工具声明这次调用将产出什么，供调用方预留位置；目前只有图像工具给出
  `{"type": "image", "count": 张数, "size": "宽x高"}`，尺寸未定时没有 `size`。
- `files` 可选，是这次调用产出的文件（`id`、`name`、`url`、`mime_type`、`size`），随调用结束送达，早于模型写完正文。
- `error_code` 是失败的类别，可据以给出固定说明：`moderation_blocked`（服务商的内容审核拒绝）、
  `invalid_arguments`（模型给的参数不对）、`not_configured`（工具没配好，例如没选模型）、`unknown_tool`、
  `tool_error`（工具自己说明的其他失败）、`mcp_error`（MCP 服务端回报的错误，或连不上、超时）、
  `internal_error`（工具里没有预料到的异常）。
- 失败时对话模型读到什么，按异常的类型分，不按文本猜：工具作者写给模型看的失败（`common.exceptions.ToolError`，
  对应 MCP 的 `ToolError`）原样给模型；其他异常只给一句固定的话 `An error occurred while running the tool.`
  （OpenAI Agents SDK 的默认文本），异常原文不进模型的上下文，因此也不会被转述给用户。原文在 `tool_result.error`
  （`internal_error` 时形如 `异常类型: 原文`）和服务端日志里。MCP 服务端自己回报的错误内容仍给模型（协议本意），
  这次调用记为失败。身份委托策略拒绝一次 MCP 调用（`McpDelegationError`）也是写给模型看的失败：模型读到固定的
  `MCP delegation rejected`，事件里记为 `mcp_error`，不发出任何远端请求。
- 工具失败不等于节点失败：对话模型读到失败后通常继续作答，节点仍以 `node_finished` 正常结束。
- `node_warning` 目前只有一种：`{"type": "unsupported", "feature": "tools"}`，表示 Agent 节点挂了工具，
  而所选的对话模型没有开启工具调用，这次运行不把工具交给它，模型照常作答（`model` 是模型名）。
  形状取 Vercel AI SDK 的调用警告。它只发给搭建者；发布版本的运行、分享与嵌入路径不发送。
- 只给搭建者看的字段是 `tool_call.args`、`tool_call.args_truncated`、`tool_result.error` 和 `node_started.thoughts`
  （其中有模型写的提示词和服务商的原话）。谁是搭建者由运行自己的记录决定，不看本次请求带不带 `release`：
  运行自己草稿的 owner，以及由草稿运行创建的会话的后续轮次，收到完整事件；发布版本的运行、它创建的会话的后续轮次
  （这些请求只带 `session_id`），以及没有执行来源记录的旧会话，不发送这四个字段。分享与嵌入路径不发送前三个，
  `node_started.thoughts` 沿用原有行为。
- 进度事件不落库，会话历史里没有它们；历史记录仍用运行日志。
- 持令牌的 SDK 路径（`bot_api.agent_completions`）保持原有的事件集合，不发送 `node_started` 和工具事件。

**保活**：Agent 的 SSE 响应在 15 秒没有数据时发送一行注释 `: keep-alive`，直到流结束，避免一次几十秒的工具调用被反向代理
当作空闲连接掐断（上游 RAGFlow 的 Chat 流同为 15 秒注释行）。按 SSE 规范，以 `:` 开头的行是注释，
解析方应忽略；本仓的 SDK、CLI 和渠道只读 `data:` 行。SDK 路径的普通流式响应没有保活。

调用方应忽略不认识的事件名和注释行。

### 文档批量上传结果

`POST /datasets/{dataset_id}/documents` 逐文件上传，不自动启动解析。
全部成功时返回 `code=0`。部分成功时返回 HTTP 200、业务码 `500` 和逐项错误 `message`。
两种情况下 `data` 都是已成功创建的文档数组。默认使用映射字段（含 `dataset_id`、`run=UNSTART`），
`return_raw_files=true` 时保留原始字段（含 `kb_id`）。不返回文件字节。全部失败时没有成功清单。

从旧版升级时，读取部分成功结果的客户端需要从 `data.uploaded` 切换到 `data` 数组。
启用上传后解析时只提交已确认的文档 ID，重试只上传剩余失败文件。

新建文档时，每个文件的文档、文件记录、关联和数据集计数一起提交。数据库写入失败后，
服务重新检查文件和缩略图的引用，再清理没有引用的新对象。若错误提示无法确认清理结果，
请先刷新文档列表核实已提交的文件。对象存储和数据库之间仍有进程中断窗口。

### 上传到文件管理

**POST** `/files` 使用 `multipart/form-data`。以 `file` 传一个或多个文件，可用
`parent_id` 指定目标文件夹。相同路径的 JSON 创建目录请求独立处理。

部署变量 `MAX_MULTIPART_CONTENT_LENGTH` 以字节限制整个请求，包括所有文件、普通字段和
multipart 边界。未设置或仅有空白时读取 `MAX_CONTENT_LENGTH`。缺省、非正数、非十进制整数或
超出有符号 64 位范围时使用 1 GiB。超限返回 HTTP 413，不创建目录或存储对象。
独立的文档上传接口和技能包的单文件、总大小限制仍各自生效。

### 文件关联数据集

**POST** `/files/link-to-datasets`，支持 Web JWT 或 API Key。请求体必须包含非空的
`file_ids` 数组和 `kb_ids` 数组。每项均为非空 ID。重复 ID 合并，缺失字段、
`null`、空白 ID、重复字段、未知字段及非法模式均被拒绝。

**迁移提示**　缺省模式为 `replace`。曾经依赖默认追加的调用方，升级前须显式传
`?mode=add`。目录和批量追加应使用该模式。

|模式|请求体示例|对文件 F 的影响|
|---|---|---|
|`add`|`{"file_ids":["F"],"kb_ids":["B"]}`|追加 B，保留现有关联|
|`replace` 或缺省|`{"file_ids":["F"],"kb_ids":[]}`|解除所有关联|
|`replace`|`{"file_ids":["F"],"kb_ids":["B"],"remove_kb_ids":[]}`|确保 B 存在，保留其他关联|
|`replace`|`{"file_ids":["F"],"kb_ids":["B"],"remove_kb_ids":["A"]}`|追加 B，只解除 A|

`remove_kb_ids` 仅在 `replace` 模式下允许非空，与 `kb_ids` 不得重叠。
省略时执行完整替换，移除所有未选中的关联。编辑部分关联时请显式列出移除范围，避免误删其他人新建的关联。
目录和展开后的普通文件、目标数据集及待解除的数据集都须通过授权。Skills 资产不可直接关联。
无可用叶子文件时操作成功且无写入。

Python 返回 `retcode=0,data=true` 时，追加请求已受理，替换请求已完成。Go 的成功响应使用
`code=0,data=true`，表示转换和清理已完成。追加后应重新读取文件列表确认实际关联。
解除关联会删除对应文档和解析结果并取消任务，保留源文件和仍选中的文档。
转换先补充缺失关联再清理旧文档。失败时已提交的部分可能保留，请先刷新列表核对，再重试未完成的差异。
旧 `/file/convert` 已退出，返回 HTTP 404。

### 分享与嵌入 Agent 的补全

**POST** `/agentbots/{agent_id}/completions`（完整路径 `/api/v1/agentbots/{agent_id}/completions`）。
使用 `Authorization: Bearer <beta token>`；普通 API Key 或 web JWT 不能替代 beta token。
请求包含 `query`（也兼容 `question`）、`inputs`、`files`、`session_id`、`stream` 和 `release`。
省略 `stream` 时默认 true。body 的 release 缺失/为 null 时才采用同名 query 参数；
首次 `release: true` 运行发布快照，已有会话继续自己的 DSL。
`audio_output` 见 [Agent 回答的语音](#agent-回答的语音)。

`stream: false` 消费完整执行，检查每一帧错误并聚合 message 内容和引用。
成功使用 SDK 的 `code` 外层，data 为终态对象，不是 started 帧的 SSE 字符串：

```json
{"code": 0, "data": {"event": "message_end", "session_id": "session-id", "data": {"content": "[\"a\", \"b\"]", "reference": {}}}}
```

没有 Message 的已完成工作流可以返回 `event=workflow_finished`，保留 `data.outputs`。
等待用户输入返回 `code=0`、`data.event=user_inputs`，保留 `data.inputs/tips`，
`data.content` 为本轮已输出的提示内容；它表示暂停等待，调用方填表后用同一 session_id 继续。
共享执行在落库后才发送缓冲的 message_end，非流式返回优先保留等待输入终态。
首个 started、部分正文和没有终态的 EOF 均不能作为成功返回。
异常、坏事件、非零帧或 strict 失败返回 `{"code":102,"message":"..."}`，不带成功 data。
错误不被包装成 `**ERROR**` 的成功答案。

`stream: true` 保持共享 SSE 事件合同，含 message、workflow_finished、message_end 或
user_inputs；此入口不额外发送 `[DONE]`。strict 失败发送非零 code 的 error 帧后结束，
不产生本次的成功答案或 message_end。失败会话保存用户输入/errors/运行 DSL，
成功运行完整保存消息与结果；生成器在完成、出错和关闭时均释放。

缺失/无效 beta 凭据返回 HTTP 401、`retcode=109`、`retmsg`、`data=false`。
补全、读取输入表单和读取工具日志都要求 Agent 属于该 beta token 的租户。
已绑定具体资源的 token 还须匹配资源类型和 ID。通过令牌校验后，若租户不拥有该 Agent，
服务端在开启 SSE 前返回 HTTP 200 和 JSON `{"code":102,"message":"Agent not found."}`，
不执行 Canvas 或创建会话。
此节是活动 agentbots 路由；未注册的 `/agents/{id}/completions` 仍返回 404。

### 分享与嵌入页查看工具进度

**GET** `/agentbots/{agent_id}/logs/{message_id}` 使用分享链接的 beta token。
传入运行事件里的 `message_id`。服务端按 Agent 与消息定位本次运行，返回 `code=0`，
`data` 是按组件分组的工具调用列表。每项提供 `component_id` 和 `trace`，
每次调用只包含 `path`、`tool_name` 和 `elapsed_time`。工具参数和原始结果仅供搭建者查看。
日志自最后一次工具调用起保留 10 分钟。没有记录或已过期时，`data` 为空对象。
存储不可用时返回非零业务码。

### Webhook 的访问控制

生产 Python 入口 `/agents/{agent_id}/webhook` 按 Begin 节点的 `params.security` 验证请求。
**升级前请检查既有 Webhook**。缺少安全配置或未明确允许匿名访问的无认证配置会被拒绝。
需要公开访问时，在编辑器中明确开启匿名访问，保存后的配置为
`{"auth_type":"none","allow_anonymous":true}`。也可以配置 `token`、`basic` 或 `jwt`。
未指定上限时，单次请求体最多 10 MiB，每个 Agent 的默认令牌桶容量 60，每分钟补充 60 次。
开启匿名访问仍会执行请求大小、IP 白名单和限流检查。

`/agents/{agent_id}/webhook/test` 与 **GET** `/agents/{agent_id}/webhook/logs`
仅供 Agent 所有者使用。测试请求的 `Authorization` 用于验证平台身份。
Webhook 自身的 Basic、JWT 或指定 `Authorization` 为令牌头的认证请改放
`X-Webhook-Authorization`。其他自定义令牌头使用配置的原名。
认证头和 Cookie 会在传入工作流前移除。

### 分享与嵌入页读取本会话生成的图片

**GET** `/agentbots/{agent_id}/sessions/{session_id}/images/{file_id}`
（完整路径 `/api/v1/agentbots/{agent_id}/sessions/{session_id}/images/{file_id}`）。
使用 `Authorization: Bearer <beta token>`；JWT 和普通 API Key 不能替代。
它只读一种图片：这个 Agent 的这个会话里，由工具（出图工具，或返回图片的 MCP 工具）在一次不带登录身份的运行中生成的图片。
`session_id` 是补全流里返回的那个；`file_id` 取自回答里的链接 `/api/v1/documents/runtime/<file_id>/image`，
链接本身不变，分享页和嵌入页把它换到本路径读取。

放行需要同时满足：Agent 属于 beta token 的租户；会话属于该 Agent；文件自己的记录写明它出自这个 Agent、这个会话，
且那次运行没有登录身份；字节是完整受支持的 raster 图片。记录由服务器在存图时写下，请求里的任何字段都不构成授权。
别的会话或别的 Agent 的图、登录用户运行时生成的图、访客上传的附件、知识库图片，以及这项记录上线前生成的图，
都按“图片不可用”回答，与文件不存在无法区分。

成功与失败的响应形状、响应头和错误表与下文[读取缩略图和图片](#读取缩略图和图片)相同；
缺失、无效或有歧义的 beta token 返回 HTTP 401、`code:401`。token 每次请求都重新查库，删除或更换后旧 token 立即读不到。

## 对话 API

### 上传运行时附件

**POST** `/documents/upload`（完整路径 `/api/v1/documents/upload`）。

上传聊天、Agent 或 MCP 输入用的附件，返回运行时文件元数据。
文件存入已认证 owner 的 `<owner>-downloads` 空间；本接口不创建 dataset 文档，
不启动解析或索引。聊天取件时才由附件消费者读取并解析文件。

认证使用 `Authorization: Bearer <token>`，接受 web 会话 JWT 或 SDK API Key。
两种凭据都需要有效用户及个人 owner membership；`created_by` 由服务器确定，
不能通过请求指定 owner、storage key 或 dataset。

| 输入 | 规则 |
|---|---|
| multipart `file` | 一个或多个文件，多个文件重复使用字段名 `file`；每个字段须有文件名 |
| query `url` | 单个 HTTP/HTTPS URL，与 `file` 互斥，必须提供其中一种输入 |

例如上传两个文件：

```bash
curl -X POST 'http://localhost:8123/api/v1/documents/upload' \
  -H 'Authorization: Bearer YOUR_TOKEN' \
  -F 'file=@notes.txt' -F 'file=@image.png'
```

单文件或单 URL 的 `data` 为对象，多文件为对象数组，文件顺序与输入相同。
成功体为 `{"code":0,"data":...}`，每个对象具有以下字段：

| 字段 | 含义 |
|---|---|
| `id` | 随机存储 location，供附件取件使用；不是 dataset document ID |
| `name`, `extension`, `mime_type` | 文件名、扩展名及内容类型；URL 生成 PDF 时使用 `application/pdf` |
| `size` | 实际存储字节数，PDF 修复后按修复结果计算 |
| `created_by`, `created_at` | 服务器认证 owner ID、Unix 时间秒数 |
| `preview_url` | 当前为 `null` |

缺输入、混合输入、空文件字段、不安全 URL 或失败的 URL 抓取返回 HTTP 200、
`code=101`、`message`，不返回成功 `data`。存储及其他执行失败为 `code=100`。
缺失/无效凭据、失效 owner membership 返回 HTTP 401、`code=401`。
调用方须同时检查 HTTP 状态和业务码。

多个文件中途失败时，service 对本次已写对象执行补偿删除并检查存在状态；
同时删除本批服务器描述登记，不会删除历史对象。描述登记失败也会补偿对应文件。
无法确认清理时仍返回非零业务码，并明确说明 cleanup 未能确认。
取消请求会等待正在进行的写入后补偿；这不是对象存储事务，进程被强制终止、
存储不可达时不能保证补偿完成。

URL 的初始地址、DNS 与每个 HTTP redirect 都校验；浏览器 HTTP 请求通过
DNS 绑定的转发取件，浏览器自己的其他网络流量走拒绝连接的代理。
内网/保留地址、无法验证的目的地及 WebSocket 被阻断；只转发 GET/HEAD，
不转发浏览器 cookie/Authorization，也不使用环境代理替代 DNS 绑定。
URL 模式生成 PDF 或网页 Markdown，仍需可用的 Chromium 运行资源。

MCP 聊天 `POST /v1/llm/enhanced_chat_sse` 的 `files` 保持文件 ID 字符串数组，
例如 `{"files":["上传响应中的id"], ...}`。服务器在当前认证用户的 downloads 空间
恢复上传时登记的描述，读取对象并通过 Canvas/FileService 解析；不能由客户端
`created_by`、自造描述或消息中的 URL 选择其他 owner。文字进入本轮用户消息，
图片通过现有模型 `images` 路径传递。普通/结构化、工具/无工具和非流式使用同一取件逻辑。
每次调用清空旧附件；历史上传没有可信登记时须重新上传，不能凭 ID 猜测所属用户。

附件 ID 不存在、属于其他用户、描述/对象缺失或解析失败时，聊天在发送 SSE 前返回
HTTP 400 和 `detail`。开始回答后发生模型等执行错误，SSE 发送 `retcode=500` 后终止，
不再发送 `retcode=0, data=true` 的成功完成帧；非流式执行失败返回 HTTP 500。
成功的 SSE 帧格式保持原协议。

`POST /v1/document/upload_info` 已移除；聊天附件上传使用
`POST /api/v1/documents/upload` 和上述 `file`、`code/data` 合同。
旧路径返回 HTTP 404、`code=404`、`data=null`，不再出现在 OpenAPI 中。
SDK 已有 `POST /api/v1/files/upload_info` 继续使用 multipart 字段 `files` 及
`code/data` 响应，与新入口复用上传 service。

旧的临时 URL/文件转文本入口 `POST /v1/document/parse` 已移除，返回 HTTP 404、
`code=404`、`data=null`，OpenAPI 不再提供该操作。
`POST /api/v1/datasets/{dataset_id}/documents/parse` 继续接收 JSON `document_ids`，
经共用的入库服务调度数据集文档，返回任务提交结果。旧的 `POST /api/v1/datasets/{dataset_id}/chunks`
已退役。配置了入库流水线的数据集可用 `POST /api/v1/documents/ingest` 启动或取消，
请求示例为 `{"doc_ids":["document_id"],"run":"1","delete":false}`。
会话解析入库入口 `POST /v1/document/upload_and_parse` 已移除，所有请求均返回
HTTP 404、`code=404`、`data=null`，OpenAPI 不再提供该操作，不上传、解析或调度任务。
该入口原来把文件写入会话绑定的知识库并同步完成解析入库；这项能力已退役。
运行时附件入口返回可信附件描述，继续支持聊天内容提取，它不会自动执行上述会话入库流程。
Explore 和 MCP 页面共用上传状态作为附件列表、取消和发送资格的唯一来源。移除会取消
本次上传请求，迟到结果不恢复卡片；失败或已移除的附件不进入后续聊天请求。
Explore 保留重试，MCP 沿用现有无重试 UI。浏览器移除/取消不承诺删除服务端已经登记的
运行时对象；成功聊天仍按上述可信描述取件与提取合同处理。
写作参考资料 `POST /v1/write/api/reference-materials/parse` 仍接收 `chapter_id` 和
`file`，通过共享文件解析服务生成文本并保存参考资料；成功返回 `retcode=0` 和资料摘要。

### 创建聊天会话

为指定的聊天助手创建一个新的会话。

**请求**

```
POST /chats/{chat_id}/sessions
```

**请求体**

```json
{
  "name": "New session",
  "user_id": "string"
}
```

| 参数 | 类型 | 必需 | 说明 |
|------|------|------|------|
| chat_id | string | 是 | 聊天助手 ID |
| name | string | 否 | 会话名称，默认 `New session` |
| user_id | string | 否 | 兼容字段；创建时忽略客户端值，归属取认证用户 |

**响应**

```json
{
  "code": 0,
  "data": {
    "id": "session-uuid",
    "name": "New Chat",
    "chat_id": "chat-uuid",
    "messages": [
      {
        "role": "assistant",
        "content": "Hi! I'm your assistant. What can I do for you?"
      }
    ]
  }
}
```

### 列出聊天会话

列出指定聊天助手下的会话。

**请求**

```
GET /chats/{chat_id}/sessions?page=1&page_size=30&orderby=create_time&desc=true&name=&id=&user_id=
```

| 参数 | 类型 | 必需 | 说明 |
|------|------|------|------|
| chat_id | string | 是 | 聊天助手 ID |
| page | integer | 否 | 页码，默认 1 |
| page_size | integer | 否 | 每页数量，默认 30；传 0 时不分页 |
| orderby | string | 否 | 排序字段，默认 `create_time` |
| desc | boolean | 否 | 是否倒序，默认 true |
| name | string | 否 | 按会话名称过滤 |
| id | string | 否 | 按会话 ID 过滤 |
| user_id | string | 否 | 按业务侧用户标识过滤 |

### 获取聊天会话

获取指定聊天助手下的单个会话。

**请求**

```
GET /chats/{chat_id}/sessions/{session_id}
```

### 更新聊天会话

更新指定对话下的会话名称。请求体不能是空对象。名称去掉两端空白后不能为空，最多保存前 255 个字符。

**请求**

```
PATCH /chats/{chat_id}/sessions/{session_id}
```

**请求体**

```json
{
  "name": "Updated session name"
}
```

`message`、`messages` 和 `reference` 不允许通过该接口修改，客户端不能更改会话归属。
旧 `PUT /chats/{chat_id}/sessions/{session_id}` 已退出；此前文档残留的 PUT 为漏更新，
当前仅提供 PATCH。向同一会话路径发送 PUT 返回 HTTP 405，不更新会话。

### 删除聊天会话

批量删除指定聊天助手下的会话。

**请求**

```
DELETE /chats/{chat_id}/sessions
```

**请求体**

```json
{
  "ids": ["session-uuid"],
  "delete_all": false
}
```

### 删除会话消息

删除指定会话中的一条用户消息及其对应助手回复。

**请求**

```
DELETE /chats/{chat_id}/sessions/{session_id}/messages/{msg_id}
```

### 更新消息反馈

更新指定助手消息的点赞或反馈。

**请求**

```
PUT /chats/{chat_id}/sessions/{session_id}/messages/{msg_id}/feedback
```

**请求体**

```json
{
  "thumbup": false,
  "feedback": "The answer is not accurate."
}
```

### 会话补全

通过一个入口直接聊天或继续聊天助手的会话。省略 `chat_id` 时直接使用租户默认聊天模型，
也可用 `llm_id` 指定模型，直接聊天不保存会话。提供 `chat_id` 但省略 `session_id` 时
为该助手新建会话，两者都提供时继续指定会话。

**请求**

```
POST /chat/completions
```

**请求体**

```json
{
  "chat_id": "chat-uuid",
  "session_id": "session-uuid",
  "question": "hi"
}
```

将上面的 JSON 保存为 `request.json`，填入可访问的助手和会话 ID。
`MULTIRAG_URL` 填服务地址，例如 `http://localhost:8123`，`MULTIRAG_TOKEN` 填 API Key 或会话 JWT。

```bash
curl --no-buffer --request POST "${MULTIRAG_URL}/api/v1/chat/completions" \
  --header "Authorization: Bearer ${MULTIRAG_TOKEN}" \
  --header 'Content-Type: application/json' \
  --data @request.json
```

可传 `messages` 或 `question`；同时提供时采用 `messages`，其最后一项必须是用户消息。
已有会话默认以服务端历史加本次最后一条用户消息生成回答，避免重复提交历史。
需要按客户端选择的分支重放完整历史时，显式传布尔值
`pass_all_history_messages: true`；省略或 `false` 使用服务端历史。
普通会话可用 `pass_all_history_messages: true` 按所选分支重新生成回答。
临时模型比较只传 `store_history_messages: false`，不传会话 ID 或重放历史开关。
`session_id` 可由 `conversation_id` 回落，两者同时提供时必须一致；
提供会话 ID 时必须同时提供 `chat_id`，且会话须隶属于当前租户拥有的指定助手。
请求身份和新会话归属取自认证凭据。

可用 `reasoning` 设置本轮检索深度。整数 `0` 关闭深度检索，保留常规检索。
`1` 只检索一轮，`2`、`3`、`4` 分别允许最多两、三、四层。每层每个问题最多拆成
三个子问题，信息足够时提前结束。需要助手有可用的知识库或联网检索源。
省略或传 `null` 沿用助手设置。旧布尔值 `true` 启用深度检索（默认三层），
`false` 沿用助手设置。该参数不修改助手配置，也不控制模型自身的思考。

可用 `doc_ids` 把本次提问限定在助手知识库里的几份文档，多个文档 ID 用逗号分隔，
例如 `"doc_ids": "doc-1,doc-2"`。使用 `messages` 时也可写在最后一条用户消息里，格式为数组：
`{"role": "user", "content": "hi", "doc_ids": ["doc-1", "doc-2"]}`。两处同时提供时必须一致。

- 只影响这一次提问，下一次不带 `doc_ids` 就恢复检索全部文档。
- 限定的文档 ID 随该条用户消息保存，读取会话时在 `messages[].doc_ids` 返回。
- 不限定时省略该参数。空字符串和空数组返回 HTTP 422，不会当作不限定。
- 需要 `chat_id`，且助手已关联知识库，否则返回错误。
- 助手设有元数据过滤时，只检索同时满足两个条件的文档。不属于该助手知识库的 ID 检索不到内容。
- 限定文档后不使用表格的 SQL 查询、目录增强和知识图谱检索，它们无法按文档过滤。
  联网检索不受影响，由 `internet` 控制。

#### 流式响应示例

`stream` 默认为 `true`，`legacy` 默认为 `false`。设为 `stream: false` 时返回 JSON，
`legacy` 只影响 SSE。以下示例保留了与文本组装有关的字段，实际会话帧还包含
`id`、`chat_id`、`session_id` 和 `reference`。

默认模式按顺序追加 `final: false` 帧的 `data.answer`。模型有思考内容时，
`start_to_think` 和 `end_to_think` 标出其范围。收到 `final: true` 时应用终帧的
`reference` 等元数据。若该帧的 `answer` 非空，将累积文本整体替换为该完整答案，
其中可能包含新增的引用标记。若 `answer` 为空，保留此前累积的文本。

```text
data:{"code":0,"message":"","data":{"answer":"","final":false,"start_to_think":true}}

data:{"code":0,"message":"","data":{"answer":"reason","final":false}}

data:{"code":0,"message":"","data":{"answer":"","final":false,"end_to_think":true}}

data:{"code":0,"message":"","data":{"answer":"an","final":false}}

data:{"code":0,"message":"","data":{"answer":"","final":false}}

data:{"code":0,"message":"","data":{"answer":"swer","final":false}}

data:{"code":0,"message":"","data":{"answer":"","final":true}}

data:{"code":0,"message":"","data":true}
```

在相同请求的 JSON 顶层加 `"legacy": true` 后，每个文本帧的 `answer` 都是
截至该帧的累积快照。思考标记以内嵌的 `<think>...</think>` 表示，帧中省略
`start_to_think` 和 `end_to_think`。更新显示时用快照替换前一帧文本。

```text
data:{"code":0,"message":"","data":{"answer":"<think>","final":false}}

data:{"code":0,"message":"","data":{"answer":"<think>reason","final":false}}

data:{"code":0,"message":"","data":{"answer":"<think>reason</think>","final":false}}

data:{"code":0,"message":"","data":{"answer":"<think>reason</think>an","final":false}}

data:{"code":0,"message":"","data":{"answer":"<think>reason</think>answer","final":false}}

data:{"code":0,"message":"","data":{"answer":"<think>reason</think>answer","final":true}}

data:{"code":0,"message":"","data":true}
```

两种模式均以 `{"code":0,"message":"","data":true}` 确认成功结束，已有会话在发送前保存。
若流中出现非零 `code`，该请求失败，即使此前已收到 `final: true`。

#### 回答的语音

应用开了文字转语音（`prompt_config.tts`）时，响应的 `data.audio_binary` 带着 hex 编码的
MP3 音频，每段都会合成并计费。流式响应的文字不等声音：声音按文字的顺序放在单独的帧里，
这些帧的 `answer` 为空（`legacy` 模式下是当前的累积快照），`final: true` 的帧在最后一段声音之后。
不播放这些音频的客户端应传 `audio_output: "none"`：
本次请求只返回文字，不调用语音模型，也不修改应用配置，不影响引用和会话保存。
`audio_output` 只接受 `"configured"` 和 `"none"`，省略时为 `"configured"`，按应用的设置合成。
Web 总是传 `"none"`，需要朗读时在回答完成后调用 `/chat/audio/speech`。
OpenAI 兼容入口的响应放不下音频，因此从不合成。

旧应用补全入口 `/v1/conversation/completion` 有独立的完整历史合同，`audio_output` 的含义相同。

### 对话补全

此 SDK 入口继续提供按助手 ID 的 `question` 合同。新会话的首个请求返回助手开场白，
传会话 ID 后可流式或非流式提问。使用 `messages` 或选择 SSE 格式时调用
[会话补全](#会话补全)。

**请求**

```
POST /chats/{chat_id}/completions
```

**请求体**

```json
{
  "question": "Hello, how are you?",
  "session_id": "string",
  "stream": true,
  "metadata_condition": {
    "logic": "and",
    "conditions": []
  }
}
```

| 参数 | 类型 | 必需 | 说明 |
|------|------|------|------|
| chat_id | string | 是 | 聊天助手 ID |
| question | string | 否 | 用户问题 |
| session_id | string | 否 | 对话会话 ID |
| stream | boolean | 否 | 是否流式输出，默认 true |
| metadata_condition | object | 否 | 元数据过滤条件 |

**非流式响应**

```json
{
  "code": 0,
  "data": {
    "answer": "I'm doing well, thank you!",
    "reference": {"chunks": [], "doc_aggs": []},
    "id": "message-uuid",
    "session_id": "session-uuid"
  }
}
```

旧会话路径 `/chats/{chat_id}/sessions/{session_id}/completions` 已退出，返回 HTTP 404。

**OpenAI 兼容补全**

使用已有聊天助手的 ID、API Key 和 OpenAI 风格的 `messages` 请求：

```
POST /openai/{chat_id}/chat/completions
```

`model` 必填；传 `"model"` 使用聊天助手已配置的模型，传具体模型名（例如 `glm-4-flash@ZHIPU-AI`）时必须是当前租户可用的聊天模型。`messages` 最后一条必须为用户消息；文本数组内容支持 `type: "text"`，图片等非文本内容会返回参数错误。省略 `stream` 时返回非流式响应，设为 `true` 则返回 SSE。旧路径 `/chats_openai/{chat_id}/chat/completions` 已退出，返回 HTTP 404。

此 OpenAI 入口按请求中的 `messages` 生成回答，不读取或写入持久会话；
传入 `session_id` 也不会改变该行为。需要保存历史时使用上述 REST 会话补全。

可在 `extra_body` 中设置 `reference: true`、`reference_metadata: {"include": true, "fields": ["author"]}` 和 `metadata_condition`。非流式引用位于 `choices[0].message.reference`；流式引用及完整最终正文位于收尾帧的 `choices[0].delta.reference` 和 `final_content`。引用切片的 `document_metadata` 只包含请求的字段。

Python OpenAI 客户端的 `base_url` 应设为 `http://<your-server>:8123/api/v1/openai/{chat_id}`，再调用 `client.chat.completions.create(...)`；客户端会自行追加 `/chat/completions`。客户端还会把 `extra_body` 中的 `reference` 等参数合并到请求 JSON 顶层；直接发送 HTTP 时也可将这些参数放在 JSON 的 `extra_body` 对象中，无需双重嵌套。

**流式响应 (SSE)**

```
data: {"id":"chatcmpl-chat-id","choices":[{"delta":{"content":"I'm"}}]}

data: {"id":"chatcmpl-chat-id","choices":[{"delta":{"content":" doing"}}]}

data: {"id":"chatcmpl-chat-id","choices":[{"delta":{"content":" well"}}]}

data: {"id":"chatcmpl-chat-id","choices":[{"delta":{},"finish_reason":"stop"}],"usage":{"prompt_tokens":5,"completion_tokens":3,"total_tokens":8}}

data: [DONE]
```

## 知识库 API

### 列出知识库

获取当前用户的所有知识库。

**请求**

```
GET /datasets
```

**查询参数**

| 参数 | 类型 | 说明 |
|------|------|------|
| page | integer | 页码，默认 1 |
| page_size | integer | 每页数量，默认 20 |
| name | string | 按名称搜索 |

**响应**

```json
{
  "code": 0,
  "data": {
    "total": 10,
    "items": [
      {
        "id": "dataset-uuid",
        "name": "My Knowledge Base",
        "description": "Description",
        "document_count": 5,
        "chunk_count": 100,
        "embedding_model": "BAAI/bge-m3",
        "created_at": "2024-01-01T00:00:00Z"
      }
    ]
  }
}
```

### 创建知识库

创建一个新的知识库。

REST 数据集业务响应使用 `code/message/data`；认证失败仍沿用公共 `retcode/retmsg` 信封。
`avatar` 可省略、为 `null` 或空字符串；
非空值仍按支持的图片 MIME/base64 格式校验。`embedding_model: null` 使用租户默认模型，
显式模型仍须通过当前租户的可用性校验。

**请求**

```
POST /datasets
```

**请求体**

```json
{
  "name": "string",
  "description": "string",
  "embedding_model": "string",
  "chunk_method": "string",
  "parser_config": {
    "chunk_token_num": 512,
    "layout_recognize": true,
    "parent_child": {
      "use_parent_child": true,
      "children_delimiter": "\n"
    }
  }
}
```

| 参数 | 类型 | 必需 | 说明 |
|------|------|------|------|
| name | string | 是 | 知识库名称 |
| description | string | 否 | 描述 |
| embedding_model | string | 否 | Embedding 模型 |
| chunk_method | string | 否 | 分块方法：naive, manual, qa, etc. |
| parser_config | object | 否 | 解析配置 |

`parser_config.parent_child` 用于启用 parent-child 分块。启用后，系统会先按普通配置生成父分块，再用 `children_delimiter` 将父分块拆成更小的子分块用于向量匹配；检索命中子分块时，会把父分块全文作为上下文返回给大模型。

| 参数 | 类型 | 必需 | 说明 |
|------|------|------|------|
| parser_config.parent_child.use_parent_child | boolean | 否 | 是否启用 parent-child 分块，默认 `false` |
| parser_config.parent_child.children_delimiter | string | 否 | 子分块分隔符，默认 `"\n"`，仅在 `use_parent_child=true` 时生效 |

**响应**

```json
{
  "code": 0,
  "data": {
    "id": "dataset-uuid",
    "name": "My Knowledge Base",
    "created_at": "2024-01-01T00:00:00Z"
  }
}
```

### 更新知识库

更新指定知识库的基础信息、分块方法或解析配置。

此处 `PUT` 保留未提供字段；`parser_config` 按已有配置递归合并，未知扩展保留。
省略 `built_in_metadata` 保留原值，显式 `built_in_metadata: []` 清空该选择。
空 `avatar` 可保存；非法非空 MIME、类型及越界 pagerank 在写入前拒绝，`pagerank: 0` 合法。

**请求**

```
PUT /datasets/{dataset_id}
```

**请求体**

```json
{
  "name": "string",
  "description": "string",
  "embedding_model": "string",
  "chunk_method": "naive",
  "parser_config": {
    "parent_child": {
      "use_parent_child": true,
      "children_delimiter": "\n"
    }
  }
}
```

| 参数 | 类型 | 必需 | 说明 |
|------|------|------|------|
| dataset_id | string | 是 | 知识库 ID |
| name | string | 否 | 知识库名称 |
| description | string | 否 | 描述 |
| embedding_model | string | 否 | Embedding 模型；已有分块时不能切换 |
| chunk_method | string | 否 | 分块方法：naive, manual, qa, etc. |
| parser_config | object | 否 | 解析配置；支持 `parent_child` 嵌套配置 |

`parser_config.parent_child` 的字段含义与创建知识库相同。设置 `use_parent_child=false` 时，会清空执行层使用的 `children_delimiter`。

**响应**

```json
{
  "code": 0,
  "data": {
    "id": "dataset-uuid",
    "name": "My Knowledge Base",
    "updated_at": "2024-01-01T00:00:00Z"
  }
}
```

### 删除知识库

删除指定的知识库。

**请求**

```
DELETE /datasets/{dataset_id}
```

**响应**

```json
{
  "code": 0,
  "message": "success"
}
```

### 编译模板与知识库编译结果

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| GET | /api/v1/compilation-templates/builtins | 内置编译模板 |
| GET | /api/v1/compilation-templates/wiki-presets | Wiki 版式预设 |
| GET、POST | /api/v1/compilation-template-groups | 分页列出或新建当前租户的模板组 |
| GET、PUT、DELETE | /api/v1/compilation-template-groups/{group_id} | 查询、编辑或删除指定模板组 |

以下路径以 `/api/v1/datasets/{dataset_id}` 为前缀。先认证并校验知识库权限。

- `HEAD /artifacts` 和 `HEAD /skills` 检查 Wiki 和技能树是否可读。存在时返回 200，缺失或知识库不可见时返回 404。响应无正文且禁止缓存。
- `GET /artifacts` 以 `page_type`、`topic` 筛选页面。`GET /artifacts/topics` 按已发布的概念和实体页面统计主题。两者返回 `items` 和 `total`。与模板组列表一样，`page` 默认 1，`page_size` 默认 30、最大 100。逐页取完需要的记录，重复、非正或非整数分页值会被拒绝。
- `GET /artifacts/{page_type}/{slug}` 读取正文及 `can_edit`。路径中类型单独占一段，其后逐段编码响应的原始 `slug`。例如 `page_type=concept` 且 `slug=space/earth` 时使用 `/artifacts/concept/space/earth`。同路径 `PUT` 提交 `content_md`，可附 `title` 和 `comments` 说明本次修改。
- `GET /commits?slug=concept%2Fspace%2Fearth` 按完整页面键查询版本列表。`GET /commits/{commit_id}` 返回正文及差异，`GET /api/v1/workspace-files/{file_id}/versions` 以页面的 `id` 查询该文件的版本。
- `GET /artifacts/graph` 接受 `node`、`keywords` 与单个十进制整数 `top_n`。指定节点使用完整页面键。关系中的 `from_type` 与 `from`、`to_type` 与 `to` 分别标识两端，避免同名页面混淆。
- `GET /artifacts/alteration?kind=wiki` 查看来源变化。`GET /artifacts/structure?kind=graph` 和 `GET /documents/{document_id}/structure/graph` 按模板分组返回结构，支持 `keywords`。从文档移除某个模板的图时，向后者发送 `DELETE` 并提供唯一的 `template_id`。
- `GET /navigation` 返回首层 `items`，`total` 统计分组。传入 `keywords` 时返回命中文档及其上级路径，`total` 对命中文档的直接父组去重。孤立的可见文档可能单独出现在根层，即使分组数为零也应展示 `items`。命中文档可带 `matched`、`match_kind` 和 `matched_chapters`。
- `GET /navigation/{name}/children` 使用 URL 编码后的分支名称，返回直接子级及其总数，可用 `keywords` 筛选。生产服务的导航管理还返回节点 ID、权限和快照修订号。删除时向 `DELETE /navigation/{node_id}` 提交节点 ID，并通过 `revision` 传入当前修订号。修订过期时返回 409，须刷新后重新确认。
- `GET /skills` 返回 `tree`、节点总数 `total` 及 `can_delete`，可用 `kwd` 精确查询。`GET /skills/{kwd}` 返回 `content_md`、上下级链接和来源。向详情路径发送 `DELETE` 删除指定分支及其后代。只有明确清空整棵树时才对 `/skills` 发送 `DELETE`，不得使用查询参数指定删除目标。

### 元数据模板配置

以下接口接受当前会话 JWT 或 API Key。模板写入 `parser_config.metadata`，保留
其他解析配置（包括 RAPTOR）；它不直接修改已解析分块的元数据值。

| 方法与路径（均以 `/api/v1` 开头） | 请求及权限 |
|---|---|
| `GET /datasets/{dataset_id}/metadata/config` | 数据集 owner；返回 `data.metadata`、`data.built_in_metadata`、`data.enabled` |
| `PUT /datasets/{dataset_id}/metadata/config` | 数据集 owner；`metadata/built_in_metadata/enabled` 按显式项更新；拒绝旧 `fields`。清空、开关与字段类型见[模板配置合同](metadata-configuration.md) |
| `PUT /datasets/{dataset_id}/documents/{document_id}/metadata/config` | 当前数据集 owner/admin；`{"metadata":[{"key":"author"}]}`，也接受 JSON schema 对象；`{"metadata":[]}` 清空模板 |

文档必须属于路径中的数据集。成功为 HTTP 200、`code:0`；不存在/跨数据集为
`code:102`，文档写入权限不足为 `code:109`。数据集配置保持 owner 权限，不开放给
团队 admin。缺请求体或缺文档 metadata 字段为 HTTP 422、`detail` 验证错误列表。
缺失/无效凭证为 HTTP 401、`retcode:109`、`retmsg`、`data:false`；调用方应分别检查
HTTP 状态与对应业务码。

### 列出当前用户的文档摄取任务

`GET /api/v1/datasets/ingestion/tasks` 使用 JWT 或 API Key。CLI 按此接口约定发送 JSON 请求体，
查询全部可见任务时传 `{}`，限定数据集时传 `{"dataset_id":"<id>"}`。请确保代理保留 GET 请求体。
结果 `data` 是按创建时间倒序排列的任务数组，含任务、数据集和文档 ID、状态与进度。
仅返回当前用户上传、仍有权访问的文档的解析和 Dataflow 任务。指定无权访问的数据集会返回业务错误。

### 停止指定的文档摄取任务

`PUT /api/v1/datasets/ingestion/tasks` 使用 JWT 或 API Key，提交 `{"tasks":["<id1>","<id2>"]}`。
对应 CLI 命令 `STOP INGESTION TASKS 'id1 id2';`。传入 1 至 100 个互不相同的任务 ID。
任务 ID 来自任务列表。文档提交命令 `START INGESTION 'doc-id' FROM 'dataset-id';` 和
`PARSE DOCUMENTS 'doc1 doc2' FROM 'dataset-id';` 使用文档 ID，返回的成功数量只代表已受理。

当前用户必须有权操作整个选择。不存在、无权操作或已经完成的任务会使整批请求失败。
成功后 `data` 按请求顺序返回，例如 `[{"id":"<id1>","status":"STOPPED"},{"id":"<id2>","status":"STOPPED"}]`。
Python 持久化取消标记并通知 worker，保留已写入的分块及未选中的任务。
Go 独立摄取器对正在运行的作业返回 `STOPPING`。本接口不等待远端服务完全退出。

### 移除当前用户的文档摄取任务

`DELETE /api/v1/datasets/ingestion/tasks` 使用 JWT 或 API Key，提交 `{"tasks":["<id1>","<id2>"]}`，
对应 CLI 命令 `REMOVE INGESTION TASKS 'id1 id2';`。每次接受 1 至 100 个不同任务 ID。
服务只移除调用者自己有权访问的非运行中任务记录，保留文档与已索引内容。Python 端保留重跑和清理仍需使用的分块 ID 所在记录。
任一任务不存在、无权操作或不可移除时，整批回滚。成功响应按输入顺序返回 `data` 数组，
每项包含 `task_id` 与 `"remove":"success"`。

### 数据集摄取日志

`GET /api/v1/datasets/{dataset_id}/ingestions` 按现行数据集访问权限读取摄取日志，
成功返回 `{"code":0,"data":{"total":0,"logs":[]}}`。Web 文件和数据集日志均使用此接口。
默认 `log_type=dataset` 返回 GraphRAG/RAPTOR/MindMap 日志；`file` 返回真实文档日志，
额外保留 document_id、document_name、document_type、document_suffix、pipeline_id、
pipeline_title、parser_id、source_from 和 dsl 等文件字段。非法 log_type 返回 `code:102`。
`keywords` 按 document_name 做不区分大小写的字面子串匹配，适用于两类日志；
`types` 和 `suffix` 是可重复的文件筛选参数，仅在 file 模式生效。

| Query 参数 | 含义 |
|---|---|
| `create_date_from`、`create_date_to` | ISO 日期或 datetime，含边界；可单独使用。无时区按 UTC，显式时区先换算 UTC |
| `operation_status` | 可重复的状态筛选参数 |
| `orderby`、`desc` | 默认 create_time、true；orderby 必须为日志响应字段 |
| `page`、`page_size` | 均为非负整数；同时非零时分页，page 从 1 开始；total 为筛选后未分页的条数 |

换算后起始时间晚于结束时间，返回 HTTP 200、`code:102` 和
`message:"create_date_from must not be later than create_date_to"`，不会返回成功空列表。
相等时间合法。日期格式错误或负页码为 HTTP 422、`detail` 验证错误列表；不存在或
无权限的数据集为 `code:102`、`message:"No authorization."`，鉴权错误沿用上节 HTTP 401
信封。`GET /api/v1/datasets/{dataset_id}/ingestions/{log_id}` 不返回其他数据集的日志。

## 文档 API

### 批量更改文档启用状态

`POST /api/v1/datasets/{dataset_id}/documents/batch-update-status`

JWT 或 API Key 鉴权。有效数据集的 owner/admin 可写；当前租户 owner 身份沿用
user ID 等于 tenant ID 的规则，其余成员要求有效 owner/admin membership。
normal、invite、失效成员和外部用户不能修改。路径数据集必须包含目标文档；
文档 status=0 表示禁用，仍可重新启用。

请求：

```json
{"doc_ids":["document_id_1","document_id_2"],"status":0}
```

status 只接受整数 0/1 或字符串 "0"/"1"；布尔、浮点数、空 ID、非字符串 ID、
空列表、错误形状及额外字段返回 HTTP 422。缺失或无写权限的数据集返回 HTTP 200、
业务 code=109。每个 ID 独立处理，重复 ID 只处理一次；完整成功 code=0，
部分失败 code=500，并保留完整 data 映射：

```json
{"code":500,"message":"Partial failure","data":{"document_id_1":{"status":"0"},"document_id_2":{"error":"Document not found in this dataset."}}}
```

即使 SQL 已是目标状态也会重新对齐索引。同文档状态写入和普通 source 写入使用
SQL 行锁排序；索引完成后才提交 SQL，失败尝试按当前 SQL 状态恢复索引。
恢复无法确认时返回安全错误，调用方可重试。没有分块的文档更新 SQL，后续普通
source 分块按写入前的最新状态插入；母块保持隐藏，图谱/RAPTOR 等产品保留原语义。
ES/OpenSearch availability 更新要求完整响应：超时、版本冲突、失败项、缺表、未知或部分更新
都不算成功；全部 updated/noops 与 total 对齐时接受，同状态 no-op 可以成功。
Infinity 与 ES/OpenSearch 启用、同状态修复及补偿保持母块隐藏。按同数据集、同文档的
完整父子引用识别旧母块（自身 mom_id 缺失或为空），同时支持新母块自身 mom_id=id；
普通无 mom_id 切片仍按目标启用。关系读取失败、不完整或重复时不执行启用写入；
ES/OpenSearch 使用完整 scroll 读回并关闭游标，Infinity 核对关系行数与实际计数。
这是跨存储补偿合同，进程崩溃和外部直接改写索引不构成分布式原子提交保证。

Go 使用同一路径及响应合同，接受当前 Python HS256 JWT（同服务签名密钥）和
现有 API/login token。用户须有效、活动、已认证且非匿名，并具有唯一有效个人 owner
成员及个人租户；JWT 登出标记 INVALID_ 会拒绝旧 JWT，API key 不由该 JWT 登出标记失效。
Infinity 每文档使用独占连接完成计数、写入及恢复，排空后关闭，避免共享 Thrift 并发。
Infinity 支持实际索引写入；Go ES/Milvus 当前无状态写入
基盘，有索引时返回逐文档非零错误且 SQL 不变。无表、无分块场景可仅更新 SQL；
Milvus 有集合但无法判定当前文档是否有分块时同样明确拒绝。

Web 单条/批量启停已迁至上述 dataset REST 并完成真实请求与存储读回验收。
旧 `POST /v1/document/change_status` 及专用请求模型已移除：合法或非法 body、
任何凭据均返回 HTTP 404、`code=404`、`data=null`，OpenAPI 不再提供该操作。
新 batch、PATCH enabled 与共享状态/source 服务继续使用上述合同。

### 更新文档解析配置

`PATCH /api/v1/datasets/{dataset_id}/documents/{document_id}` 使用 JWT 或 API Key。
有效知识库的 owner/admin 可写，文档必须属于路径中的数据集；禁用文档仍可保存。
输入、权限、源文件类型及 Pipeline 定义均在写入前检查，混合请求不会先保存其中的合法字段。

| 字段 | 请求语义 |
|---|---|
| `chunk_method` | 支持的内置解析方法。省略保持当前值；显式选择内置方法会退出现有 Pipeline。历史 `general` 可保留，但不能作为新方法提交。 |
| `pipeline_id` | 当前可执行 DataFlow 的 32 位小写十六进制 Canvas ID。省略保持原值，包括历史 SQL NULL；`""` 明确清除。非空 ID 不能与 `chunk_method` 同时提交。 |
| `parser_config` | 严格局部配置，只合并明确提供的字段。省略或 `{}` 不补默认值；`[]` 可清空相应列表。保留既有 RAPTOR、GraphRAG、metadata 和历史未知配置。 |
| `name` | 非空名称，须满足字节长度、同数据集唯一及原扩展名约束；重命名不改变源文件的解析类型。 |
| `enabled` | 布尔值或整数 0/1；省略保持当前启用状态。 |
| `meta_fields` | metadata 对象，值为 JSON 标量或标量列表；不提供 `metadata` 别名。 |

显式 null、未知字段和非法类型均拒绝。`chunk_count`、`token_count`、`progress`
由服务器维护，不能借 PATCH 改为不同值。不必把完整存储配置回传为新输入。

只改分块大小：

```json
{"parser_config":{"chunk_token_num":768}}
```

退出 Pipeline 并选择内置方法：

```json
{"chunk_method":"naive","pipeline_id":""}
```

图片、音频、演示文件和邮件的内置方法仍受实际源文件类型约束。
DataFlow 必须属于知识库 owner，类别为 `dataflow_canvas`。知识库 owner 可选自己的
private/team Canvas；有效 admin/owner member 只可选该 owner 的 team Canvas。
目录可见不代表可执行。服务端验证当前 SQL DSL 的 File 入口、组件参数和引用，保存时不运行 DSL。

同内置模式、同 Pipeline、仅配置或非 parser 字段更新不重置历史，也不排队。
合法保存可更新 Document 时间和数据库行版本，不能等同于完全不写 SQL。
只有真实模式变化才在同一受控写单元中重置历史并保存一次；保留 Document、源 File/对象
和未请求变更的启用状态。保存成功不表示已提交解析或后台 DONE，解析操作见
[文档解析操作](#批量提交取消或重置文档解析)。

成功为 HTTP 200、整数 `code=0`、`message="success"`，`data` 是刷新后的完整
Document，包含真实 `pipeline_id`、`parser_config`、`run`、`status` 和计数。
本 PATCH 另返回 `state`（同真实 run 映射）与 `enabled`（status 等于 `"1"`），
不能用请求值或客户端默认值推断持久化结果。

本 PATCH 失败为真实非 2xx、`application/json` 局部信封：
字符串 `code`、`detail`、`details`、`request_id` 供 typed 客户端读取；
数值 `retcode` 及对应的 `retmsg`、`data` 供现有 Web 读取，两组携带相同安全材料。
响应包含 `X-Request-ID`；此格式只适用于本 PATCH。

| HTTP | retcode | 含义 |
|---|---|---|
| 422 | 101 | 请求形状、字段或类型无效 |
| 400 | 102 | 方法、配置或 Pipeline 语义无效 |
| 401 / 403 | 401 / 109 | 未认证或不能写该知识库；认证失败保留安全 challenge |
| 404 | 102 | 文档或 Canvas 不可用，包括跨数据集或不可见资源 |
| 409 | 102 | 当前运行、任务世代或写入冲突 |
| 500 | 500 | 服务器/存储失败，或结果不能确认 |

`details.outcome` 与 `data.outcome` 为 `unchanged` 或 `unknown`。
不能确认结果时，字符串 code 为 `DOCUMENT_UPDATE_OUTCOME_UNKNOWN`；
先独立读回，不自动重放。失败后读回合法 Document 不代表本次保存成功。
历史清理与失败恢复保全后来成功结果，未确认的恢复材料会阻止同 Task 隐式重放；
这不是跨 SQL、索引、对象和队列的分布式原子提交保证。

旧 `POST /v1/document/change_parser` 及专用请求模型已移除；不提供转发或兼容适配。
该旧路径的请求由全局路由处理：HTTP 404、`code=404`、`data=null`、
`error="Not Found"`、`message="Not Found: "` 加实际 ASGI request path，
`application/json`、无 `Location`；HEAD 响应体为空。body、query 或凭据不改变该退役合同。
CORS preflight 仍按现有 middleware 处理，不属于旧 handler 业务调用。
新 PATCH 与共享 parser/source 恢复服务保留。

Python SDK 的 async/sync document.update 与 Web parser PATCH 消费迁移已完成真实验收。
HTTP 200 非零数值 code 同样视为失败，unknown 先读回且不自动重放。
相邻 SDK 方法保持各自既有合同。
实现见 [字段合同](../../api/utils/document_update_contract.py)、
[parser service](../../api/db/services/document_parser_service.py) 和
[局部错误适配](../../api/apps/services/document_update_http.py)。

### 批量提交、取消或重置文档解析

`POST /api/v1/documents/ingest` 使用 JWT 或 API Key 鉴权。每个目标文档须属于
当前用户可写的活动知识库，权限沿用 owner/admin 规则；禁用文档仍可提交解析，
新普通 source 分块继承当前 SQL status，母块保持隐藏。

```json
{"doc_ids":["document_id_1","document_id_2"],"run":1,"delete":false,"apply_kb":false}
```

`doc_ids` 必须是非空字符串数组，按首次出现顺序去重。`run` 只接受整数 0/1/2
或精确字符串 "0"/"1"/"2"；布尔、浮点数、空 ID、错误形状及额外字段返回
HTTP 422。`delete`、`apply_kb` 只接受布尔值，默认均为 false；`apply_kb=true`
仅可用于 run=1。全请求权限预检先于任何文档变更。

| run | 行为 |
|---|---|
| 1 | 提交或复用解析任务；默认保留历史，`delete=true` 清理解析历史后重新提交 |
| 2 | 提交活动文档及未完成任务的取消请求；默认保留已有切片和计数 |
| 0 | 重置任务状态，不排队；默认保留已完成历史 |

清理历史会对齐索引、任务和 Document/Knowledgebase 计数，不删除 Document、File
或源对象。`apply_kb=true` 只继承知识库的 `llm_id`、`enable_metadata`、`metadata`
三个字段，保留文档其余 parser、RAPTOR、GraphRAG 和 pipeline 配置。

完整成功为 HTTP 200、整数 `code=0`、`data=true`；这表示提交或复用已确认，
不表示后台解析 DONE，取消确认也不表示 worker 已排空。业务拒绝仍使用 HTTP 200：
权限失败 code=109、状态冲突 code=102，部分失败或内部失败 code=500。逐文档执行
失败时，`data.results` 保留每个去重请求 ID 的真实结果，例如：

```json
{"code":500,"message":"Document ingestion was not fully submitted.","data":{"results":{"document_id_1":{"run":"1"},"document_id_2":{"error":"Document could not be ingested."}}}}
```

失败项可能另有 `queued_task_ids`、`uncertain_task_ids` 或副作用说明；有 error 的项
不能当作整项成功。缺失或未知结果须重新读回，不能因 HTTP 200 或某个 queue ID
清除失败选择。等价的完整任务计划已确认排队且尚未开始时，重试复用 Task ID，
不重复排队；已开始的重新解析产生新任务世代。失败补偿使用持久恢复材料，按实际
SQL、队列归属和当前状态协调，后来任务世代的写入不会被旧任务的迟到写入撤销。
这不构成跨 SQL、索引和队列的分布式原子提交保证。

现有 dataset `documents/parse` 保持清理历史、不开启 apply_kb 的默认行为；
`documents/stop` 默认保留历史。admin 两个实际解析调用已迁至 ingest，SYNC 仅在
本次提交 ID 全部读回 DONE 时完成。Web 普通解析/停止继续使用 dataset canonical 接口，
显式重新解析的保留/清理历史分支统一使用 ingest，并传递用户选择的 `apply_kb`；
部分失败保留失败文档的选择和选项。Web 与 admin 迁移及旧入口独立退出已完成真实验收。
旧 `POST /v1/document/run` 已移除，返回全局 routing404；OpenAPI 不再包含该旧路径或专属请求模型。

### 读取缩略图和图片

以下三个只读接口使用 JWT 或 API Key 鉴权：

| 请求 | 返回与授权 |
|---|---|
| `GET /api/v1/thumbnails?doc_ids=id1&doc_ids=id2` | HTTP200、`code:0`、`data` 为文档 ID 到缩略图 URL 的映射；最多100个原始 ID，重复也计入上限。去除两侧空白后忽略空项并去重。过滤不存在、无权读取或知识库停用的文档；保留 inline `data:image/*`、null 和空串。 |
| `GET /api/v1/documents/images/{image_id}` | 读取可访问知识库中的精确 SQL thumbnail，或由同知识库索引与 Document 登记的图片；禁用文档的登记图片仍可读取。 |
| `GET /api/v1/documents/runtime/{file_id}/image` | 读取上传时登记在当前认证 owner downloads 空间的运行时附件，校验可信 sidecar 与实际大小；请求中的 owner、created_by、preview_url 不构成授权。 |

分享与嵌入页的访客没有这三种凭据；他们读本会话生成的图片走
[beta token 的路径](#分享与嵌入页读取本会话生成的图片)，响应合同相同。

binary 成功响应为完整原始 PNG、JPEG、GIF、WebP 或 BMP 字节，`Content-Type` 与实际格式一致。
`image_id` 的首个 hyphen 分隔知识库和对象 key；对象 key 中的空间、percent、Unicode、hyphen
及 slash 由返回的 canonical URL 编码一次，调用方应使用该 URL。REST 和旧文档列表均返回新 URL。
这些 GET 不提交解析，不写 SQL、索引、对象或队列；所有新接口的成功与失败响应均带
`Cache-Control: no-store` 和 `X-Content-Type-Options: nosniff`。

新接口失败为安全 JSON `{code, message, data:null}`：

| HTTP | code | 含义 |
|---|---|---|
| 422 | 101 | query 形状或必填字段无效 |
| 400 | 101 | 图片输入无效 |
| 401 / 403 | 401 / 109 | 未认证或认证依赖拒绝；保留安全认证 challenge |
| 404 | 102 | 图片不可用；包含无权访问、未登记和缺失情况，不表示已经判定物理对象不存在 |
| 415 | 102 | 实际内容不是完整受支持的 raster 图片 |
| 500 | 500 | 存储或服务器读取失败 |

旧 `GET /v1/document/thumbnails` 与旧 binary
`GET /v1/document/image/{image_id}` 均已移除，返回全局 routing404；OpenAPI 不再包含旧路径。
404 JSON 使用整数 `code=404`、`data:null`、`error="Not Found"`，`message` 为 `Not Found: <实际请求路径>`，
无 `Location`；HEAD 返回空 body。它沿用全局路由错误格式，不采用新图片接口的局部错误合同。
Agent Hub、Web 图片核心以及 Agent history 认证保存/reload 图片链均已完成真实验收；
列表与引用中的 canonical URL 继续使用上述可信接口。

### 下载代码沙箱产物

CodeExec 生成的 Markdown 附件链接指向以下 REST 路径：

```
GET /documents/artifact/{filename}
```

完整地址为 `/api/v1/documents/artifact/{filename}`；旧地址
`/v1/document/artifact/{filename}` 暂作 deprecated 兼容入口。两者均需登录令牌或
个人 API Key。`filename` 为生成时的 32 位小写十六进制 ID，加
`.png`、`.jpg`、`.jpeg`、`.svg`、`.pdf`、`.csv`、`.json` 或 `.html` 扩展名。
CodeExec 生成的 URL 带 `run_id`；有持久化 Agent 会话时另带 `session_id`，例如
`/api/v1/documents/artifact/<filename>?run_id=<run_id>&session_id=<session_id>`。
服务端在上传时登记文件名与请求用户、运行 ID、可选会话 ID 的精确绑定；下载时检查该登记，
会话运行还要求该 Agent 会话的 `user_id` 或 `exp_user_id` 匹配当前用户，且 Canvas 仍可访问。
只提供一个属于自己的 `session_id`，或让助手消息
引用其他人的文件 URL，均不能取得该对象。流式链接在登记完成后即可下载，无需等待助手消息落库。
历史上未登记的裸链接无法证明归属，不提供无鉴权兜底。成功时响应为原始文件字节，
`Content-Type` 按扩展名设置，HTML 与 SVG 强制作为附件下载。
无权访问、文件不存在或文件名无效时检查非零业务 `retcode`，不能只看 HTTP 200。

### 创建文档

上传本地文件、抓取网页为 PDF，或创建空白虚拟文档。创建后不会自动开始解析。

**请求**

```
POST /datasets/{dataset_id}/documents?type=local|web|empty
```

`type` 可省略，默认为 `local`。

| type | 请求体 | 必需字段 | 成功时的 `data` |
|------|--------|----------|-----------------|
| local | multipart/form-data | `file` 或兼容字段 `files`，可上传多个 | 文档数组 |
| web | multipart/form-data | `name`、`url` | 单个文档 |
| empty | application/json | `{"name": "blank.txt"}` | 单个文档 |

`local` 可使用可选表单字段 `parent_path`，并支持 `return_raw_files=true` 查询参数返回原始文档字段。
网页 URL 会经过出网地址校验；各模式均检查数据集访问权限。失败时检查响应中的非零业务 `code`。

本地上传还可传表单字段 `parser_config`，值为 JSON 对象，只接受
`table_column_mode`（`auto` 或 `manual`）和 `table_column_roles`（非空列名到
`indexing`、`metadata` 或 `both` 的映射）。例如：

```json
{"table_column_mode":"manual","table_column_roles":{"title":"indexing","country":"metadata","score":"both"}}
```

该配置保存在本次文档中，解析时优先于数据集的列设置，不修改数据集默认值。
同一请求中的文件共用该覆盖；各文件列结构不同时，应逐文件提交各自配置。
非法 JSON、null、额外字段或非法模式/角色在文档与对象写入前拒绝。

**请求示例**

```bash
curl -X POST 'http://{address}/api/v1/datasets/{dataset_id}/documents?type=web' \
  -H 'Authorization: Bearer <API_KEY>' \
  -F 'name=example-page' -F 'url=https://example.com'

curl -X POST 'http://{address}/api/v1/datasets/{dataset_id}/documents?type=empty' \
  -H 'Authorization: Bearer <API_KEY>' -H 'Content-Type: application/json' \
  -d '{"name":"blank.txt"}'
```

**成功响应示例**（`web`、`empty`；`local` 的 `data` 为文档数组）

```json
{
  "code": 0,
  "data": {
    "id": "document-uuid",
    "name": "example-page.pdf",
    "dataset_id": "dataset-uuid",
    "run": "UNSTART"
  }
}
```

### 列出文档

获取知识库中的文档列表。

**请求**

```
GET /datasets/{dataset_id}/documents
```

只查一份文档的解析设置和元数据时，传入该知识库下的文档 ID。

```http
GET /api/v1/datasets/{dataset_id}/documents?id={document_id}
```

响应仍是列表。在 `data.docs` 中找到对应文档，读取 `chunk_method`、`parser_config`
和 `meta_fields`。实际的元数据值在 `meta_fields` 中，`parser_config.metadata` 描述提取规则。

状态过滤接受可重复的 `run`、`run_status`、`run[]` 和 `run_status[]`，四者合并使用。
每项先去除两侧空白，忽略空项；状态名不区分大小写，数字状态 `0` 也有效。
任一非法非空状态使请求失败，不会丢弃过滤条件后返回全量；`type=filter` 聚合路径使用相同规则。

列表和 `type=filter` 使用相同的文档范围。单个 `id` 与多值 `ids` 互斥。
`ids`、`types`、`suffix` 可重复或使用带 `[]` 的参数名。可组合 `keywords`、
`create_time_from`、`create_time_to` 与元数据条件，例如 `metadata[author][]=Ada`。
`metadata[empty_metadata]=true` 筛选无元数据的文档。

**响应**

默认返回 `data.total` 和 `data.docs`。聚合查询忽略分页，返回匹配总数和按文档统计的筛选项。
例如 `?type=filter&types[]=pdf&metadata[author]=Ada` 的响应可以是

```json
{
  "code": 0,
  "data": {
    "total": 1,
    "filter": {
      "suffix": {"pdf": 1},
      "run_status": {"3": 1},
      "metadata": {"author": {"Ada": 1}}
    }
  }
}
```

### 解析文档

开始解析文档。

**请求**

```
POST /datasets/{dataset_id}/documents/{document_id}/run
```

**响应**

```json
{
  "code": 0,
  "message": "success"
}
```

### 删除文档

删除指定的文档。

**请求**

```
DELETE /datasets/{dataset_id}/documents/{document_id}
```

## 分块 API

### 列出分块

获取文档的分块列表。

**请求**

```
GET /datasets/{dataset_id}/documents/{document_id}/chunks
```

**响应**

```json
{
  "code": 0,
  "data": {
    "total": 20,
    "chunks": [
      {
        "id": "chunk-uuid",
        "dataset_id": "dataset-uuid",
        "document_id": "document-uuid",
        "doc_type_kwd": "text",
        "content": "Chunk content...",
        "important_keywords": ["keyword1", "keyword2"],
        "tag_kwd": ["tag1", "tag2"],
        "positions": []
      }
    ]
  }
}
```

列表、按 ID 查询和创建响应中的 `doc_type_kwd` 都是字符串。文本分块为 `text`，图片分块为 `image`。索引中已有的其他字符串原样返回，缺少字段或类型错误时返回 `text`。

### 添加分块

向指定文档添加新的分块，可附加 Base64 编码图片。

**请求**

```
POST /datasets/{dataset_id}/documents/{document_id}/chunks
```

**请求体**

```json
{
  "content": "Chunk content...",
  "important_keywords": ["keyword1"],
  "tag_kwd": ["tag1", "tag2"],
  "image_base64": "<base64-encoded-image>"
}
```

**响应**

```json
{
  "code": 0,
  "data": {
    "chunk": {
      "id": "chunk-uuid",
      "content": "Chunk content...",
      "important_keywords": ["keyword1"],
      "tag_kwd": ["tag1", "tag2"],
      "doc_type_kwd": "image",
      "image_id": "dataset-uuid-chunk-uuid"
    }
  }
}
```

### 更新分块

更新分块内容或关键词。

**请求**

```
PATCH /datasets/{dataset_id}/documents/{document_id}/chunks/{chunk_id}
```

**请求体**

```json
{
  "content": "Updated content...",
  "important_keywords": ["new", "keywords"],
  "tag_kwd": ["tag3"]
}
```

## 检索 API

### 保存搜索配置与执行

`/api/v1/searches` 保存的 `search_config.vector_similarity_weight` 是向量权重，
关键词权重为 `1 - vector_similarity_weight`；不在 Web 与后端之间反转。
按字段是否存在应用保存值，合法 `0` 会覆盖请求值；权重与阈值必须为有限的
`[0,1]` 数字，布尔、字符串、null 和越界值被拒绝。
显式权重在未指定模式时采用混合检索；未配置权重的数据集查询保留原默认模式。
保存搜索的有效数据集范围先授权，再访问 embedding/rerank 模型。

数据集搜索 `doc_ids` 省略或 null 表示授权范围内不增加文档限制，显式 `[]`
表示没有候选文档；此空范围穿过手工、自动、半自动元数据过滤及实际检索。
历史 SDK `/retrieval` 的 `document_ids: []` 保留其“未选择文档”约定，入口处转换，
不会让内部的显式空范围扩展为全库。

### 检索测试

在知识库中进行检索测试。

**请求**

```
POST /retrieval
```

**请求体**

```json
{
  "dataset_ids": ["dataset-uuid"],
  "question": "What is RAG?",
  "top_k": 5,
  "similarity_threshold": 0.2,
  "vector_similarity_weight": 0.3,
  "tenant_rerank_id": "0123456789abcdef0123456789abcdef"
}
```

| 参数 | 类型 | 说明 |
|------|------|------|
| `rerank_id` | string 或 null | 可选。上游的同名字段使用模型名引用实例，例如 `model@instance@provider`。MultiRAG 沿用此字段名，非空值按首个数据集所属租户的已注册 rerank 模型 ID 解析，格式为 32 位小写十六进制字符串。 |
| `tenant_rerank_id` | string 或 null | 可选。已注册 rerank 模型的租户引用，须为 32 位小写十六进制字符串，模型所属租户须在当前认证租户与已授权数据集所属租户的范围内。 |

`tenant_rerank_id` 为非 null 时优先。该引用无权访问、不可用或缺少 rerank 能力时直接拒绝请求，
即使 `rerank_id` 指向可用模型也不会回退。省略 `tenant_rerank_id` 或传 null 时才检查
`rerank_id`。两者都省略、为 null 或仅提供空的 `rerank_id` 时跳过重排序。
这两个参数只影响当次检索。创建或更新[聊天助手](#助手-api)时，`rerank_id` 则保存为助手的重排序配置。

**响应**

```json
{
  "code": 0,
  "data": {
    "chunks": [
      {
        "id": "chunk-uuid",
        "dataset_id": "dataset-uuid",
        "content": "RAG (Retrieval-Augmented Generation)...",
        "tag_kwd": ["tag1", "tag2"],
        "similarity": 0.85,
        "vector_similarity": 0.85,
        "term_similarity": null,
        "document_keyword": "rag_intro.pdf"
      }
    ]
  }
}
```

### 保存搜索的回答与导图

`POST /api/v1/searches/{search_id}/completions` 接收非空 `question`，以 SSE 返回结果。
仅当保存配置未指定 `kb_ids` 时，才使用请求中的库列表。显式空列表无法发起检索。
客户端应检查每帧的业务码。成功以 `code=0`、`data=true` 结束，错误帧后不再发送成功标记。

`POST /api/v1/chat/mindmap` 接收 `question` 和 `kb_ids`，可选 `search_id`。
指定搜索应用后，服务端检查成员权限，合并并去重已保存和请求中的库，最多 100 个且须全部可访问。
返回的树节点包含 `id` 与 `children`。分享页继续使用 `POST /api/v1/searchbots/mindmap`。

### 检索分数字段

检索返回的 chunk，以及聊天、搜索应用和 Agent 引用中的 `reference.chunks`，都带以下三个分数。
`POST /datasets/{dataset_id}/search` 与 `POST /searchbots/retrieval` 语义相同。

| 字段 | 含义 |
|------|------|
| `similarity` | 排序分数：结果按它排序，`similarity_threshold` 也比较它（仅全文检索时阈值按 0 计）。它不限于 0–1：排序特征直接相加，`pagerank_fea`（0–100）按原值计入，命中查询标签最多再加 10；Infinity 的引擎分数已含 `pagerank_fea`；仅全文检索时部分引擎返回原始全文相关度（如 BM25）；TOC 增强把目录相关度加到已命中的 chunk 上。大于 1 时只能作排序依据，不应换算为百分比。 |
| `vector_similarity` | 向量分量：查询向量与 chunk 向量的余弦相似度；使用 rerank 模型时为模型相关度。 |
| `term_similarity` | 词汇分量：查询关键词与 chunk 词项的匹配度。 |

分量字段始终存在。检索路径实际算出的分量返回数值，`0` 表示算出的零匹配；未算出时返回 `null`，表示不可用：

| 检索路径 | `vector_similarity` | `term_similarity` |
|------|------|------|
| 使用 rerank 模型 | 模型相关度 | 词汇匹配度 |
| Elasticsearch / OpenSearch，带查询向量 | 余弦相似度；chunk 缺少向量时为 `null` | 词汇匹配度 |
| Elasticsearch / OpenSearch，仅全文检索 | `null` | `null` |
| Milvus，仅向量检索 | 引擎返回的余弦相似度，不含排序特征 | `null` |
| Milvus，全文、hybrid 或 fusion | `null` | `null` |
| Infinity、OceanBase、Vastbase 等只返回一个引擎分数的后端 | `null` | `null` |
| 知识图谱汇总、TOC 补入的 chunk、联网搜索结果 | `null` | `null` |
| 父子分块合并出的父 chunk | 子 chunk 分量的平均值；任一子 chunk 为 `null` 时为 `null` | 同左 |

## 助手 API

### 列出助手

获取所有对话助手。

**请求**

```
GET /chats
```

**查询参数**

| 参数 | 类型 | 说明 |
|------|------|------|
| id | string | 按聊天助手 ID 精确过滤 |
| name | string | 按名称精确过滤 |
| keywords | string | 按关键词搜索 |
| page | integer | 页码；为 0 时不分页 |
| page_size | integer | 每页数量；为 0 时不分页 |
| orderby | string | 排序字段，默认 `create_time` |
| desc | boolean | 是否降序，默认 true |

### 创建助手

创建一个新的对话助手。

**请求**

```
POST /chats
```

**请求体**

```json
{
  "name": "My Assistant",
  "dataset_ids": ["dataset-uuid"],
  "llm_id": "glm-4-plus@ZHIPU-AI",
  "llm_setting": {
    "model_type": "chat",
    "temperature": 0.1
  },
  "prompt_config": {
    "system": "You are a helpful assistant.",
    "prologue": "Hi! I'm your assistant. What can I do for you?",
    "parameters": [{"key": "knowledge", "optional": false}],
    "empty_response": "Sorry! No relevant content was found in the knowledge base!",
    "quote": true
  },
  "similarity_threshold": 0.2,
  "vector_similarity_weight": 0.3,
  "top_n": 6,
  "top_k": 1024,
  "rerank_id": "",
  "search_mode": {"type": "hybrid", "weight_dense": 0.7, "weight_sparse": 0.3}
}
```

| 参数 | 类型 | 必需 | 说明 |
|------|------|------|------|
| name | string | 是 | 聊天助手名称 |
| dataset_ids | array | 否 | 关联的知识库 ID；省略或为空数组时创建空助手，可稍后绑定知识库 |
| llm_id | string | 否 | 聊天模型 ID；未指定时使用租户默认聊天模型 |
| llm_setting | object | 否 | 模型参数配置，例如 `model_type`、`temperature`、`top_p`、`presence_penalty`、`frequency_penalty`；创建与 `PUT` 时 `null` 按 `{}`（不覆盖模型默认参数）保存 |
| prompt_config | object | 否 | 提示词配置，例如 `system`、`prologue`、`parameters`、`empty_response`、`quote`、`tts`、`refine_multiturn`。关联知识库时检索内容填入 `system` 的 `{knowledge}` 占位符；`parameters` 需含 `knowledge` 才会检索（`system` 含占位符时服务端自动补上），二者都缺时不检索：设置了 `empty_response` 就直接返回它，否则模型不带知识库内容作答 |
| search_mode | object | 否 | 检索模式：`{"type": "dense"}`、`{"type": "sparse"}`、`{"type": "hybrid", "weight_dense": 0.7, "weight_sparse": 0.3}` 或 `{"type": "fusion", "weights": "0.05,0.95"}`；省略或为 null 时使用向量检索。创建、`PUT`、`PATCH` 时校验，非法值返回错误；响应使用相同形状 |
| similarity_threshold | number | 否 | 相似度阈值 |
| vector_similarity_weight | number | 否 | 向量相似度权重 |
| top_n | integer | 否 | 送入回答生成的分块数量 |
| top_k | integer | 否 | 召回候选数量 |
| rerank_id | string | 否 | 保存到助手配置的已注册 rerank 模型 ID（32 位小写十六进制字符串），空字符串表示关闭重排序 |

Web Studio 与 Explore 保存模型时，从已授权且启用的模型元数据解析
`llm_setting.model_type`（`chat` 或 `image2text`）；未知、禁用、无法取得或有歧义的
模型在发请求前报错。显式启用且为零的生成参数保留，禁用参数不发送。

### 获取助手

获取指定聊天助手配置。

**请求**

```
GET /chats/{chat_id}
```

### 全量更新助手

覆盖指定聊天助手的配置。

**请求**

```
PUT /chats/{chat_id}
```

`PUT` 适用于提交完整配置。请求体中省略的字段不会进行嵌套合并，可能被服务端默认值或空值覆盖；只改少数字段时应使用 `PATCH`。

### 部分更新助手

只更新指定字段。

**请求**

```
PATCH /chats/{chat_id}
```

`PATCH` 会保留未提供的字段，并对 `llm_setting`、`prompt_config` 这类嵌套对象做浅层合并，适合重命名助手或只调整部分模型/提示词参数。

### 删除助手

删除单个聊天助手。

**请求**

```
DELETE /chats/{chat_id}
```

### 批量删除助手

按 ID 批量删除聊天助手，或在 `delete_all` 为 true 时删除当前用户的全部助手。

**请求**

```
DELETE /chats
```

**请求体**

```json
{
  "ids": ["chat-uuid-1", "chat-uuid-2"],
  "delete_all": false
}
```

## Agent API

### DeepL 翻译

在执行画布的服务上设置环境变量 `DEEPL_AUTH_KEY`。Web 支持将 DeepL 添加为画布节点或
Agent 的翻译工具，配置时只需选择源语言和目标语言。默认从中文（`ZH`）翻译为英式英语
（`EN-GB`）。节点的 `query` 默认引用 `{sys.query}`，下游节点可以读取
`{DeepL:translate@formalized_content}`，其中 `DeepL:translate` 应替换为实际节点 ID。
缺少密钥或翻译失败时可从运行记录定位失败步骤。旧画布显式配置的 `auth_key` 仍优先使用，
请在分享或导出画布前移除旧密钥。

### Keenable 网页搜索

可在画布添加 Keenable 节点，或将它配置为 Agent 工具。节点默认使用系统问题作为 `query`。
`mode` 默认为 `pro`，可不带密钥访问公开接口。可选 `site` 限定站点，
`top_n` 为正整数，默认最多返回 10 条。下游可引用 `formalized_content` 或 `json`。
正文优先取 `snippet`，缺失时回退到 `description`。

需要鉴权的 Pro 和实时模式可在执行服务配置 `KEENABLE_API_KEY`，并在表单中启用
`use_server_key`。Web 仅保存开关。选择 `realtime` 时必须有密钥。
`KEENABLE_API_URL` 默认为 `https://api.keenable.ai`，仅回环地址允许使用 HTTP。

### 保存画布标签

`POST /agents`、`PUT /agents/{agent_id}` 接受最多 32 字符的 `canvas_type` 标签。
创建时默认空字符串；更新省略或为 `null` 时保留，显式空字符串清空，GET 返回保存值。
标签与 `canvas_category` 执行类别独立，任意业务标签不会将 Agent 改成 DataFlow；
现有 owner 授权和草稿/发布生命周期继续适用。

列表请求 `GET /api/v1/agents?canvas_type=Finance` 在可见范围内按标签精确匹配，可同时指定
`canvas_category`。服务端在筛选后统计总数和分页。显式指定 `owner_ids` 时只返回获准范围内的指定所有者。

### 执行 Agent

执行 Agent 工作流，使用请求体中的 `agent_id` 选择 Agent。

**请求**

```
POST /agents/chat/completions
```

**请求体**

```json
{
  "agent_id": "agent-uuid",
  "query": "User input...",
  "inputs": {},
  "stream": true,
  "chat_template_kwargs": {"enable_thinking": false}
}
```

`chat_template_kwargs` 可作为顶层 JSON 对象或 `null` 传入；省略或 `null` 表示本次
没有覆盖值，JSON 字符串、数组和其他标量在执行及数据库写入前被拒绝。Canvas 在每次运行
重置并复制该对象，普通、结构化、流式及工具调用的每轮模型请求经 SDK `extra_body`
传递；保留空对象、`false` 和 `0`，不修改共享模型配置或泄漏到下次运行。
该对象的具体键由模型及其提供商决定；例如 `enable_thinking` 只对支持此参数的模型有效，
接口透传不代表所有模型均具备相同能力。

OpenAI 消息适配使用同一个路径，显式传 `openai-compatible: true`，例如：

```json
{
  "agent_id": "agent-uuid",
  "openai-compatible": true,
  "messages": [{"role": "user", "content": "User input..."}],
  "stream": false,
  "chat_template_kwargs": {"enable_thinking": false}
}
```

此模式返回 OpenAI `choices` 或 SSE，默认 `stream: false`。普通模式默认
`stream: true`，返回 [Agent 事件](#agent-草稿-runtime-结果)。

普通对话建议直接调用 `POST /api/v1/agents/chat/completions`。首次请求省略
`session_id` 时会自动创建会话。从流式事件的 `session_id` 或非流式响应的
`data.session_id` 取得会话 ID，在下一轮请求中传回。只有在发送第一条消息前就需要
会话 ID 时，才需要由所有者在 Python 服务中显式调用
`POST /api/v1/agents/{agent_id}/sessions`。

首次调用可传
`release: true` 选择最新发布快照，默认使用草稿。两种模式均可传 `session_id` 继续
会话，并沿用会话首次执行时固定的 DSL。旧 `/agents/{agent_id}/completions` 和
`/agents_openai/{agent_id}/chat/completions` 均已退出，返回 HTTP 404。

#### Agent 回答的语音

Message 组件开了自动播放（`auto_play`）时，流式的 `message` 事件用 `data.audio_binary`
带回 hex 编码的 MP3 音频，每段都会合成并计费。只朗读开了自动播放的 Message。
文字不等声音：声音按顺序放在 `content` 为空的 `message` 事件里，`message_end` 在最后一段声音之后。
传 `audio_output: "none"` 则只返回文字，不调用语音模型；省略时为 `"configured"`，其他值被拒绝。
这个 Message 的 `message_end` 带 `data.auto_play: true`，两种取值都有，供自己朗读的客户端判断。
非流式响应、OpenAI 消息适配、Webhook 和 Channel 的结果放不下音频，因此从不合成。

## 模型提供商与实例 API（Python）

`GET /api/v1/providers/{provider}` 按当前租户的提供商 ID 或厂商名称查询目录。
内置厂商可直接按名称查询。实例详情使用 `GET /api/v1/providers/{provider}/instances/{instance}`。
当前租户内优先按 ID 匹配，再按名称匹配。实例必须属于所选提供商。

已启用的 GiteeAI 实例支持 `GET /api/v1/providers/{provider}/instances/{instance}/tasks`。
成功时 `data` 是由 `task_id` 和 `status` 组成的数组，空数组表示当前没有任务。
其他租户的实例返回 404，未支持任务列表的提供商返回 501，供应商响应异常返回 502。
响应禁止缓存。此接口只读，查询不会提交新的解析任务。

VLLM 和 Ollama 的发现、探测和新建实例支持省略 `api_key` 或传入空字符串。无密钥实例的
`has_api_key` 为 `false`。配置非空密钥时仍按该密钥访问服务。

SoMark 使用 OCR 自定义模型。填写 `base_url`，将小写 `somark_*` 解析选项与可选的
`somark_api_key` 编码为 JSON 字符串传给 `api_key`。实例回显的 `has_api_key`
表示已保存配置包。托管版要求 HTTPS 和密钥，试连会校验额度并提交一页样例 PDF。
自建服务使用内网地址时，部署者须将 `SOMARK_BASE_URL` 设为该服务的完整根地址。
知识库 `layout_recognize` 和解析节点 `parse_method` 使用注册模型 ID，
也可使用 `SoMark` 选择租户的可用实例。按页分派时仅上传该任务范围内的 PDF。

使用指定实例的聊天模型时，发送
`POST /api/v1/providers/{provider}/instances/{instance}/models/{model}`。
模型名可以包含斜杠。JSON 请求体中的 `message` 必须为非空文本，
`stream` 和 `thinking` 均默认为 `false`。普通响应在 `data.answer` 返回回答。
流式响应使用 SSE 的 `[MESSAGE]`、`[DONE]` 和 `[ERROR]` 标记，出错后不发送成功终帧。

## Go Provider API（并行实现）

本节描述 Go `internal/` 的独立实现。Web 模型页使用 Python 的 [模型管理 API](../../api/db/services/MODEL_PROVIDERS.md)。
Go 提供商管理基础路径为 `/api/v1/providers`。直接调用实例模型的客户端应将 POST 目标从 `/api/v1/chat/completions` 改为 `/api/v1/chat/to_model`，对应 CLI 的 `CHAT WITH`。认证和租户约束不变。

`POST /api/v1/chat/completions` 和 CLI 的 `CHAT COMPLETIONS` 用于聊天补全。省略 `chat_id` 时直接提问，指定助手后可创建会话或通过 `session_id` 继续。省略 `stream` 时使用 SSE，显式传 `false` 返回 JSON。生产 Python 的会话入口保持不变，实例直连仍使用提供商下的模型路径。

PPIO、TokenPony、Groq 接入聊天和严格模型发现，保留实例凭据隔离、完整历史、推理文本、
取消及流终止校验。TogetherAI 接入 rerank、multipart ASR、二进制 TTS 和 base64 SSE TTS；
Zhipu 接入 ASR 与普通/流式 TTS；OpenRouter 接入有界 JSON base64 ASR 并保留已有 TTS。
具体能力按当前目录和驱动校验，不能由 Go 目录推断 Python 或真实供应商兼容性。

FuturMix 使用静态目录与 OpenAI 聊天/SSE，不提供动态模型发现或付费连接探测。
DeepInfra 支持原生 rerank；`top_n=0` 保留全部结果，零分合法，缺失/null/非有限分数失败。
Bedrock 支持文本 Converse、二进制 Converse-Stream 与 SigV4 模型发现；实例未提供 URL 时
按经过校验的 AWS region 构造端点，显式实例 URL 同时绑定推理与发现。认证字段、默认凭据链
模式及未支持能力见 [Go 模型说明](../../internal/entity/models/README.md)。受控协议验收不代表
生产 IAM 或真实付费供应商已验收。

Go 模型目录中 `model_types` 表达能力（如 `chat`、`embedding`、`rerank`）；租户模型
的 `model_type`、旧 `mdl_type` 和按类型筛选继续使用这些能力值。`class` 表达模型系列
（如 `gpt`、`gemini`、`qwen3`），通过 `ChatConfig.ModelClass` 供驱动选择行为，不能
替代能力值。系列依次取模型显式 `class`、provider 默认 `class`、模型 ID 最后一段的
首个连字符之前内容，并转为小写；例如 `Qwen/Qwen3-8B` 的系列是 `qwen3`，请求仍
保留完整原始模型 ID。聊天系列由受信模型目录赋值，调用方字段不参与决定；Go 配置也
不影响 Python 模型页。

| 路径 | 行为 |
|---|---|
| `POST /api/v1/chat/to_model` | body 必须包含 `provider_name`、`instance_name`、`model_name` 和非空 `messages`；兼容旧字符串 `message`，两者不能同时传。普通 JSON 或文本 sender SSE。`stream` 省略与 false 都选择 JSON，但配置保留是否传值；`thinking` 省略时使用模型默认，显式 true/false 优先。CLI 同步使用本入口；原 provider models POST 现用于模型声明，旧聊天载荷不再接受 |
| `POST /{provider_name}/instances` | body 为 instance_name、api_key（vLLM/Ollama 可省略）、base_url、region。自定义 URL 以 HTTP(S) API 根目录为准；region 为空归一为 default，base_url 优先于 provider 地域目录；同 provider 的重复实例名返回冲突 |
| `POST /{provider_name}/instances/{instance_name}/models` | 声明自定义 model_name、model_types（兼容旧 model_type）、正整数 max_tokens 与可选 thinking；路由身份为准，body 的 provider/instance 若传入须一致。仅租户 owner 可操作，重复声明返回业务冲突 |
| `DELETE /{provider_name}/instances/{instance_name}/models` | `model_ids`（已保存模型 ID）和 `models`（名称）可单独或合用，至少选一个模型。按 owner 租户、provider 和实例限定范围，同一行只删一次。存在缺失项或数据库写入失败时整批回滚。已停用的目录模型保留状态行，防止按名称调用时重新启用 |
| `DELETE /{provider_name}/instances` | body 为非空 `instances` 名称数组。先检查全部名称并报告缺失项，再在同一事务内删除实例及其模型，任一写入失败整批回滚 |
| `GET /{provider_name}/instances/{instance_name}/models` | 合并目录与实例自定义模型，status 为 active/inactive；自定义模型保留 model_types、max_tokens、thinking 与原始 extra，目录 features 保留。active 表示启用声明，不代表已通过远程连接或推理检查 |
| `PATCH /{provider_name}/instances/{instance_name}/models/{model_name}` | body 的 `status` 取 `active` 或 `inactive`。可用 `model_id` 指定已保存的模型，仅按 ID 更新时路径以 `/models/` 结尾。两种选择同时传入时必须指向同一行。目录模型首次按名称设置状态会生成模型 ID，后续启停保留该 ID |
| `GET /{provider_name}/instances/{instance_name}/connection` | 使用该实例已保存的凭据和端点。临时凭据使用 `POST /{provider_name}/connection` 探活。Google 通过实际模型分页列表检查连接；vLLM 通过真实非空模型列表检查连接 |
| `GET /{provider_name}/instances/{instance_name}/models?supported=true` | 返回 provider 支持的模型名；Google 遍历全部页，保留 `models/` 前缀 |

Google 使用 Gemini genai SDK，BaseURL 依次按 region/空 region 与 default 选择。
JSON 成功继续返回 `code`、`answer`、`reasoning_content`；sender 先发 `[REASONING]`
再发 `[MESSAGE]`，实际文本答案成功后才发完成帧。provider/SQL/写流错误为安全非零
JSON 或错误 SSE，取消传到 SDK 请求；空候选/空内容不会伪成功。Google embedding、
余额与旧 channel-only streaming 明确不支持。实际本地验收采用受控身份和 provider
HTTP，不表示远程 Google 账号、生产身份、完整 worker 或 Web 页面已验收。

Go 检索和 ChatSession 统一通过 `internal/entity/models` 驱动。模型绑定接受
`model@provider`（默认实例名 `default`）和 `model@instance@provider`，空名称按租户对应
默认模型解析。旧 `tenant_llm` 的模型名、APIKey/APIBase 兼容路径保留；仅新 provider 或
默认实例记录不存在时可使用旧凭据，显式实例名不会切换凭据。禁用模型、禁用实例、模型
类型不匹配和数据库错误均失败。每次绑定创建独立 driver，自定义 base_url 优先，否则复制 region/default URL；不改全局 provider 配置。
模型实例列表/详情同时保留 region 和持久化原始 extra；自定义模型的启停保留 Extra。
模型 max_tokens 声明表示容量元数据，不自动作为本次生成的 max_tokens；生成配置仍由调用方传入。
关键词提取、跨语言及自动 metadata filter 统一使用 GetChatModel 绑定，保留实例 URL、
模型默认配置与请求取消；重复的 ModelCredentials / 按 API key 聊天入口已删除。
默认模型名称查询保持原始引用；空默认模型返回明确错误，未设置 TTS 返回空名称。
API/CLI 允许创建名为 default 的实例；自定义模型可设置和查询为默认模型，受同一启用状态校验。
实例改名/改凭据当前未实现，返回明确错误，不返回成功，也不自动改写历史引用。

Go 存储管理使用下列已鉴权入口，数据集身份和 tenant 命名空间从 SQL 授权记录取得：

| 路径 | 选择与效果 |
|---|---|
| `POST/DELETE /api/v1/tenant/chunk_store` | body 指定 `kb_id`；创建另传正整数 `vector_size`，沿既有 KB 管理权限创建/删除 chunk store |
| `POST/DELETE /api/v1/tenant/metadata_store` | 只管理当前用户的 tenant metadata store |
| `POST /api/v1/tenant/dev_insert_chunks_from_file` | 服务端文件导入；完整核对 dataset、tenant namespace 和全部 chunk 文档身份后写入 |
| `POST /api/v1/tenant/dev_insert_metadata_from_file` | Go 开发工具导入当前租户的文档元数据 |
| `DELETE /api/v1/datasets/{dataset_id}/documents/{document_id}/chunks` | body 非空 `chunk_ids` 或 `delete_all: true` 二选一，URL 身份不能被 body 替换 |
| `POST /api/v1/document/delete_meta` | body 为 `doc_id` 和可选 `keys`；KEYS 是 JSON 数组编码的字符串，如 `"[\"author\"]"`。省略删除整条 metadata；显式空数组、null、重复或空键拒绝 |

这些入口替换旧 Go 内部 table/chunk-rm 路由，CLI 使用 `CHUNK STORE`、`METADATA STORE`
和带 `IN DATASET` 的完整文档范围，语法见 [CLI README](../../internal/cli/README.md)。
ES 按物理 metadata ID 原子删除所选键；Infinity 使用严格解码后的 SDK 读改写，
不声明跨客户端并发写入的原子性；通用 Milvus 写入能力仍明确不可用。

Go embedding 驱动统一使用 `Embed(modelName, texts, apiConfig, embeddingConfig)`，
绑定后的模型使用 `Embed(texts)`，返回带全局输入索引的 `[]EmbeddingData`（`index`、
`embedding`）。检索通过 `Query` 标记查询，维度通过 `Dimension` 传递；配置与 context
按调用隔离。共享 HTTP 路径每 32 条分批，批内索引重建为全局索引；空输入不调用供应商。
缺失、重复、越界索引，空向量、数量或维度不匹配、null 和非有限数均失败，合法零分量保留。
`POST /api/v1/embeddings` 返回真实向量，CLI 展示索引与由向量长度计算的维度。
`ModelBundle` 与旧 entity 模型接口已退出；其无活动消费者的 token 估算随旧抽象删除。

Go `/v1/conversation/completion` 的 session 调用直接绑定租户 ChatModel。`stream` 和
`thinking` 保留缺省/显式 false，配置按模型默认、dialog 设置、请求覆盖的顺序合并；
角色历史与 dialog system prompt 通过普通请求或历史 sender 发送。`APIConfig` 同时传递
context、region、APIKey，HTTP 断开终止 provider 请求；sender/provider/持久化错误不发送
成功终帧。stream 保留 `conversation_id`、`message_id`、累计 answer 和 reference 数组，
并返回累计 `reasoning_content`；正常结束的 `data: true` 在 session 持久化成功之后发送。
指定 `llm_id` 的临时调用不落库。成功保存完整用户历史及助手答案；错误和取消不保存部分答案。

历史聊天及多模态历史 SSE 支持 Google、Aliyun、VolcEngine、Moonshot、MiniMax、Zhipu-AI、vLLM、
DeepSeek、Gitee、SiliconFlow。驱动统一使用 `ChatWithMessages(modelName, apiConfig, messages, config)`，
返回 `ChatResponse`（answer/reasoning_content）；旧单文本 Go helper 委托消息接口。
普通与流式 provider API、session 保留每条消息的角色和 content；content 接受非空字符串或
`text`/`image_url`/`video_url`/`file_url` 对象数组，图片接受 HTTP(S) 或 base64 image data URL，
video/file 只接受 HTTP(S) URL。后两种 URL 原样交给兼容 provider；Google adapter 明确拒绝，
不会丢弃或降成文本。是否支持具体媒体仍取决于供应商模型。
空 messages、空/非法 content、未知 part/role、空答案均报错；assistant 的 `reasoning_content`
可随输入历史传给兼容 OpenAI 格式的 provider。Google 将 system 独立为 system instruction，
图片 data URL 解码为含原始 MIME 的 inline data，HTTP(S) URL 作为 file URI，不在本机下载。
Google system content 仅支持文本；image detail 仅透传给兼容 OpenAI 格式的 provider。

流式传递完整 content parts 与历史，不截取首条或将图片降成文本；未知 part 明确报错。
Google 必须收到供应商结束标记，异常 EOF 不发送成功终帧；assistant reasoning 映射为 thought part。
CLI 普通文本改发单项 messages；有效 JSON 数组按 content parts 校验，非法 part 报错；
非 JSON 的方括号文本继续作为字符串发送，保留旧文本输入习惯。
CLI 同时接受 `CHAT WITH "model@instance@provider" MESSAGE "问题" IMAGE "https://host/a.png"
"/path/local.png" VIDEO "https://host/a.mp4" FILE "https://host/a.pdf";`，可加 `STREAM THINK` 前缀
和 `EFFORT HIGH` / `WITH VERBOSITY LOW`。旧 `CHAT "问题"` 与位置式模型参数保留。
本地图片按实际 MIME 转 base64 data URL（最大 20 MiB），video/file 不读取本地文件。
`AUDIO` 明确报未支持，Skills 与 context engine 命令分流不变。
旧 message 的 HTTP 请求仍受相同身份、实例和模型能力校验。真实图片理解取决于所选远程模型，
本地 HTTP 合同通过不等同于远程多模态能力已验收。
Go 会话的流式和普通回答共用授权检查和检索流程，按对话配置使用知识库或 Tavily。
当前消息中的上传附件须通过用户归属校验，附件内容只参与本次请求。
仅声明 image2text 的模型不可作为 chat 绑定。

VolcEngine 使用 Ark 的 `chat/completions`、`models` 和 `files` 端点，支持普通文本聊天、
完整角色历史、sender SSE、模型发现及连接检查。`thinking=true` 且未指定 effort 时用
`medium` 并启用思考；`doubao-seed-2-0-pro-260215` 默认开启 thinking，配置同时保留
`clear_thinking=true`。effort 的 none/minimal 关闭思考并映射 minimal，auto/default 映射
medium，low/medium/high 保留值；已有 xhigh 支持保留，显式 false 关闭思考。
SSE 同一 delta 的 reasoning/content 均转发，sender 错误、
取消、异常响应或提前断流不发送成功完成帧。APIKey 可为普通 Ark key，也可为含
`ark_api_key` 的旧 JSON 形式。embedding/rerank、余额和旧 channel-only streaming
继续明确不可用；账号权限及远程 Ark 服务仍需实际账号验收。

vLLM 使用实例的 API 根 URL，标准 GET models 与 POST chat/completions，不根据 Qwen/GLM
名称改成异步端点。支持文本、完整历史、推理/正文 sender 和请求取消；thinking 显式值
通过 chat_template_kwargs.enable_thinking 发送。空 key 不发送 Authorization。非空文本与
[DONE] 才构成成功完成，provider/JSON/传输/sender 错误均传播；embedding、rerank、
多模态、语音、OCR、余额及旧 channel-only streaming 尚未实现，调用返回明确错误。

CLI 支持以下声明（旧实例命令的位置式 key 与省略分号仍兼容）：

```sql
CREATE PROVIDER 'vllm' INSTANCE 'local' KEY '' URL 'http://localhost:8000/v1' REGION 'local';
ADD MODEL 'Qwen/Qwen2-0.5B' TO PROVIDER 'vllm' INSTANCE 'local' TOKENS 131072 CHAT VISION THINK;
DROP MODEL 'Qwen/Qwen2-0.5B' FROM 'vllm' 'local';
```

ADD MODEL 的能力选项为 chat、vision、embedding、rerank、asr、tts、ocr；vision/asr
分别映射为现有 ModelType 的 image2text/speech2text；可声明多个能力，但不允许重复。
完整列表写入 Extra.model_types，首项继续写入 model_type；旧请求和无列表的旧记录
保持单能力语义。两字段同时传入时 model_type 必须等于列表首项；空列表和冲突报错。
实例列表及模型绑定读取完整能力集；仍只消费 model_type 的旧调用方只看到首项。
thinking 需要列表包含 chat/image2text。声明能力不会实现驱动尚未支持的能力；
ChatConfig.Vision 为可选布尔配置，保留缺省和显式 false，不据此开启图片输入。
DROP MODEL 也接受 FROM PROVIDER 'p' INSTANCE 'i'，仅 USER 模式可用。
旧 ADMIN 的 DROP MODEL PROVIDER 只有 parser、没有 executor，已移除该无效语法。
删除后的重复请求返回 not found；不存在项不会静默忽略。相关 CLI 写操作要求响应含
显式 code=0，错误不回显服务端原始正文。删除与声明、启停通过实例锁串行化，
避免删除后出现孤儿模型。
非空 URL 配合缺省或空 region 时 CLI 使用实例名；API 的空 region 使用 default。CLI HTTP 请求
超时为 300 秒；provider 的文本请求仍沿用 120 秒上限与请求 context 取消。

现有实例 api_key 的全局唯一索引仍保留，因此重复凭据或第二个空 key 实例可能被数据库
拒绝；需要多个无 key/同 key 本地实例时，建议另做迁移到 provider/instance 归属的唯一约束，
并核查旧重复数据与调用方，而非以占位凭据绕过。PostgreSQL scratch 和受控身份/HTTP
验收不代表 MySQL、远程 vLLM、生产认证或 Web 模型页验收。

MiniMax 支持非流式文本、完整角色历史、正文/推理 sender SSE 与模型发现（无请求体的
`GET /v1/models`）。模型 thinking 缺省来自目录，显式 false 可覆盖；请求编码为
`thinking.type=adaptive/disabled`，开启时设置 `reasoning_split=true`。聊天入口固定
JSON/SSE 协议，不受反向 stream 配置影响；取消、sender 错误、非法事件、截断及
`base_resp.status_code` 非零均返回失败，不发成功结束标记，也不记录原始响应。
原有 files 连接检查保持不变；本驱动不支持 embedding、语音或其他未实现能力。

Moonshot 支持普通文本聊天、完整角色历史和 sender SSE，复用现有注册与
`configs/models/moonshot.json` 的 URL、端点和模型 thinking 默认。普通调用固定使用
JSON，sender 调用固定使用 SSE，`ChatConfig.Stream` 不覆盖入口的响应模式。
`thinking` 省略时不新增请求参数，所选模型默认由服务层传入；显式 false 发送
`thinking.type=disabled`。同步响应的 `reasoning_content` 为可选字段，有值时移除首个
前导换行；模型默认开启思考时返回的推理内容同样保留。SSE 同一 delta 的推理与答案
均转发；只有收到非空答案及 `[DONE]` 才发送完成帧。HTTP/业务错误、无答案、坏 JSON、
sender 错误和提前断流均失败，聊天错误不回显供应商错误正文；单消息与 sender 请求
使用 `APIConfig.Context` 传播取消。历史聊天接口仍只接收 APIKey，沿用绑定后的地域 URL
和 120 秒客户端超时；旧 channel-only streaming 继续明确不可用。

SiliconFlow embedding 按最多 32 条输入分批，验证数量、索引、维度并按输入顺序返回；
rerank 请求完整 `top_n`，按文档索引归位，缺失/重复索引和异常响应失败。智谱 embedding
路径为 `embeddings`。OpenAI 兼容的旧 embedding 能力保留，不据此声明新增 OpenAI Go
聊天能力。ChatSession 的 `ModelBundle` 保留其调用接口和完整消息历史；其旧 channel
接口仍返回整段答案，Provider API 的 sender SSE 才是增量流。

Go 驱动测试使用受控 HTTP provider；模型绑定和带斜杠模型名的状态操作使用独立
PostgreSQL scratch 库及 SQL 读回，不能替代远程供应商、生产身份、完整检索存储或 Web
页面的验收。Go `cmd` 的独立 main 分别构建；heartbeat 获取 IP 的错误明确报告，仍保留
无非 loopback IPv4 时的 loopback 回退。

## 系统 API

系统 API 使用本文档的基础 URL，即 `/api/v1`。旧版 `/v1/system/*` 路由仍可用于兼容历史客户端，并已在 OpenAPI 中标记为 deprecated；新集成应优先使用本节 RESTful 路径。

### 连通测试

检查 MultiRAG 服务是否可访问。

**请求**

```
GET /system/ping
```

**响应**

```
pong
```

### 获取系统版本

获取当前服务版本。

**请求**

```
GET /system/version
```

**响应**

```json
{
  "retcode": 0,
  "retmsg": "success",
  "data": "0.9.9"
}
```

### 检查系统健康状态

检查数据库、Redis、文档引擎、对象存储和聊天服务等关键依赖的健康状态。该接口不需要 API Key。

**请求**

```
GET /system/healthz
```

**状态码**

| 状态码 | 说明 |
|--------|------|
| 200 | 所有关键依赖正常 |
| 500 | 至少一个关键依赖异常 |

**响应示例**

```json
{
  "database": {
    "status": "green",
    "elapsed": "3.2"
  },
  "redis": {
    "status": "green",
    "elapsed": "1.1"
  },
  "storage": {
    "status": "green",
    "elapsed": "5.6"
  }
}
```

### 列出 API Tokens

列出当前登录用户所属 owner 租户下的 API Tokens。
CLI 使用的 `GET /system/keys`、`POST /system/keys` 和 `DELETE /system/keys/{token}`
分别与下文的 tokens 接口共用相同处理器和权限。

**请求**

```
GET /system/tokens
```

**响应**

```json
{
  "retcode": 0,
  "retmsg": "success",
  "data": [
    {
      "tenant_id": "tenant-uuid",
      "name": "API Token",
      "description": null,
      "token": "multirag-...",
      "beta": "abcdef1234567890abcdef1234567890"
    }
  ]
}
```

### 创建 API Token

为当前登录用户所属 owner 租户创建新的 API Token。`name` 可通过 JSON body 或 query 参数传入；未传时默认使用 `API Token`。

**请求**

```
POST /system/tokens
```

**请求体**

```json
{
  "name": "My Token",
  "description": "Used by automation"
}
```

| 参数 | 类型 | 必需 | 说明 |
|------|------|------|------|
| name | string | 否 | Token 名称，最长 20 个字符 |
| description | string | 否 | Token 描述 |

**响应**

```json
{
  "retcode": 0,
  "retmsg": "success",
  "data": {
    "tenant_id": "tenant-uuid",
    "name": "My Token",
    "description": "Used by automation",
    "token": "multirag-...",
    "beta": "abcdef1234567890abcdef1234567890"
  }
}
```

### 删除 API Token

删除当前登录用户所属租户下的指定 API Token。

**请求**

```
DELETE /system/tokens/{token}
```

| 参数 | 类型 | 必需 | 说明 |
|------|------|------|------|
| token | string | 是 | 要删除的 API Token |

**响应**

```json
{
  "retcode": 0,
  "retmsg": "success",
  "data": true
}
```

### 获取日志级别

获取当前运行时日志级别配置。

**请求**

```
GET /config/log
```

**响应**

```json
{
  "retcode": 0,
  "retmsg": "success",
  "data": {
    "root": "INFO",
    "sqlalchemy": "WARNING"
  }
}
```

### 设置日志级别

运行时调整指定包的日志级别。

**请求**

```
PUT /config/log
```

**请求体**

```json
{
  "pkg_name": "core.utils.redis_conn",
  "level": "DEBUG"
}
```

| 参数 | 类型 | 必需 | 说明 |
|------|------|------|------|
| pkg_name | string | 是 | 包名或 `root` |
| level | string | 是 | 日志级别，例如 `DEBUG`、`INFO`、`WARNING`、`ERROR` |

**响应**

```json
{
  "retcode": 0,
  "retmsg": "success",
  "data": {
    "pkg_name": "core.utils.redis_conn",
    "level": "DEBUG"
  }
}
```

## 健康检查

### 健康状态

检查服务健康状态。

**请求**

```
GET /health
```

**响应**

```json
{
  "status": "ok"
}
```

## 错误码

| 错误码 | 说明 |
|--------|------|
| 0 | 成功 |
| 1001 | 参数错误 |
| 1002 | 认证失败 |
| 1003 | 权限不足 |
| 1004 | 资源不存在 |
| 1005 | 资源已存在 |
| 2001 | 服务内部错误 |
| 2002 | 服务不可用 |

## OpenAPI 文档

完整的 OpenAPI 规范可通过以下地址访问：

```
http://<your-server>:8123/docs
http://<your-server>:8123/redoc
```

---

Python 客户端按本文 HTTP 合同调用；当前仓库不再提供旧 SDK 的 `Session.ask` 接口。


Go Ollama driver 使用原生 `POST /api/chat` 与 `GET /api/tags`，实例 base_url 为服务根 URL
（例如 `http://localhost:11434`）。非流式要求 done=true；流式逐条解析 NDJSON，保留 thinking
和正文，并在 done=true 且有正文时发送 `[DONE]`。空列表可证明服务连通，但不代表已安装模型。
聊天历史的多段文本和 base64 图片映射到原生 content/images；远程图片 URL、video/file、audio
明确报不支持，不在服务端下载或静默降成文本。请求取消传至 HTTP，长流无总时长上限，普通调用
有 120 秒请求超时，流式另有闲置超时。embedding 默认使用原生 `/api/embed`，按 32 项分批，
校验数量、维度和有限非 null 分量并保留全局输入索引；显式配置的 OpenAI 兼容 embedding
端点继续使用共享严格校验。API key 可选；Rerank 明确未实现。
协议参考 [Ollama chat](https://docs.ollama.com/api/chat) 与 [模型发现](https://docs.ollama.com/api/tags)。
Moonshot 普通/流式聊天未显式配置 temperature 时使用 0.6，显式 0 保留。


Go xAI factory 使用真实 driver，实例 API key 与 base_url 独立绑定。普通请求强制 stream=false，
流式强制 stream=true；保留完整消息、content parts 和 reasoning_content，结束以 `[DONE]`
或非空 finish_reason 为准，且必须已收到正文。非法 JSON/字段、供应商错误、HTTP 非 200、
未收到结束标记的 EOF、取消和 sender 错误均返回失败。模型发现使用无请求体的 `GET /models`，
连接检查要求有效且非空的模型列表。非流式调用 120 秒超时，SSE 使用请求 context，无总超时。
本地验证使用受控 HTTP/SSE 与独立数据库，不表示已通过真实 xAI 凭据或远程模型验收。

Go 并行实现还提供已鉴权的 `GET /api/v1/connectors/{connector_id}`，只读取有权访问的
连接器元数据，响应不含 `config` 或数据源凭据。角色、响应字段与独立 SQL 验证边界见
[Go connector metadata](../ragflow-porting/go-connectors.md)。

Go 新增 HuaweiCloud、ModelScope、OrcaRouter 和 Qiniu 的目录、factory 与实例消费链；
现有 provider 的发现、Replicate rerank 和 xAI 音频按各自协议执行。具体能力、路径与
明确不支持的功能统一见 [Go 模型驱动合同](../../internal/entity/models/README.md)。
这些 Go 能力不改变 Python 生产模型目录；受控 HTTP/SQL/CLI 验收不等同真实供应商验证。

## 连接器 API

### Box 浏览器授权

在 `/api/v1/connectors/box/oauth/web` 下，登录用户向 `POST /start` 提交应用的
`client_id` 和 `client_secret`。保存返回的 `flow_id` 并在浏览器打开 `authorization_url`。
由 Box 将浏览器带回已配置的 `GET /callback`，不要自行拼接回调参数。
发起者向 `POST /result` 提交 `flow_id`。等待授权时返回 `RUNNING`，成功凭据只可领取一次。
凭据仅用于保存连接器，避免在日志或页面中展示。

## 文件完整快照与历史

文件提交保存目录的完整状态：包含当时所有文件、空文件和子目录的名称、父目录、
大小及 SHA-256。历史树仅使用持久化元数据；普通 Files 的移动、重命名或删除不会改变
已有快照。Python 生产后端与并行 Go 实现使用相同表与对象格式。

以下路径都挂在 `/api/v1` 下。`workspaces/{id}` 使用 File 目录 ID。
`datasets/{id}` 使用数据集 ID，必须唯一解析到该租户的知识库目录。
名称映射缺失或重复时返回 409。没有 memories 或 skills 的文件提交别名。

| 方法 | 相对所选目录的路径 | 结果 |
| --- | --- | --- |
| POST | `/commits` | 原子应用普通文件变更并保存完整快照 |
| GET | `/commits` | 提交历史，支持 `page`、`page_size` 和 `desc` |
| GET | `/commits/{commit_id}` | 提交元数据与变更记录 |
| GET | `/commits/{commit_id}/files` | 本次相对父提交的变更记录 |
| GET | `/commits/diff?from={id}&to={id}` | 比较两个完整快照 |
| GET | `/changes` | 比较当前工作目录与最新完整快照 |
| GET | `/commits/{commit_id}/tree` | 当时的完整目录树 |
| GET | `/commits/{commit_id}/files/{file_id}/content` | 当时的文件内容 |

`GET /api/v1/workspace-files/{file_id}/versions` 返回有权访问的目录中的该文件变更历史。
文件行已删除时仍可查询历史；所属目录和成员权限需要仍然有效。

所有入口均要求有效身份与目标租户的有效成员关系。数据集读取还遵守 `me` / `team`
可见性，写快照只允许创建者、owner 或 admin；直接目录别名执行相同数据集权限检查，
不能绕过私有目录。祖先、子文件、提交和内容分别限定到授权目录与租户。
Python Web JWT 的个人租户可以与目标共享租户不同，权限仍由目标租户成员关系决定。
Skills、连接器等托管目录使用各自生命周期；普通父目录包含托管子目录时拒绝整体快照。
关联到 Document 的数据集文件编辑返回 409，应先走现有数据集文档生命周期，再创建快照。

创建示例：

```json
{
  "message": "新增说明文件",
  "parent_id": "当前已读到的提交ID",
  "files": [
    {
      "file_id": "调用方生成的唯一文件ID",
      "operation": "add",
      "file_name": "note.txt",
      "content": "说明内容"
    }
  ]
}
```

`message` 和 `files` 必填；`files: []` 保存当前完整工作目录。`add` 要求新的文件 ID、
`file_name` 与 `content`，`modify` 要求现有文件 ID 与 `content`，`delete` 只删除普通
文件行，`rename` 要求 `new_name`，可用 `old_name` 检查名称未变。内容允许空字符串。
文件夹删除、越界文件 ID、重复 ID、重复同级名称、路径型名称和未知 JSON 字段均拒绝。
一次快照最多 1000 个节点、32 MiB 内容；提交消息最多 512 个字符。
历史分页每页 1–100 条，以持久化 `sequence` 排序，不依赖同毫秒时间戳。

`parent_id` 省略时在目录根行锁内接续最新提交；显式 null 要求没有父提交，提供具体 ID
则要求当前 head 匹配，否则 409。Python 和 Go 通过相同 SQL 根目录锁串行更新。
完整快照会包含当前目录全部状态，`files` 是创建快照前应用的工作目录编辑。

成功响应为 `{"code": 0, "message": "success", "data": ...}`。无权访问或不存在的资源
返回 404，失效凭据返回鉴权错误；参数错误为 422、head/生命周期冲突为 409，存储不可用
或校验失败为 503。Go 沿用其既有鉴权中间件的业务错误信封。content 响应为
`{"content": "..."}`，按 UTF-8 解码，非法字节替换；它不是原始二进制下载接口。

快照对象使用 `.file-commits/{tenant}/{folder}/{commit}/{hash}`；普通 Files 的工作副本
使用独立 `.file-working/...` 键，删除工作副本不影响历史对象。对象写入后校验字节和哈希，
SQL 失败时仅补偿本次新写对象并严格确认删除。SQL COMMIT 的确认丢失时独立读回结果，
不能确认则保留对象并报需要恢复，禁止盲删可能已提交的历史内容。
历史对象不会由文件提交 API 清除；已有历史与替换前工作对象的保留/回收需单独管理。
根行锁协调文件提交写入；旧 Files / 数据集的其他写入入口尚未统一使用该锁，
创建快照时应避免同时经其他入口编辑同一目录。
