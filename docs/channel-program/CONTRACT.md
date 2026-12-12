# Channel 前后端契约

> **契约版本**：`channel-api/v1` · **最后变更**：2026-12-12 · **变更提交**：见文末变更日志
>
> 本文件是 channel 前后端接口的**唯一真源**。前端仓不得保存第二份契约描述。
> 契约变更 = 改本文件 + 在本文件末尾的变更日志追加一行
> （见 [PROGRESS 维护协议第 4 条](PROGRESS.md#维护协议mandatory--任何处理本文档条目的-agent-必须遵守)）。
>
> **版本号按语义 bump，不是每次改动都 bump**：向后兼容的**加法**（新增字段、新增端点、
> 新增错误码取值）只记变更日志；**破坏性**变更（删字段、改字段含义、改必填性）才 bump
> `channel-api/vN` 并同步 `web:src/api/channel.ts` 的 `CHANNEL_API_VERSION`。
> 前者 bump 会让 CHN-X2 那条版本断言天天误报，反而训练出「红了就改常量」的习惯。
>
> **v1 记录的是「今天实际是什么」，不是「应该是什么」。** 已知不符之处逐条标了 ⚠️
> 并挂到对应的 CHN ID 上——修好之后回来把标记去掉。

## 0. 这份文件是怎么来的

它是从 `web:src/api/__tests__/channel.test.ts` 的 **11 条断言**反推出来的（CHN-X1）。
那个文件今天是**事实上的契约测试却没有任何文档在它背后**——它在 CI 里跑（`npm run test:api`
的 glob 命中 `src/api/__tests__/*.ts`），所以它断言什么，什么就是实际生效的契约。
本文件让那些断言有一份可以对照的文档。

**其中有三条断言编码的是「今天的错误行为」而非「意图行为」**，见 §6。

---

## 1. 端点清单

前端统一走 `apiClient`，`baseURL` 为 `${API_BASE_URL}/api`，路径带 `/v1`。
断言见 `channel.test.ts:255-278`（`'channel API uses RESTful /api/v1 endpoints'`）。

| 方法 | 路径 | 用途 | 前端消费方 | 版本 |
|---|---|---|---|---|
| GET | `/chat-channels/providers` | provider manifest 列表 | `channelAPI.listProviders` | v1 |
| GET | `/chat-channels` | 租户渠道列表（含 runtime） | `channelAPI.list` | v1 |
| GET | `/chat-channels/{id}` | 单渠道详情 | `channelAPI.get` | v1 |
| POST | `/chat-channels` | 创建渠道 + binding | `channelAPI.create` | v1 |
| PATCH | `/chat-channels/{id}` | 更新连接配置与 binding | `channelAPI.update` | v1 |
| DELETE | `/chat-channels/{id}` | 删除渠道（级联四张表） | `channelAPI.remove` | v1 |
| PUT | `/chat-channels/{id}/binding` | 只改绑定目标 | `channelAPI.putBinding` | v1 ⚠️ |
| POST | `/chat-channels/{id}/enable` | 启用 binding | `channelAPI.enable` | v1 |
| POST | `/chat-channels/{id}/disable` | 停用 binding | `channelAPI.disable` | v1 |
| POST | `/chat-channels/{id}/verify` | 用**已存**凭据向 provider 做一次连接自检 | `channelAPI.verify` | v1 |
| GET | `/chat-channels/{id}/runtime` | 脱敏后的运行状态 | `channelAPI.runtime` | v1 |
| GET | `/chat-channels/{id}/pairing?binding_id=…&generation=…` | 当前绑定的 WhatsApp 配对状态与短时码 | `channelAPI.pairing` | v1 |

⚠️ **`PUT /{id}/binding` 在前端是死代码**：`channelAPI.putBinding` 有定义、无生产调用点，
而且 `channel.test.ts:219,252` 两处**主动断言 `putCalled === false`**。所有绑定修改都被塞进
PATCH，导致改一次绑定必须连带重发整个 `config`。→ 见 §6-C。

**`POST /{id}/verify`（CHN-O6 后端 + CHN-O13 前端，两侧均已上线）**。要点：

- **请求体为空**。被检查的是服务端已存的凭据，不是请求里带来的。多开一个明文
  App Secret 的入口就多一处泄漏面，而且它回答的是「一个还没保存的值好不好用」。
  因此**只对已存在的渠道可用**，「还没保存就想试一下」不在这条的范围内。
- 成功：`data = {"verified": true, "provider": "<name>"}`。
- 失败：走标准错误信封，四个新错误码见 §4.1。**`CHANNEL_CREDENTIAL_REJECTED`
  与 `CHANNEL_VERIFICATION_UNAVAILABLE` 必须分开渲染**——前者是「凭据错了，去改」，
  后者是「这次没查成，凭据可能没问题」。混成一句文案会让管理员去重填一个本来正确的密钥。
- 有**每渠道冷却**（默认 10 秒），超出返回 `CHANNEL_VERIFICATION_THROTTLED`（retcode 107）。
  前端接的时候按钮要按这个禁用，不要靠用户自觉。

### 1.1 私有 execution capability preflight（EIM-U11 / CHN-X13）

`GET /api/v1/internal/channel-bindings/{binding_id}/execution-capabilities` 只供 generation-scoped managed
worker 使用，不属于前端 `channel-api/v1`。它沿用 workload bearer token 与
`X-Channel-Binding-Generation`，响应严格为：

```json
{
  "progressive_reply": true,
  "cancel_queued": true,
  "cancel_running": true,
  "regenerate": true,
  "retry": true,
  "feedback": true,
  "identity_event_receipt": true,
  "interaction_delivery": true
}
```

- 这是 Provider × Target × RunPolicy 的服务端交集，不下发 target type/id/revision、Canvas DSL、
  `commit_mode` 或 `effect_class`；后两个布尔值是 API/worker consumer 的加法服务能力，不是目标能力，
  也不携带配置或密钥。响应为 `Cache-Control: private, no-store`。
- worker 每次启动时为当前 binding generation 读取一次；同 generation 的进程重启可重新读取，消息、
  delta 和卡片 patch 不调用该端点。
- 旧 API、超时、非 200 或已知字段校验失败时，worker 继续 buffered 回答，但所有交互能力为 false；
  worker 忽略未来新增字段，以允许服务端做加法演进，删除或改变既有字段语义则必须升级端点版本。
- `interaction_delivery=true` 表示当前 API 版本支持 U15 durable delivery/ACK consumer；它与默认关闭、
  secret-bearing 的 `identity.mcp_interactions.enabled` producer gate 故意分离。先部署/广告 consumer、
  重启 worker，再启用 producer，才能避免已持久化 form 无 worker 领取的发布空窗。worker 不读取该配置、
  不持有 payload encryption key；旧响应缺字段时默认 false。
- `regenerate` 与 action retry 在 `POST .../executions` claim event 前再次按 Target 和 RunPolicy 授权；
  拒绝产生 SSE `execution_failed(error_code="CHANNEL_OPERATION_NOT_ALLOWED")`，且不占用 event claim。

### 1.2 私有 execution command 身份兼容态（EIM-C1/C2 · CHN-X5/X6）

`POST /api/v1/internal/channel-bindings/{binding_id}/executions` 只供 binding-scoped managed worker
使用，不属于前端 `channel-api/v1`。C1 的 consumer/tolerate 半步在既有 `actor` 上增加可选
`identity`，C2 的 producer/emit 半步让飞书 worker 发送同一形状：

```jsonc
{
  "event_id": "evt_opaque",
  "conversation_key": "provider-scoped-opaque-key",
  "message": {"type": "text", "content": "hello"},
  "actor": {
    "provider": "feishu",             // legacy，仍必填
    "subject": "ou_legacy",           // legacy，仍必填且仍是当前兼容输入
    "conversation": "oc_legacy",      // legacy，仍必填
    "identity": {                      // C1 新增，可选；不是 Principal
      "provider": "feishu",
      "provider_tenant_key": "tenant_external",
      "identifiers": [
        {"kind": "open_id", "value": "ou_external"},
        {"kind": "user_id", "value": "user_external"},
        {"kind": "union_id", "value": "on_external"}
      ]
    }
  }
}
```

当前兼容规则：

- `actor.provider/subject/conversation` 仍全部必填；有 `identity` 不能替代任何 legacy 字段。
- `identity.provider` 必须与 legacy `actor.provider` 相同；identifier 的 `kind/value` 必须非空、
  无首尾空白，kind 在同一 assertion 内唯一。未知但有界的 kind 可被 tolerate，留给后续 Provider
  resolver 解释，不能自动成为 canonical subject。
- 所有模型保持 `extra="forbid"`。`tenant_id`、target/revision/session、`principal_id`、role、scopes、
  audience、confirmation、access token、`app_id` 或 `provider_account_key` 无论放在 actor、identity
  还是 identifier 中都不被接受；`app_id`/Provider Account 只从服务端 binding ownership 取得。
- identity 缺失时，旧 actor 的 `model_dump(mode="json")` 与 C1 前逐字段相同，不新增
  `"identity": null`；runtime client 也保持旧 request bytes。飞书 C2 要求事件 header tenant 与 sender
  open ID，保留存在的 user/union ID；可选 sender tenant/app 分别与 header tenant/本地账户核对，app
  不进入 assertion。legacy subject 固定仍为 open ID，conversation 仍为 chat ID。
- Channel transport 内用冻结、repr 脱敏的 `IncomingIdentityAssertion`；Bridge、regenerate 与 runtime
  client 透传后才映射为 private DTO。日志只记录 identity/tenant presence、identifier kinds/count，
  不记录 tenant key、外部 identifier 或 app ID 的原值或 hash；既有 account/binding/message 等运维日志
  仍只使用不可逆短 hash 关联事件，不进入 identity 结构字段。
- execution resolver 在 C1/C2 不读取 structured identity；Tenant、目标和版本仍只由 workload credential
  与服务端 binding 决定，execution owner 绝不直接取自 assertion。C3 只允许在成功 claim 后，经服务端
  authority/link、I3/I4/I6 与 P1 验证后提升 Principal；legacy subject 永不直通。

因此这是 private API 的向后兼容加法，公开 `channel-api/v1` 不 bump，web 仓无字段或部署义务。C1
tolerate 与 C2 emit 均已完成。`896c582d` 通过 C2 定向 **104 passed**、独立兼容 **153 passed**、安全
扫描 **0 findings** 和完整门禁；重启后的两个飞书 worker connected，真实消息记录安全结构并由 private
API HTTP 200 完成。resolver 当时仍不 consume、`principal_id=None`，Canvas 为 `user_id=""`、
`exp_user_id=null` 且 10 张 EIM sidecar 零写入；这是 C2 的历史 live 边界。

C3/X7 已完成源码、自动门禁和部署 live：claim 后按 authority→initial I3→I4→I6→final I3→P1
提升 Principal；NO_LINK 保留 legacy anonymous，LINKED 损坏 fail closed。claim 与失败 tombstone 都覆盖
完整 dedupe window；Redis session 使用 tenant/principal owner envelope，legacy raw 仅 NO_LINK 可续用，
Dialog/Canvas 再校验 `principal_id` owner。该 private consume 不 bump 公开 `channel-api/v1`，也不改 web；
它只交付 Principal promotion/target ownership，不含 P2 的 Agent/RAG/Memory/Workflow/MCP 传播。证据为
定向 **203 passed**、`make verify` **2403 passed**、强制 integration **162 passed**。12:42 API 已重启到
`v0.9.9-579-g2b0482c7`，smoke 六组件全绿；真实飞书 live 覆盖 **2/2** account，四条 alias 收敛到
一个 active ExternalIdentity/一个 canonical User，仅有一条 valid NORMAL membership 与一条 BindingEvent；
Canvas、Dialog 各一条本次 Principal owner 记录且空 owner 为 **0**；Redis completed/replied 存在、
processing/failed 为 **0**。下一 EIM 主线为 P2；CHN-O9 可并行，C4/X8 等 deployment soak。

**EIM-P2 / CHN-X18 已实现的 private execution 契约**：LINKED 请求把 C3 已验证的同一份
immutable Principal 从 `TrustedChannelContext` 显式传入 Dialog/Canvas Graph、Agent、RAG、Memory、
Canvas workflow 与 MCP call context seam；不得在任何下游以 `principal_id or ""` 静默降级为匿名，
也不得让 DSL、模型输入或客户端字段覆盖服务端主体。Memory 读写至少按 tenant + platform user 隔离。
NO_LINK 继续保留明确的 legacy anonymous 分支，但不能成为 LINKED 失败的 fallback。Principal 只存在于
进程内 request/run context，不进入 public/private wire、DSL、prompt、日志或静态 MCP header；P2 不签
token、不获取 credential、不发送 bearer，这些仍属于 A2/P3。这里的 workflow 仅指当前 Channel 实际
执行的 Canvas Graph/component workflow，不扩到独立 `workflow/`、`workflow_v2/` 或
`api.run_platform`。实现使用 frozen、repr-safe 的 `api.identity.run_context.RunContext`，Memory ID
先校验 tenant，再用平台用户过滤读写；MCP wrapper 只持有实例级 opaque context。它不改变 public/private
wire 或公开 `channel-api/v1`，因此不 bump 版本。

### 1.3 私有 interaction delivery / callback（EIM-U15 / CHN-X15）

下列端点只供 generation-scoped managed worker 使用，不属于公开 `channel-api/v1`，也不由 web
消费。三条端点都沿用 binding-scoped workload bearer 和
`X-Channel-Binding-Generation`；服务端再次核对 path binding 与 token 中的 binding/generation，
claim/callback 响应使用 `Cache-Control: private, no-store`，ACK 返回空 204：

| 方法 | 路径 | 语义 |
|---|---|---|
| POST | `/api/v1/internal/channel-bindings/{binding_id}/interaction-deliveries/claim` | 租约领取一个待渲染的安全 form/terminal projection；无待办返回 204 |
| POST | `/api/v1/internal/channel-bindings/{binding_id}/interaction-deliveries/{delivery_id}/ack` | 只确认精确 owner + 未过期 lease + one-time delivery token 对应的卡片更新结果 |
| POST | `/api/v1/internal/channel-bindings/{binding_id}/interactions/{action_id}/revisions/{revision}/callbacks` | 持久接收一次有界 form callback；提交事务后返回 202 `accepted`，同 event 同 payload 返回 202 `duplicate` |

`claim` 请求只有 worker 生成的 `owner`，以及必须成对出现的可选 `action_id/revision`；服务端拥有
lease 时长。成功响应只含 `delivery_id/delivery_token/action_id/revision/kind/presentation_ref`、
安全 `projection`、form 专用 one-time `action_nonce`、`expires_at` 与可选稳定错误码。字段名、选项
value、action/nonce 都是不透明值；projection 不含 `requestState`、Principal、scope、工具参数或原始
schema。`ack` 只能提交 `owner/delivery_token/success/safe_error_code`，成功 ACK 不允许夹带错误码；
ACK 本身不执行 MCP。租约/token/generation 任一漂移或过期均 fail closed，失败交付按服务端有界退避
重新进入 pending，不能由 worker 自选重试窗口。

callback body 是 bounded、`extra="forbid"` 的
`event_id/nonce/action/message_id/actor/form_value`。native card 当前发出 submit 与 cancel；内部契约也
保留 decline 终态。飞书 adapter 在 app-bound WebSocket 事件上要求 header tenant、operator tenant、
本地 app account、operator open ID、conversation/message/event lineage 完整且一致，再构造 typed
operator assertion；这里**不宣称 webhook request-signature 验证**。presentation store 随后再核对
binding generation、provider/account、conversation、原卡 message、当前 revision、delivery 已完成和
one-time nonce。回调只在 receipt 与加密 payload 已进入 PostgreSQL 后才算 `accepted`；重复 event
必须同时匹配 presentation 与 payload digest，否则拒绝。

同步回调路径到此结束：它不解析 Principal、不等待 MCP/OA、也不恢复工具。API-local background
processor 另取有 fence 的 callback lease，重新读取当前 binding/generation/enabled/provider，沿
I3/I4/I6/P1 重新解析 verified Principal，再调用 U14 对当前 revision 做一次 accept/decline/cancel；
U14 自己继续负责工具 gate、identity TTL、lease、重授权和幂等恢复。字段错误可重新投递安全 form。
终态默认只投递 `completed/declined/cancelled/expired/failed` 的固定安全摘要并整卡替换原消息；只有
§1.4 EIM-L2/CHN-X20 的严格 opt-in envelope 可替换 completed message，任何其他原始工具结果或底层
异常仍不得显示。

原生 mapper 首期只接受严格的 JSON Schema object 子集：最多 4 个 request、合计 12 个字段、每个
枚举最多 20 项；支持 text、integer/number、boolean、date、single enum、enum array，文本最多 1000
字符。field/option 映射加密留在服务端，未知关键字、nested/ref/remote schema、pattern、非有限数、
非法日期、schema 外字段和重复多选全部拒绝。H5/URL、附件、人员选择、多步骤、密码/token/OAuth/支付
凭据均不在本阶段。CardKit `date_picker` callback 可返回 ASCII `YYYY-MM-DD ±HHMM`；只有 encrypted
mapping 已证明该 opaque 字段为 date 时，服务端才校验真实日历日与最大 `±14:00` offset，并归一为
`YYYY-MM-DD`。可恢复的字段响应错误拒绝当前 receipt 并重新投递 fresh-nonce form；密文/映射损坏仍
terminal fail closed。

这是 private additive contract，公开 `channel-api/v1` 不 bump。安全 rollout 必须是：先迁移并在
`identity.mcp_interactions.enabled=false` 下部署新 API → 重启全部 supervisor/child consumer，让其
能够消费 `interaction_required`、claim/ACK delivery 和持久 callback → 最后启用 producer 并重启
API。回滚先关闭 producer 并重启 API，停止产生新的 interaction，再处理或终态化已持久记录；不要先
降级 consumer，也不要对已有数据执行破坏性 downgrade。

### 1.4 L2 p2p leave preview / strict terminal projection（EIM-L2 / CHN-X20）

本节不新增 private/public endpoint，不改变 §1.3 callback body、ACK、状态码或 delivery wire，也不 bump
`channel-api/v1`。它只冻结一个允许 U15 form/terminal 安全 projection 消费的工具级 profile。

`preview_leave_form` 只允许 `chat_type=p2p`。表单 schema 必须是 flat/ref-free object，恰好 7 个字段：

| 字段 | CardKit/规范值 |
|---|---|
| `leave_type` | single select：事假、年假、星光假、阳光假 |
| `start_date` / `end_date` | `date_picker`；带 `±HHMM` 的 callback 只在 encrypted mapping 证明 date 时归一为 `YYYY-MM-DD` |
| `start_hour` / `end_hour` | numeric text input；Host 规范化为 integer，范围 0～23 |
| `start_minute` / `end_minute` | single select，`00` 或 `30` |

不允许 reason、Principal/身份、项目人员/项目经理、CC、remark、人员/附件、密码/token 或 schema 外
字段；nested/local ref/remote ref、H5/URL 和多步骤继续 deferred。CardKit 只收集上面字段，不产生
Principal、scope、业务授权或确认事实。当前更新卡使用 `update_multi`，加上请假数据的可见性要求，
因此不能把 p2p 卡片复用到群聊/话题；后续群聊需求必须独立评审并另立任务。

accept callback 仍先 durable receipt + 快速 ACK，随后后台重新验证 operator、tenant、binding、message
lineage、Principal、identity TTL、tool gate 与当前 revision。通过后只允许 of_mcp 的
`leave:read`、prepare/reusable、`leave_applicant` 工具对当前主体执行 OA preview，固定
`doCreateRequest` 调用数为 0；不得创建草稿、请假单或审批。decline/cancel/expiry、换人、过期 identity、lease
或 gate 失败都必须 OA 零调用。当前跨字段 `end > start` 在资源端恢复时验证：modern MCP
`2026-07-28` 的首次无效响应从 initial request id/state 切换到独立 correction id/state；连续无效可继续
返回同一 correction form。Host 每次持久化新的 interaction revision/presentation，并下发 fresh one-time
response nonce；legacy revision 继续 terminal failed。两条路径都必须 OA 零调用。

completed result 只有两种合法外形：直接 envelope，或 top-level **仅含** `result` 的 FastMCP wrapper：

```json
{
  "kind": "com.ofmcp/interaction-terminal",
  "version": 2,
  "title": "请假试算完成",
  "message": "当前用户的 OA 请假试算已完成。仅预览，未创建请假单或发起审批。",
  "fields": [
    {"label": "申请人", "value": "当前飞书用户（服务端验证）"},
    {"label": "请假类型", "value": "年假"},
    {"label": "OA 试算时长", "value": "5.5（单位遵循 OA 规则）"},
    {"label": "执行边界", "value": "仅预览；未创建草稿、未发起审批"}
  ],
  "preview_only": true
}
```

当前 producer 的内层必须精确六键；`kind` 逐字如上，`version` 必须是 int 2（bool 不算），
`preview_only` 必须是 bool true。`title`/`message` 必须非空、单行、全部 printable、首尾无空白且分别
最多 64/240 字符。`fields` 必须是 1..8 个精确 `label/value` 二键对象；label/value 分别最多 32/160
字符且遵守同一文本约束，label 不得重复。Host 继续只读接受历史精确四键 v1
`kind/version/message/preview_only`，但新 of_mcp 不再生成 v1。额外键、raw/nested result、错误
kind/version/type、换行/tab/控制字符、首尾空白、空串、重复 label 或超长一律不得进入卡片，completed
统一回退 `处理已完成。`；其他终态仍用 §1.3 固定摘要且禁止 title/fields。v2 completed 在飞书显示绿色
Card JSON 2.0 header 与两列字段行，不包含回调控件。该投影只是显示，不是授权或 Confirmation record。

运行配置仍 default closed。of_mcp `secure` profile 虽显式启用 interaction，但必须提供稳定
active-first requestState key ring，TTL 900 秒严格大于 MultiRAG InteractionSession 600 秒；缺 key、
旧 key 提前退役或恢复过期都 fail closed。仓库未配置真实 OA/HR authority、production A6 backend、
remote-release 或 rollout；不得宣称群聊、敏感写、H5/URL 或生产可用。当前代码/契约状态为 `✅`：
MR focused **89 passed** / verify **2762 passed** / 强制 integration **182 passed** / MCP compatibility
**22/22**。初始 of_mcp focused **114 passed** / verify **580 passed / 2 skipped** / contract diff
**breaking 0 / behavioral 0 / additive 1**；modern correction 由 of_mcp `f9bda8d` 完成，完整 verify
**584 passed / 2 skipped**、security scan **0 findings**。

### 1.5 私有 Contact directory event（EIM-I7 / CHN-X21）

`POST /api/v1/internal/channel-bindings/{binding_id}/identity-events` 只供 binding/generation-scoped
managed worker 使用，不属于公开 `channel-api/v1`，web 无消费方。请求必须同时携 workload bearer、
`X-Channel-Binding-Generation`、`Content-Type: application/json` 与逐字等于 body `event_id` 的
`Idempotency-Key`；body 最大 4 KiB，`event_id` 限 ASCII token `[A-Za-z0-9._:-]{1,255}`。

body 严格 extra-forbid，只有 version 1、四种 Contact V3 `event_type`、event ID/time、repr-hidden
`observed_app_id/observed_tenant_key` 与可选 subject。user event subject 只含最多三种且 kind 唯一的
`open_id/user_id/union_id` 和 `active/inactive/unknown`；scope event 的 subject 必须为 null，不传用户
列表。observed header 只是 proof，不是 authority；body 禁止 MultiRAG tenant/account/link/revision、
Principal、role、scope 或 token。服务端在数据库锁内从 binding 重新取得并复核全部 authority。

成功、duplicate、STALE、NO_LINK 与 durable semantic failure 都返回空 204，并带
`Cache-Control: private, no-store`；response 不返回 identity、revision 或错误上下文。永久 identity/hash
conflict 已由 failed receipt 和 safe log 闭合，ACK 后不得重做；只有未提交的 repository/timeout 或异常
processing receipt 返回 retryable 非 2xx。binding/generation/provider/authority mismatch 统一为不泄漏
的 401/404 边界，解析错误使用固定 detail，不回显原 body/path。

managed composition 必须先从 generation-scoped `execution-capabilities` 取得
`identity_event_receipt=true`，再在 Channel `start()` 前安装 runtime-checkable handler；只有此时 Feishu
SDK 才注册四个 Contact processor。旧响应缺字段、404/超时与 demo/legacy 都不注册。本契约是 private additive，不 bump
`channel-api/v1`。代码落地不等于飞书后台已订阅，也不等于 API/worker 已重启、staging/live 或生产
rollout；这些仍需独立发布门禁。

### 1.6 进程内 durable identity reconciliation（EIM-I8 / CHN-X22）

本节不新增 public/private Channel endpoint、request/response body、capability 或 SSE wire，也不 bump
`channel-api/v1`。它只冻结默认关闭的 API lifespan composition：reconciler 从本地 linked/alias、active
identity、active User、合法 active UserTenant 与近期活跃窗口产生候选；禁止 provider 全员枚举，也
不得用 reconciliation 刷新 `last_seen_at`。

每 account 使用 durable checkpoint/keyset/target；同 account checkpoint 与 target 全部加锁后才读取
DB clock，provider I/O 必须在事务外。目录 probe 复用进程唯一共享 provider registry，但使用独立
uncached 路径和每 account 1/s 限速；全链 probe 受 `min(lease remaining, configured lease)-safety
margin` 限制（默认 `60-5=55s`），不得复用交互 TTL cache 或复制 provider cache。`NOT_FOUND` 确认
只使用锁后 DB clock；pending 到期重验 active window。Tenant 禁用在 claim/apply 两段都清理
cycle/lease 并拒绝 canonical 写入。状态收敛固定为：

- `NOT_FOUND`：跨确认窗口连续两次才允许收紧 canonical；
- `NOT_IN_SCOPE`：不收紧 canonical；
- `UNAVAILABLE`：只退避；
- 只有 clean full-cycle 才恢复 account health；连续收紧达到阈值会打开 circuit breaker。

当前没有 public admin route。repository/admin snapshot 只暴露状态与 repr-hidden 的 stable opaque
`account_ref`：它是 domain-separated SHA-256 对 tenant ID 与随机 provider account ID 的组合取
128-bit 截断，仅供诊断关联，不是 authority。snapshot 不返回 raw checkpoint/account ID、provider
tenant/natural key 或 employee ID。关闭功能时 HTTP/lifespan composition 不应构造 DB/provider；当前
没有配置启用、重启、真实目录 live 或 rollout。CHN-X22 的本地代码可标 `✅`，但风险感知 local fast
path、公开管理员面与 rollout deferred，所以 EIM-I8 继续 `🔵`。

---

### WhatsApp 扫码配对（CHN-P19）

仅在 `provider=whatsapp`、`pairing=qr`、`form.version=1` 且 `form.fields=[]` 时提供扫码流程。
创建时省略 `config` 或发送空对象，沿用现有绑定、编辑与启停接口。服务端按租户、渠道、绑定和绑定代次确定网关会话。
不得填写账号、网关地址或凭据。`secret.configured=false`、`secret.version=null` 是正常值，不调用凭据自检。
启用前须配置服务端网关密钥。私聊默认开启，群聊仍需显式放开绑定的 `private_chat_only` 限制。

用户主动查看配对时，请求路径中的 `id` 取渠道 ID，两个必填查询参数取当前 `binding.id` 和
`binding.generation`。服务端在网关读操作前后复核渠道归属、绑定启用、代次、目标权限和发布版本。
`runtime` 在扫码与重连期间可为 `starting`，过期心跳或代次不一致时不下发码。

| 成功信封中的 data 字段 | 语义 |
|---|---|
| `binding_id`、`generation` | 本次授权的绑定与代次，页面切换后丢弃旧响应 |
| `status` | `waiting`、`connecting`、`qr`、`connected`、`disconnected`、`expired`、`error` |
| `qr_data_url`、`expires_at` | 仅 `qr` 时为 PNG data URL 和 Unix 到期秒数，最长 60 秒，其余状态均为 null |

配对响应设置 `Cache-Control: private, no-store`。客户端仅在配对窗口中轮询。到期、关窗、出错、切换绑定或失权即清除图片。
同一代次掉线可重连，登出后重新取码。停用再启用或更换目标会产生新代次，需要重新扫码。
二维码不进入列表、详情、通用运行态、持久化存储或日志。浏览器不直连网关。

跨租户返回 `109 CHANNEL_NOT_ACCESSIBLE`，非 WhatsApp、已停用或绑定不匹配返回
`101 INVALID_CHANNEL_CONFIGURATION`。目标不可访问或版本过期沿用目标校验错误。
启用时缺少服务端密钥或配对时网关不可用返回 `105 CHANNEL_PAIRING_UNAVAILABLE`，用户无需填写密钥。

---

## 2. 写请求形状

### 2.1 创建（`POST /chat-channels`）

断言见 `channel.test.ts:53-66`、`:191-220`。

```jsonc
{
  "name": "Leadership demo",          // 已 trim
  "channel": "feishu",                // 仅 create 带；update 不带
  "config": {
    "credential": { "app_id": "cli_xxx", "app_secret": "new-secret" },
    "domain": "feishu",
    "allowed_open_ids": ["ou_1", "ou_2"]
  },
  "binding": {
    "target_type": "multirag.canvas_agent",
    "target_id": "agent_1",
    "target_revision_id": "revision_1",  // canvas 必填；dialog 必须为 null
    "policy": { "private_chat_only": true },
    "enabled": false                     // 创建时恒为 false
  },
  "status": 0                            // 创建时恒为 0
}
```

**创建后 binding 恒为停用**：`createRequest?.status === 0` 且 `binding.enabled === false`
（`:216-217`）。启用是独立的一次 `POST /{id}/enable`。

### 2.2 更新（`PATCH /chat-channels/{id}`）

同形，但**不带 `channel`**（`:40` 断言 `'channel' in payload.connection === false`），
且 `binding.enabled` 透传当前值。
创建请求的顶层 `status` 可省略，显式提供时仅接受 `0`。PATCH 仅从绑定配置更新绑定，
并拒绝顶层 `status`。单独开启或停用渠道时，调用 `POST /{id}/enable` 或 `POST /{id}/disable`。
启用需要有效的执行目标与完整的凭据，连接自检继续由 `POST /{id}/verify` 单独提供。


### 2.3 凭据写入语义（**铁律，不可回退**）

| 规则 | 断言 |
|---|---|
| secret 字段的表单默认值恒为空串 | `:123` `defaults.secrets.app_secret === ''` |
| **空 secret 必须整个从 payload 里剔除**，不能发空值——空 = 保持服务端现有密钥 | `:44-46` 三条 |
| 凭据只出现在 `config.credential` 下，**绝不出现顶层 `secret`/`app_secret`** | `:44-45`、`:65` |
| 服务端读响应绝不回显密文或明文，只给 `{configured, version}` | `:105-124` 用一个含 `must-not-reach-form` 的伪响应固化了这条 |

`allowed_open_ids` 的解析规则：按 `/[\n,]/` 切分 → trim → 去空 → **去重**。
断言 `:26`+`:47`：`'ou_1\nou_2, ou_1'` → `['ou_1', 'ou_2']`。

---

## 3. 运行时状态词表（服务端唯一真源）

**前端不得扩充本表。** 服务端定义在 `api/channel_runtime/schemas.py:44`：

```python
RuntimeState = Literal["waiting", "starting", "connected", "stopping", "stopped", "error"]
```

| 值 | 含义 | 备注 |
|---|---|---|
| `waiting` | 期望启用但 worker 还没起来 | ⚠️ **与「supervisor 根本没在跑」不可区分**——见 §7 |
| `starting` | worker 正在建立连接 | |
| `connected` | 连接已建立 | 唯一的「健康」状态 |
| `stopping` | 正在优雅停止 | |
| `stopped` | 已停止 | |
| `error` | 运行错误，看 `last_error_code` | **不一定来自 worker**：绑定启用且 Canvas 版本已过期时，由控制面读路径合成，见下方 |

**`error` 有两个来源，前端不必区分**（CHN-O1）。一个是 worker 上报的；另一个是控制面
在读路径上合成的：绑定已启用、但它锁定的 Canvas 版本不再是最新发布版时，`state` 报
`error`、`last_error_code` 报 `TARGET_REVISION_UNAVAILABLE`，**无视新鲜心跳**——执行层
对每一条消息都用同一个错误码拒绝，而 runner 本身确实活着、代次也对得上，新鲜心跳恰恰
是让这个故障隐形的东西。两条边界：runner 字段保留（进程是真的在跑）；绑定**未启用**时
不合成，`stopped` 才是真话。这个合成对私有运行时契约零影响（不动 `RuntimeReport`），
`GET /{id}/runtime` 与列表内嵌的 `runtime` 块**必须给出同一个答案**。

前端镜像在 `web:src/api/channel.ts` 的 `RUNTIME_STATES`，类型带 `(string & {})`
以便未知的新值仍能原样渲染而不是崩掉。`isRuntimeHealthy` 只认 `connected`。

历史：前端曾自建一份 12 条的词表，其中 `pending` / `running` / `healthy` / `online` /
`disabled` / `failed` 六个服务端永远不会返回，`isRuntimeHealthy` 列的 4 个值里 3 个
永不可达（结果碰巧正确，靠的是运气）。CHN-U3 已收敛，并在
`src/api/__tests__/channel.test.ts` 里加了断言把词表钉死。

---

## 4. 错误信封

管理 API 统一返回 `{retcode, retmsg, data}`。前端 `src/api/client.ts:243-249` 把
`data.retcode` 塞进 `APIError.code`、`data.retmsg` 塞进 `.message`、`data.data` 塞进 `.details`。

### 4.1 控制面错误码（`ChannelControlError.error_code`）

失败信封的 `data` 就是 `{"error_code": "..."}`（CHN-U1 起），前端 `APIError.details`
直接是它。前端映射在 `web:src/api/channel.ts` 的 `CHANNEL_ERROR_CODES` +
`channelErrorMessageKey`，文案在 `channel.errorCodes.*`（CHN-U2 起）。

| error_code | retcode | 出处 / 语义 | 管理员该做什么 |
|---|---|---|---|
| `CHANNEL_NOT_ACCESSIBLE` | 109 AUTHENTICATION_ERROR | `ChannelAccessDenied`：渠道不属于你 | 换账号，或联系渠道所有者 |
| `CHANNEL_TARGET_NOT_ACCESSIBLE` | 101 ARGUMENT_ERROR | `ChannelTargetNotAccessible`（CHN-S5）：看得见该目标，但无权把它发布到外部渠道 | 联系目标所属团队的管理员 |
| `INVALID_CHANNEL_CONFIGURATION` | 101 ARGUMENT_ERROR | `InvalidChannelConfiguration`：缺凭据、无绑定、版本过期、目标不可用、同账号已有启用渠道 | 按 `retmsg` 补齐配置 |
| `CHANNEL_SECRET_STORE_UNAVAILABLE` | 105 CONNECTION_ERROR | `ChannelCredentialUnavailable`：密钥库不可用 | **联系运维**，不是管理员能修的 |
| `CHANNEL_CREDENTIAL_REJECTED` | 101 ARGUMENT_ERROR | `ChannelVerificationRejected`（CHN-O6）：provider 明确说这份凭据不对 | 重填凭据 |
| `CHANNEL_CREDENTIAL_INCOMPLETE` | 101 ARGUMENT_ERROR | 同上，但缺的是字段本身（自检在发请求前就拦下了） | 补齐缺的字段 |
| `CHANNEL_VERIFICATION_UNAVAILABLE` | 105 CONNECTION_ERROR | `ChannelVerificationInconclusive`（CHN-O6）：**没查成**，不是凭据错了 | 稍后重试；持续如此联系运维查出网 |
| `CHANNEL_VERIFICATION_NOT_SUPPORTED` | 101 ARGUMENT_ERROR | 该 provider 没有自检探针 | 不是错误；照常保存并看运行状态 |
| `CHANNEL_VERIFICATION_THROTTLED` | 107 RESOURCE_EXHAUSTED | 距上次自检不足冷却时间 | 等几秒再点 |
| `CHANNEL_OPERATION_FAILED` | 100 EXCEPTION_ERROR | `_respond` 的兜底分支 | 联系运维并提供操作时间 |

兜底分支**也有码**，否则最可能到达管理员的那类失败反而是唯一没有可映射文案的。
新增码时两侧都要加：服务端的 `ChannelControlError` 子类，以及前端的
`CHANNEL_ERROR_CODES` 数组 + 两份 locale——前端对不认识的码回落到通用文案，
所以漏了不会崩，只会静默退化。

### 4.2 运行时错误码（`last_error_code`）

由 worker 上报，受 `api/channels/runtime_client.py:16` 的 `^[A-Z0-9_]{1,64}$` 白名单约束，
因此**可安全外显**。**这份表不要手抄**——用下面这条命令重新枚举，新增码必须同步回本表：

```bash
grep -rhoE '(ChannelWorkerError|_request_stop|error_code=)\("?[A-Z][A-Z0-9_]{2,63}"?' \
  api/channels/ --include=*.py | grep -oE '[A-Z][A-Z0-9_]{2,63}' | sort -u
```

2026-08-05 实测结果（12 个）：

| error_code | 真实含义 | 处置方向 |
|---|---|---|
| `LEADER_LEASE_HELD` | 另一个 worker 已持有租约 | 通常是重复部署；⚠️ 也可能是跨租户抢占（CHN-S3 修） |
| `LEADER_LEASE_LOST` | 运行中丢失租约 | 同上 |
| `CHANNEL_TRANSPORT_STOPPED` | provider 长连接断开 | 多半是凭据被轮换或应用被停用。CHN-O4 已从 `FEISHU_WS_STOPPED` 改名——发出它的 `_monitor_channel` 监视的是 `Channel` 协议，与具体传输无关，旧名字在第一个非飞书 provider 上就是错的 |
| `FEISHU_CHANNEL_DISABLED` | 飞书侧应用被停用 | 去开放平台查应用状态 |
| `CHANNEL_NOT_SUPPORTED` | provider 名未注册 | 配置错误或版本不匹配 |
| `CHANNEL_RUNTIME_CONFIG_INVALID` | 私有 runtime 配置解析失败 | ⚠️ **多半是 tolerate/emit 顺序被违反**，见 [CHN-ADR-06](DECISIONS.md#chn-adr-06--私有-runtime-契约的每次变更都拆成-tolerate--emit-两个-pr) |
| `CHANNEL_RUNTIME_BINDING_INVALID` | binding 解析失败 | 同上 |
| `CHANNEL_RUNTIME_CONTROL_NOT_CONFIGURED` | 缺 internal token / runtime base URL | 运维补环境变量 |
| `CHANNEL_DEMO_MODE_UNSUPPORTED` | demo 模式不支持该操作 | — |
| `MANAGED_WORKER_FAILURE` | managed worker 通用失败 | 看服务端日志 |
| `REDIS_ADDRESS_INVALID` | Redis 地址配置错误 | 运维 |
| `REDIS_PREFLIGHT_FAILED` | Redis 预检失败 | 运维；Redis 不可用时 channel fail closed |

⚠️ 前端仍原样渲染这个大写码（`t('channel.runtime.errorCode', {code})`），没有 i18n 映射。
与 §4.1 的控制面错误码不同，这批还没做——把它们映射成「这是什么意思 + 你该做什么」
是一次性成本，收益是把「联系研发」变成「自己能修」。归 CHN-O 阶段。

---

## 5. FieldSpec 渲染契约（CHN-P2 起已下发）

服务端展平后的有序字段列表，前端**直接按序渲染，不做二次编译**。
JSON Schema（`config_schema`）仅用于服务端请求校验与 OpenAPI，**不下发给前端渲染**。
决策依据见 [CHN-ADR-03](DECISIONS.md#chn-adr-03--服务端展平-fieldspec前端不编译-json-schema)。

`GET /chat-channels/providers` 的每个 manifest 现在带 `form`：

```jsonc
{
  "provider": "feishu",
  "display_name": "Feishu / Lark",
  "capabilities": {
    "private_chat": true,
    "group_chat": false,
    "text": true,
    "files": false,
    "images": false,
    "streaming_cards": true,
    "progressive_reply": true,
    "interactive_actions": true,
    "cancel_control": true,
    "feedback_control": true,
    "threaded_reply": true
  },
  "form": {
    "version": 1,
    "fields": [
      { "path": "credential.app_id",     "kind": "text",        "label": "App ID",
        "i18n_key": "channel.fields.app_id", "required": true, "secret": false,
        "placeholder": "cli_xxxxxxxxxxxxxxxx" },
      { "path": "credential.app_secret", "kind": "password",    "label": "App Secret",
        "i18n_key": "channel.fields.app_secret", "required": true, "secret": true },
      { "path": "domain", "submit_path": "credential.domain", "kind": "select",      "label": "Domain",
        "required": true, "default": "feishu",
        "options": [ { "value": "feishu", "label": "Feishu (mainland)" },
                     { "value": "lark",   "label": "Lark (international)" } ] },
      { "path": "allowed_open_ids",      "kind": "string_list", "label": "Allowed open IDs",
        "max_items": 1000 }
    ]
  },
  "config_schema": { /* pydantic 生成，只服务校验与 OpenAPI */ }
}
```

规则：

1. **`kind` 是开放联合**。前端遇到不认识的 kind 必须渲染为 disabled 字段并显示 label，
   **不得抛错**——这是老前端在服务端加入新控件类型时优雅降级的唯一保障，也是推迟
   交互式配对（CHN-P12）的全部留缝成本。
2. **`required` 只在 form 里**。`config_schema` 的 `required` 数组是空的，而且会一直空：
   provider 的每个字段都带默认值，PATCH 才能是 merge 语义。前端曾为此硬编码一份
   required 集合，而且编码错了——schema 说全都可选。两处各自为真，就是这个设计。
3. **`secret: true` 的字段留空 = 保持不变**，不是清空。服务端永不回显密钥，所以
   「空」与「未改」在线格上不可区分，只能这么定义。
4. **前端按 `fields` 顺序渲染**，不排序、不解析 `$ref`、不求值任何 JSON Schema 关键字。
5. **提交时按 `submit_path` 或默认的 `path` 重组 config**。飞书读取公开 `domain`，同时接受嵌套的 `credential.domain`。新建默认值为 `feishu`。
6. **`form.version` 只在破坏性变更时 bump**（CHN-X2 定死）。加字段、加 kind、加 option
   **不 bump**——未知 kind 已经渲染成 disabled、未知键本来就被忽略，加法零协调成本。
   bump 的含义是反过来的那半边：**不认识这个版本的客户端必须拒绝渲染，不许猜**。
   前端 `SUPPORTED_FORM_VERSION` 就是这条的执行者，把这种 manifest 丢进与「缺 form」
   同一条降级路径（横幅 + 禁用新建，列表/启停/删除照常）。所以 bump 一次 = 一次强制的
   跨仓部署顺序，别为了「更规范」而 bump。

7. **条件字段使用 `form.version=2`**。`visible_when` 把控制字段的点号路径映射到字符串，所有条件相等时才展示、校验和提交该字段。未存连接方式的旧企业微信绑定按 `webhook` 渲染。同一模式的空密钥保持原值，切换模式时仅保留新模式的凭证。

服务端有四条一致性测试把 `form` 与 `config_model` 绑在一起
（`tests/unit/test_channel_provider_spec.py`）：每个 `path` 必须是模型真实接受的字段、
`secret=true` 的集合必须与 `secret_paths` 完全相同、select 必须有 options 且 default
在其中、path 不得重复。两份派生物因此不会漂移到互相矛盾。

**前端已消费**（CHN-P5/P6/P7 已落地，web `c294088` / `a09a09c`）：按 `form.fields`
渲染，客户端兜底 manifest 与飞书编译分支已删除，`listProviders` 丢弃缺 `form` 或
`form.version` 过高的 manifest，返回类型收窄为 `RenderableProviderManifest`。

---

## 6. v1 里编码了「错误行为」的三条断言（A 已解决，B/C 未解决）

按 CHN-X1 的任务要求逐条标出。修这些条目时，**这些断言的语义要跟着改，不是绕过它们**。

**A. `channel.test.ts:68` — `'…flattened for the Feishu form only'`**
测试名本身就把飞书特例固化成了期望。它断言 `getProviderFields` 能从嵌套 `$ref` 里挖出
`app_secret` 并判定为 `secret`——但那条 `$ref` 解析路径**只在 `provider === 'feishu'` 分支里
被调用**。第二个 provider 走另一条分支，拿到的是根级 `{credential: {$ref}}`，
会渲染出一个明文输入框。

**已解决（CHN-P7）**：这条断言连同 `getProviderFields` 一起删除。它值钱的那半边语义——服务端发来的密钥不得进入表单——由 `the form seeded from a stored channel never carries a secret` 继承（同一份 fixture，同一个 `must-not-reach-form` 哨兵值，但按服务端 `form.fields` 渲染，不再提飞书）；半态那半边由 `listProviders drops a manifest this client cannot render` 守住。

**B. `channel.test.ts:219` 与 `:252` — `assert.equal(putCalled, false)`**
把「绑定修改必须塞进 PATCH」固化成了契约。`PUT /{id}/binding` 这条为「只改绑定、不碰连接
配置」而存在的路由因此完全没有入口，改一次绑定要连带重发整个 `config`（含空的 `credential`）。
→ 将来接线 `putBinding` 时会先撞上这两条假失败。

**C. `channel.test.ts:251` — `updateRequest?.binding?.enabled === true`**
这个 `true` 来自 `baseInput.bindingEnabled`，而生产代码里它取自一个 staleTime 5 分钟的缓存。
断言本身没错，但它固化的是一个**无并发保护**的写路径：A 只改个渠道名保存，会把 B 刚停用的
渠道静默重新启用。→ CHN-U6 改成提交前 refetch 后，这条断言的取值来源要跟着改。

---

## 7. 已知的契约空白（v1 没有、但管理员需要）

| 空白 | 后果 | 归属 |
|---|---|---|
| supervisor 存活性没有任何信号 | supervisor 没跑时 `_serialize_runtime` 返回 `waiting`/`null`/`null`，**与「正在拉起」逐字节相同**。而 `docker/docker-compose.yml` 里压根没有 supervisor 服务——按默认方式部署，channel 功能 100% 不工作且 UI 一个字不说 | CHN-O5（先补 compose，这是主因）；存活信号的缝是 `ChannelRuntimeResponse` 上一个可空字段，随时可加 |
| `revision_stale` 只是提示，不是故障态 | 绑定的 Agent 发布新版本后，`executors.py:40-58` 会让**每条**消息失败，而管理页仍显示 `connected` / `last_error_code=null` | CHN-O1 |
| ~~保存前无法验证凭据~~ | 已由 `POST /{id}/verify` 填上（后端已上线、前端未接，见 §1）。**残留的空白**：只能检查**已保存**的渠道，创建表单里「填完就想试」仍然没有——那需要一个接收明文凭据的入口，收益不抵新增的泄漏面 | CHN-O6 ✅ |
| 无 binding 级指标 | 「机器人在线但不回消息」无法定位 | CHN-O9 |
| 无凭据变更审计 | 「谁在什么时候把这个渠道关了」答不出来 | CHN-O8 |

---

## 变更日志

| 日期 | 版本 | 变更 | 提交 |
|---|---|---|---|
| 2026-12-01 | v1 | CHN-X25：公开配置 PATCH 拒绝顶层 `status`，创建兼容 Web 的显式 `0`。当前 Web 创建、编辑和启停载荷均符合这一形状。直接调用方从顶层状态写入切到专用启停端点。 | 本次提交（未部署） |
| 2026-08-25 | v1（private interaction result opt-in 扩展，不 bump public wire） | EIM-L4 / CHN-X24：completed opt-in envelope producer 从严格四键 v1 升为严格六键 v2，新增有界 title 和最多 8 个唯一 label/value 字段；Host 保留精确 v1 只读兼容，畸形/额外/raw 结果仍 generic。飞书 v2 结果用无控件 Card JSON 2.0 绿色字段卡整卡替换。of_mcp 同批提供显式、write-disabled 的 Ecology contract simulator，仅供本地真实 P3/U14/U15 飞书纵切，不是 authority 或 rollout。源码门禁 of_mcp **607 passed / 2 skipped**；MR focused **109 passed**、verify **2846 passed**、MCP compatibility **22/22**；live 证据待重新发布后补记 | 本次双仓提交（未部署） |
| 2026-08-24 | v1（仅进程内 composition，不 bump） | 完成 EIM-I8 / CHN-X22 default-disabled durable reconciliation slice，并以 `4a266c46` 收口恢复与节流：本地 linked/active/近期活跃候选、durable account checkpoint/target、锁后 DB clock、事务外 uncached probe；前台 credential 仍只接受 HEALTHY，reconciliation 专用 seam 仅允许 HEALTHY/DEGRADED；claim 在 provider I/O 前写入 DB-clock per-account probe reservation（默认 1s），跨副本不会只依赖进程内 limiter。二次 `NOT_FOUND`、退避、health/circuit 均只单调推进。admin snapshot 的 repr-hidden stable opaque `account_ref` 是 domain-separated SHA-256 对 tenant ID + 随机 provider account ID 取 128-bit 截断的诊断引用，不是 authority，且不返回 raw checkpoint/account ID、provider tenant/natural key/employee ID。无 Channel public/private wire 或 capability 变化，无 public admin route/rollout；CHN-X22 本地代码 `✅`，EIM-I8 因 fast path/admin/rollout deferred 仍 `🔵`。洁净树 `make verify` **2817 passed**；现有服务 integration **226 passed / 1 个既有 MinIO `SignatureDoesNotMatch`**，隔离匹配凭据 MinIO 全量 **227 passed**；MCP compatibility **22/22**；I8 初始安全 diff scan 覆盖 **15/15** production/migration surfaces、**0 findings**，恢复节流 follow-up 独立终审无 P0/P1；`uv lock --check`、diff-check 全绿 | MultiRAG `d02261a6` + `4a266c46`（未部署） |
| 2026-08-24 | v1（private interaction 行为兼容，不 bump） | EIM-L2 / CHN-X20 modern correction：MCP `2026-07-28` 的首次 `end<=start` 从 initial request id/state 切换到独立 correction id/state；连续无效可重复返回该 correction form，Host 每个持久化 revision 使用 fresh one-time response nonce；legacy 仍 terminal failed。未改变 callback/ACK/delivery wire、七字段/p2p/preview-only 边界，invalid 路径 OA 零调用。of_mcp `f9bda8d` verify **584 passed / 2 skipped**、security scan **0 findings** | of_mcp `f9bda8d`（未部署） |
| 2026-08-05 | v1 | 建立。从 `channel.test.ts` 的 11 条断言反推出现状契约；标出 3 处编码了错误行为的断言（§6）与 5 处契约空白（§7）；运行时错误码表由实测 grep 枚举（12 个），命令写在 §4.2 供重跑 | cdc09928 |
| 2026-08-05 | v1（加法，不 bump） | 失败信封的 `data` 由 `False` 改为 `{"error_code": "..."}`（CHN-U1）；新增 `CHANNEL_TARGET_NOT_ACCESSIBLE`（CHN-S5）与兜底码 `CHANNEL_OPERATION_FAILED`。**向后兼容**：老前端只在成功路径读 `data`，失败路径读的是 `retcode`/`retmsg`，两者未变。按本文件头部的语义化规则，加法只记日志不 bump——这条规则本身是这次实测出来的，原先写的「契约变更就 bump」会让版本断言天天误报 | 86e76adc |
| 2026-08-05 | v1（消费侧，线格未变） | 前端接上了 §4.1 的错误码与 §3 的状态词表（CHN-U2/U3）。契约本身没变，只是两侧终于一致：§3 与 §4.1 里那批「前端还没消费 / 前端自建 12 条词表」的 ⚠️ 已按本文件规则清理，§4.2 的运行时错误码**仍未**做映射，与 §4.1 区分开并归入 CHN-O | web a2c98c0 |
| 2026-08-05 | v1（加法，不 bump） | manifest 新增 `form`（CHN-P2），§5 从「尚未存在」改写为实际下发的形状并给出完整 payload 示例。**向后兼容**：老前端忽略未知键；`config_schema` 一个字节没动，仍由 pydantic 生成、仍只服务校验与 OpenAPI。四条一致性测试把 `form` 与 `config_model` 绑住，防止两份派生物漂移 | 819e7ec2 |
| 2026-08-05 | v1（加法，不 bump） | `state="error"` 增加一个合成来源、`last_error_code` 增加一个取值 `TARGET_REVISION_UNAVAILABLE`（CHN-O1），§3 已写明。**向后兼容**：`error` 与 `last_error_code` 都是既有字段，老前端原样渲染即可；复用执行层已有的错误码而不是新造 `TARGET_REVISION_STALE`，是为了让面板和日志能 grep 同一个串。web 侧同批把 sheet 的 runtime 横幅补上原因行（卡片早就有） | 本次提交 + web `a752f3e` |
| 2026-08-05 | v1（规则澄清，不 bump） | 定死 `form.version` 的 bump 语义（§5 规则 6）：加法不 bump，破坏性才 bump，且 bump 的含义是「老客户端必须拒绝渲染」而非「尽力而为」（CHN-X2）。服务端 `ProviderForm.version` 原来的注释自相矛盾——一句说「只在客户端必须反应时 bump」，下一句说「未知的更高版本仍应渲染」，两条不能同时成立，已改写。前端落地 `CHANNEL_API_VERSION` 与 `SUPPORTED_FORM_VERSION` 两个常量并加断言，`listProviders` 按后者过滤 | 本次提交 + web `9873e25` |
| 2026-08-06 | v1（加法，不 bump） | 运行时错误码 `FEISHU_WS_STOPPED` → `CHANNEL_TRANSPORT_STOPPED`（CHN-O4），§4.2 已改。**不算破坏性**：`last_error_code` 一直是自由字符串（`str | None`，无 Literal），前端本来就原样渲染未映射的大写码，两侧都不需要协调 | 本次提交 |
| 2026-08-06 | v1（加法，不 bump） | `GET /chat-channels/providers` 现在返回**两个** manifest（`dingtalk`、`feishu`，按注册表顺序）。**这是本程序的核心验收，不是普通加法**：钉钉的 spec / transport / 注册全在后端，`git diff --stat` 里零个 `web/` 路径，前端不重新部署即可渲染并保存。四个字段用的都是既有 kind，所以 `form.version` 保持 1 | 本次提交 |
| 2026-08-06 | v1（加法，不 bump） | manifest 新增 `description` 与 `description_i18n_key`（CHN-P13），供客户端列出「还没接入的 provider」。**向后兼容**：两个字段都可选，老前端忽略；老后端不发时新前端渲染没有副标题的卡片，而不是渲染不出来 | `3a82e5f6` |
| 2026-08-06 | v1（加法，不 bump） | 新增 `POST /chat-channels/{id}/verify`（CHN-O6）与五个错误码（§4.1）。**向后兼容**：新端点，老前端不调用即可；错误码只出现在这条新路径上，其它端点的信封一个字节没动。§7 那条「保存前无法验证凭据」的空白随之收窄——**只**收窄到「已保存的渠道」，创建表单里的即时试连仍然不做，理由写在 §1 与 §7 | 本次提交 |
| 2026-08-06 | v1（消费侧，线格未变） | 前端接上了 `POST /{id}/verify`（CHN-O13）：五个错误码进 `CHANNEL_ERROR_CODES` + 两份 locale，编辑抽屉页脚出现「测试连接」。§1 的「尚未接入」随之改成 `channelAPI.verify`。契约本身一个字节没动。前端多了一个纯函数 `channelVerifyFailure`，把 `CHANNEL_CREDENTIAL_REJECTED` 与 `CHANNEL_VERIFICATION_UNAVAILABLE` 分成两种结局并由测试钉住——§1 里「必须分开渲染」那条从此有断言撑着，不只是一句叮嘱 | web `ea0e5af` |
| 2026-08-10 | v1（公开 manifest 加法 + 私有端点加法，不 bump） | Provider capabilities 增加渐进式、交互、取消、反馈与 threading 声明；新增 generation-scoped `execution-capabilities` 私有 preflight。旧前端忽略 manifest 新键；旧 API 时新 worker 降级为 buffered/无操作，不修改 `RuntimeBindingConfig` 或 execution SSE wire（EIM-U11 / CHN-X13） | 本次提交 |
| 2026-08-13 | v1（仅 private command tolerate，不 bump） | `ChannelActor` 可选接受有界、extra-forbid 的 `ExternalIdentityAssertion`（EIM-C1 / CHN-X5）；legacy 三字段仍必填且旧 dump 不新增 null。隔离等价完整 `make verify` 与 C1 定向全绿；CHN-O15 恢复后，新 API smoke 及 C1 前 producer 等价 legacy-shape 飞书活体均通过。worker 是恢复后新进程，不宣称旧 PID 跨版本；生产 emitter 在 C1 零 diff。活体仍未 emit identity，resolver 未 consume，公开 Channel API 与 web 契约零变化 | `536a1ea5` |
| 2026-08-13 | v1（仅 private command emit，不 bump） | 飞书 worker 以 transport-neutral、冻结且 repr 脱敏的 DTO emit header tenant + open ID + 所有存在的 user/union ID；可选 sender tenant/app 本地核对，app 不进入 assertion。Bridge/regenerate/runtime client 透传，legacy 三字段和 identity 缺失线格不变（EIM-C2 / CHN-X6）。重启后的真实飞书消息出现安全结构日志并由 private API HTTP 200 完成；resolver 未 consume、Principal 为空、identity sidecar 零写入，公开 Channel API 与 web 契约零变化 | `896c582d` |
| 2026-08-13 | v1（仅 private command consume，不 bump） | C3/X7 只在成功 claim 后经 authority、I3/I4/I6 与 P1 提升 Principal，并以 owner-aware session/target 隔离 linked 用户；NO_LINK 与 legacy subject 兼容仍保留，公开 Channel API/web 线格不变。`0ded51ff` 自动门禁全绿；加载 `2b0482c7` 的新 API smoke 六组件全绿，双 account live 的 alias/canonical identity/membership/BindingEvent、Canvas/Dialog Principal owner 与 Redis tombstone 均通过脱敏计数核验。P2 全链传播、MCP token 与 C4 legacy remove 均不属于本步 | `0ded51ff` + live `2b0482c7` |
| 2026-08-13 | v1（仅定义 private run-context 传播，不 bump） | 为 EIM-P2 增加 CHN-X18 记账：定义 LINKED full Principal 从 Channel Execution 到 Dialog/Canvas Graph、Agent/RAG/Memory/Canvas workflow/MCP call context seam 的进程内传播边界，禁止静默匿名与 DSL 覆盖，保留 NO_LINK legacy；不签 token、不取 credential、不发 bearer，也不改变公开或 private wire。当前仅冻结契约与零上下文交接，运行时代码仍未实现 | 本次提交 |
| 2026-08-13 | v1（仅实现 private run-context 传播，不 bump） | EIM-P2 / CHN-X18 已把 C3 full Principal 经 frozen `RunContext` 显式送入 Dialog/Canvas Graph、Agent/RAG/Memory/Canvas component workflow 与 MCP instance-local call context；LINKED 的 user key 只取可信 Principal，Memory 同时校验 tenant，NO_LINK 保留 legacy。未改 public/private wire、DSL、MCP header/arguments 或 token 体系 | 本次提交 |
| 2026-08-24 | v1（private terminal 行为兼容，不 bump） | 完成 EIM-L2 / CHN-X20：p2p-only 七字段低敏请假 form 接受后只做当前主体 OA preview，`doCreateRequest` 调用数为 0；新增 strict opt-in completed terminal envelope（direct 或 single-key FastMCP wrapper），message 单行/trimmed/printable/≤240，其余 generic。未改 private endpoint/body/ACK/state wire；H5/URL、群聊、reason/身份/PM/CC/remark、敏感写和生产 rollout deferred。双仓完整门禁与安全复核全绿，代码/契约 `✅`、未部署 | 本次双仓提交 |
| 2026-08-24 | v1（private callback 行为兼容，不 bump） | 实机确认 CardKit `date_picker` 回传带 RFC 822 风格 offset；date-only mapping 严格归一为 `YYYY-MM-DD`。RESPONSE_INVALID 现在拒绝当前 durable receipt 并重新投递 fresh-nonce form，坏密文/映射仍 terminal；private wire 字段与状态码集合未变。单机临时真实飞书/P3/of_mcp E2E 已完成，不表示生产 rollout | `41675183` 后续工作树修复 + 本机 live |
| 2026-08-24 | v1（private additive，不 bump） | 新增 EIM-I7 / CHN-X21 generation-scoped Contact directory event endpoint。body 只含 bounded event/header proof/identifier/status，不携 MultiRAG authority；worker 用相同 ASCII event ID 发送 `Idempotency-Key`。服务端重锁 DB authority，以 atomic receipt + identity/account CAS 单事务实现 duplicate/stale/terminal poison ACK；account revision 是跨进程 cache fence，invalidate 仅加速。当前 API 在既有 preflight 加法广告 `identity_event_receipt=true`；旧响应缺字段或 preflight 失败默认 false，只有 advertised managed Feishu 安装 handler 并订阅，demo/legacy 不订阅；合法 NO_LINK 为 204 零写。公开 Channel API、execution SSE 与已有 private command 均未改变；未改配置、未后台订阅或 rollout | 本次提交（未 rollout） |
| 2026-08-23 | v1（private additive，不 bump） | 定义 EIM-U15 / CHN-X15 的 generation-scoped delivery claim/ACK 与 durable callback receipt：只有 PostgreSQL receipt 提交后才快速 ACK，Principal 解析、当前 revision claim 与 U14 MCP 恢复全部异步；CardKit 只消费安全 native-form/terminal projection，H5/URL 和敏感写后置。当前是 app-bound WebSocket + tenant/app/operator/message lineage，不把 webhook signature 写成已实现 | `41675183`（状态 `✅`） |
| 2026-08-25 | v1（private capability additive，不 bump） | CHN-U18 在既有 generation-scoped preflight 增加 `interaction_delivery=true`。它只证明该 API/worker 版本能消费 U15 durable outbox，不镜像默认关闭且携密钥的 producer 配置；worker 不再读取该配置或要求 payload key。旧 API 缺字段、404/超时/非法响应仍默认 false。发布可恢复为 migration + 新 API disabled → 新 worker 取得 consumer 能力 → API producer enabled，不再存在先产 form、后启 worker 的空窗 | 本次提交 |

| 2026-11-09 | v1（provider/endpoint additive，不 bump） | CHN-P15 注册 Discord、Telegram、LINE、WeCom；管理表单仍为 v1，原私有 DTO 不变。新增 API 统一 callback listener 与派生 workload token 保护的 generation-scoped inbox peek/ack；地址、字段、容量、失败与发布规则见 [managed 文本渠道合同](MANAGED_TEXT_TRANSPORTS.md)。多 secret merge-patch 保留未提交的 secret。真实厂商与生产 rollout 尚未验收 | 本次提交 |
| 2026-12-02 | v1（provider 加法） | CHN-P16 增加 `qqbot` manifest，使用现有 `text`、`password`、`string_list` 控件。App ID 是公开配置，Client Secret 由现有密钥库封存。管理与私有运行时字段沿用现有 v1。操作边界见 [managed 文本渠道合同](MANAGED_TEXT_TRANSPORTS.md)。 | 本次提交 |
| 2026-12-05 | v1（WeCom form v2） | CHN-P17 增加企业微信长连接与条件字段，飞书表单支持域名写入别名。WebSocket 重新订阅期间上报 starting，853000 和被替换事件抑制本代次重启。凭证、停机与回调合同见 [managed 文本渠道](MANAGED_TEXT_TRANSPORTS.md)。 | 本次提交 |
| 2026-12-06 | v1（能力值更新） | CHN-P18 的钉钉 manifest 声明 `capabilities.group_chat=true`。绑定仍默认 `private_chat_only=true`，管理员显式关闭后才处理来自群聊的消息。 |
| 2026-12-12 | v1（加法） | CHN-P19 新增可选 manifest 字段 `pairing`、受权 GET 配对端点及 `CHANNEL_PAIRING_UNAVAILABLE`。 | `42d641b2`、`094da406` |
