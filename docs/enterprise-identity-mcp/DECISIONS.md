# EIM 架构决策记录

本文件只记录已经定案、后续实现不得擅自改变的决策。任务状态见 [ROADMAP](ROADMAP.md)。
确需改变某项决策时，追加新的 ADR 取代旧项，禁止直接改写历史结论。

---

## EIM-ADR-01：一个企业客户映射一个 MultiRAG Tenant

**状态**：Superseded in part by EIM-ADR-23
**日期**：2026-08-07

**失效范围**：下文“同一飞书租户可以映射多个 MultiRAG Tenant”的例外已被
[EIM-ADR-23](#eim-adr-23首期一个飞书企业一个-tenantprovider-account-与-binding-固定单-tenant)
收紧。企业边界必须由服务端决定、消息不得选择 Tenant，以及默认一个企业客户一个 Tenant 的部分
继续有效。

默认模型：一个企业客户对应一个 MultiRAG `Tenant`，员工通过 `UserTenant` 成为该 Tenant 的
成员。飞书租户 `tenant_key` 通过服务端管理的 Channel account/binding 映射到 MultiRAG
`tenant_id`，不能由消息体覆盖。

同一集团确需多业务租户时，可以把一个飞书租户映射到多个 MultiRAG Tenant，但必须由不同
Channel binding、应用或明确的服务端路由策略区分；绝不能让用户消息选择目标 tenant。

---

## EIM-ADR-02：飞书 `user_id` 是 Canonical Provider Subject

**状态**：Accepted

飞书身份键使用：

```text
(provider="feishu", provider_tenant_key=tenant_key, provider_user_id=user_id)
```

`open_id` 只作为 `(tenant_key, app_id, open_id)` 入口别名；`union_id` 只作为同一开发商多应用
关联的辅助索引。不能把裸 `open_id` 设为全局唯一，也不能把它直接当 `platform_user_id`。

如果事件因字段权限没有返回 `user_id`，必须调用通讯录 V3 按 `open_id` 查询；查询失败、用户
不在应用数据范围内或状态不可用时 fail closed，不能降级为“相信 open_id 就是员工”。

---

## EIM-ADR-03：`platform_user_id` 使用现有 `User.id`

**状态**：Accepted

不新建一套与 `User` 平行的平台用户主表。正式 `platform_user_id` 就是现有 `t_ai_users.id`，
外部身份表只负责把 Provider subject 链接到它。

理由：Agent、会话、Memory、租户成员关系和既有 API 已围绕 `User.id` 工作。平行用户表会把
每条数据路径都变成双主体，并制造长期迁移债。

JIT 所需的账户兼容必须通过显式模型演进完成：允许 identity-only 用户没有邮箱/密码，并用
`account_kind`（最终名称以任务实现为准）区分本地登录账户、外部身份账户和已合并账户。
禁止用 `@identity.invalid` 假邮箱长期绕开当前非空约束。

---

## EIM-ADR-04：外部身份和企业业务身份分表

**状态**：Accepted

飞书 `user_id/open_id/union_id` 属于 `ExternalIdentity`；`employee_no/talent_id/workcode` 属于
`EnterpriseSubjectLink`。不能把所有字段塞进 `User`，也不能假设所有企业的
`employee_no == talent_id`。

Provider 负责证明“这是飞书租户里的哪位成员”；EnterpriseSubjectResolver 负责证明“这个成员
在业务系统里的主体是什么”。内置 `FeishuEmployeeNumberResolver`，企业不满足时可替换为
`OAResolver/HRResolver`，接口和核心流程不变。

---

## EIM-ADR-05：不全量复制组织架构

**状态**：Accepted

采用 JIT、事件失效和已链接活跃用户兜底校验。不建立部门、上级、角色和公司权限的完整镜像，
除非未来出现独立、经过评审的业务需求。

缓存的姓名、头像、员工状态只用于显示和身份可用性；不得把飞书部门或职位直接转换为
MultiRAG 管理员、MCP scope 或业务权限。

---

## EIM-ADR-06：身份解析部署在 MultiRAG，of_mcp 不接飞书

**状态**：Accepted

第一阶段 `EnterpriseIdentityService` 与 Provider adapter 部署在 MultiRAG，因为它们解决的是
Channel 用户到平台用户的认证。of_mcp 只消费标准 bearer token 和 Principal。

身份接口必须保持独立，满足条件后可抽成 `identity-broker`，但不提前建立独立进程。

---

## EIM-ADR-07：请求级委托，不使用静态 MCP 用户 Header

**状态**：Accepted

MultiRAG 每次 MCP 请求根据当前 Principal 和目标 resource 获取短期、audience-bound access
token。不得把用户身份写进 MCP Server 的静态 `headers`，不得在 Agent 初始化时建立携带某位
用户身份的长生命周期 MCP session，也不得把身份字段放进提示词让模型转述。

token 最长生命周期初始目标为 5 分钟；具体值由安全配置控制。每个 HTTP 请求都验证 token，
不能依赖 MCP session 或连接状态承载身份。

---

## EIM-ADR-08：MCP Server 是 OAuth Protected Resource

**状态**：Accepted

of_mcp 对外 HTTP 入口按 MCP Authorization 规范实现资源服务器：

- 提供 RFC 9728 Protected Resource Metadata；
- 返回标准 `WWW-Authenticate` challenge；
- 校验 `iss`、`aud/resource`、`exp/nbf`、签名、scope 和必要的 tenant/client claims；
- token 只用于 of_mcp，不原样透传 OA/Jira/ERP；
- 下游系统需要 token 时，由 MCP service 以自己的 client 身份获取独立下游凭据。

第一阶段可以由 MultiRAG 内部 issuer 签发 ES256 JWT；未来企业已有成熟 IdP 时升级到 MCP
Enterprise-Managed Authorization（EMA/ID-JAG）。不能把飞书 `open_id` 包装成伪造的 OIDC
Identity Assertion。

---

## EIM-ADR-09：权限分为三层，任何一层都不能替代其他层

**状态**：Accepted

1. **平台成员资格**：用户是否属于 MultiRAG tenant，由 `UserTenant` 决定。
2. **MCP 能力授权**：该委托是否包含 `medic:submit` 等 scope，由 issuer 和 of_mcp 校验。
3. **业务对象授权**：是否能提交/查询特定工单、工资、合同等，由业务系统或外部 PDP 决定。

飞书应用数据范围只是“应用能读到哪些通讯录成员”，不是上面任何业务授权层。

---

## EIM-ADR-10：Provisioning 是租户策略，不是 Provider 特例

**状态**：Accepted

`preprovisioned/link_only/jit` 是所有企业身份 Provider 共用的策略。原力首期使用 `jit`；通用产品
默认使用 `link_only`。JIT 自动创建的租户成员角色固定为 `NORMAL`，管理员提升只能走现有受保护
的租户成员管理流程。

账号合并必须显式完成，并保留审计记录；不能通过相同姓名、邮箱或手机号静默合并。

---

## EIM-ADR-11：飞书传输优先评估官方独立 Channel SDK，但不预设迁移成功

**状态**：Accepted

`lark-channel-sdk` 是 Channel transport 的优先迁移候选，完整 OpenAPI 始终保留 `lark-oapi`。
依据是飞书官方已经把 `lark_oapi.channel` 标为迁移期 legacy 入口，并声明新 Channel 功能进入独立
SDK；这证明的是产品演进方向，**不证明这个新仓库已经比成熟的 `lark-oapi` 更稳定**。

MultiRAG 当前使用的是更底层的 `lark_oapi.ws.Client`，并依赖模块级 event loop 与私有停止字段；
独立 SDK 的价值是争取换成受支持的公共生命周期，而不是接管平台控制面。即使迁移成功，managed
binding、加密 Secret、worker、Redis 原子去重、会话顺序、租户解析和执行边界仍归 MultiRAG。

迁移必须作为独立 PoC，在 `compat -> audit -> strict` 阶段推进，不能与身份表或 Principal
改造混成一个 PR。只有身份字段无损、公开 start/stop/reconnect 可用、SDK 内置去重不与 Redis
冲突、日志不泄露连接凭据、回滚不改变 `IncomingMessage` 契约全部成立时才切换；任一关键门禁
失败就保留现有 transport。长连接回调只入队，不执行模型或外部 API。

---

## EIM-ADR-12：敏感副作用必须“身份 + 授权 + 确认 + 幂等”四项齐全

**状态**：Accepted

`medic` 等产生真实外部副作用的工具只有同时满足以下条件才能执行：

1. token 中存在经过验证的企业主体；
2. scope 与业务授权都允许；
3. 用户通过飞书卡片或等价可信 UI 明确确认具体动作；
4. 服务端持久化幂等键，重试和重复点击不重复执行。

当前工具参数 `workcode` 将改为可选且被忽略，从 Principal 注入真实值，以保持契约向后兼容。

---

## EIM-ADR-13：日志和 token 不携带原始 Channel 标识

**状态**：Accepted

MCP access token 不携带 `open_id`、飞书 access token、手机号、邮箱或姓名。审计可以记录
`platform_user_id`、企业主体的不可逆哈希、tenant、agent、tool、scope、decision、jti 和 trace。

应用 Secret、tenant/user access token、完整事件、问题答案和 MCP 参数继续遵守 Channel
日志脱敏不变量。

---

## EIM-ADR-14：技术版本升级必须与功能改造分离

**状态**：Accepted

`lark-oapi 1.7.1 -> 1.7.2`、引入 `lark-channel-sdk 1.2.0`、MultiRAG MCP SDK v2 迁移和
`FastMCP 4.0.0b1 -> b2` 都必须各自有独立验证和回滚面。版本事实会过期；每个版本任务开工前
按 [VERSION_BASELINE](VERSION_BASELINE.md) 重新核验官方源，不得因为本文写了某个版本号就
跳过检查。

---

## EIM-ADR-15：飞书体验能力不以 Channel SDK 迁移为前置条件

**状态**：Accepted

MultiRAG 的流式执行、ReplySession、CardKit 渲染、reaction、富文本、发送幂等和降级链是独立
能力。`lark-oapi` 已提供完整 IM、Reaction 与 CardKit OpenAPI，EIM-U0/U1 可以在当前 transport
上实现；EIM-C5/CHN-P14 只评估是否用官方 `lark-channel-sdk` 替换 Provider 内部 transport 和
outbound adapter。

因此，SDK PoC 失败不能阻塞用户体验改造；UX 任务也不能顺手引入或切换 SDK。两条支线只在稳定
Provider 接口汇合，并以同一组消息规范化、流式、幂等、日志和回滚契约验收。

---

## EIM-ADR-16：渐进式回复展示安全状态，不展示模型推理或原始工具轨迹

**状态**：Accepted

Channel 只消费服务端白名单 `status_changed`、用户可见 `message_delta`、脱敏 references/artifacts
和稳定错误码。卡片可以展示“检索资料”“调用已授权服务”“整理答案”等粗粒度状态，但不得展示
chain-of-thought、MCP 参数、SQL、企业工号、token、文件正文、异常栈或内部 URL。

所有 Provider 通过 transport-neutral ReplySession 表达 `begin/append/status/complete/fail`；
飞书 CardKit 只是一个 renderer。CardKit、reaction 或客户端兼容失败时只降级渲染，不能重新执行
Agent、放宽身份授权或自动重试已有副作用的工具。具体契约见
[FEISHU_BOT_UX](FEISHU_BOT_UX.md)。

---

## EIM-ADR-17：MultiRAG 的 MCP Host/Client 与 MCP Resource Server 是独立安全和发布面

**状态**：Accepted
**日期**：2026-08-12

MultiRAG 同时承担两个方向相反的 MCP 角色：

1. **出站 Host/Client**：Agent 代表当前 request-scoped Principal 调用 `of_mcp` 等外部资源；
2. **入站 Resource Server**：`mcp/server/` 向外部 MCP Client 暴露 MultiRAG 检索能力。

两者可以共享标准 MCP 类型和契约测试思想，但必须使用不同的 resource URI、audience、credential
生命周期、scope policy、依赖边界、部署顺序和回滚面。任一方向收到的 bearer、连接状态或
`requestState` 都不得被另一个方向复用，也不得把 MultiRAG 后端 API token 当成通用委托凭据。

协议升级前先证明两个运行时的依赖图可解且可以独立回滚。若同一 Python 环境中的 SDK/FastMCP
版本约束互斥，先建立可独立部署的依赖边界，再分别迁移 Client 与 Resource Server；禁止为追求
“一次升级到最新”把两个方向、身份功能和授权功能合进一个 big-bang 变更。

---

## EIM-ADR-18：MCP 多轮输入由持久化 InteractionSession 承载，不复用 ReplySession 或连接状态

**状态**：Accepted
**日期**：2026-08-12

MCP Multi-Round-Trip Request 返回 `InputRequiredResult` 时，由 MultiRAG 作为 Host 创建或更新
provider-neutral `InteractionSession`，持久化当前 Principal、tenant、resource、tool、输入请求、
opaque `requestState`、revision 和过期时间。飞书卡片或 H5 只是该会话的 UI renderer；用户响应经
验证、幂等 claim 和 schema 校验后，才以 `inputResponses + requestState` 恢复同一逻辑工具调用。

`ReplySession` 只负责单次回答的渐进式输出和终态交付，不保存待输入业务状态；MCP transport
connection/session 也不承载身份或恢复语义。`requestState` 是服务端不透明 continuation，不是
Principal、授权凭据或防重放令牌，必须绑定 InteractionSession 后再原样回传。

InteractionSession 只证明“哪次交互收到了什么输入”。敏感副作用仍必须独立满足 ADR-12 的可信
身份、scope/业务授权、持久化 Confirmation 和端到端幂等；不能用 MRTR、表单提交或一次按钮点击
替代执行前重新授权。

**2026-08-22 实施补充**：interaction claim 拆为 durable `response_ready` 和有时限的 `resuming`
lease，避免进程在 CAS 后崩溃时永久卡死。精确恢复必须加密保存原始 arguments，并绑定 published
`agent_revision_id`、MCP server/resource 和 canonical tool；Principal snapshot 只供审计，恢复 authority
来自当前 identity/membership/grant/policy 的重新校验与新 bearer。首期只自动恢复 `read/prepare`。
legacy 只支持可证明 ask-before-effect 的 guard adapter，任意 mid-tool elicitation 不声称可恢复。

RAGFlow upstream-first 继续成立：状态机、repository、crypto 和 lease 位于 MultiRAG 自有 identity
模块；上游同步区只保留可删除的 typed outcome / injection seam。每次上游 MCP/Agent/Canvas commit
都按 `RAGFLOW_PORTING_MAP.md` 的不变量测试判断收敛或保留，不复制上游执行内核。

---

## EIM-ADR-19：当前无 FastMCP 3 生产消费者，MCP 2/FastMCP 4 采用全根协同切换

**状态**：Accepted
**日期**：2026-08-12
**取代范围**：只取代 ADR-17 中“版本冲突时默认先拆独立 Server 运行时”的本次部署选择；
Host/Client 与 Resource Server 的安全、resource、audience、scope 和发布边界继续由 ADR-17 约束。

EIM-F6 已复现 FastMCP 3 `mcp<2` 与 MCP SDK 2 `mcp>=2` 的依赖冲突。由于当前没有生产环境使用
MultiRAG 的 FastMCP 3 服务，用户明确批准不保留该生产运行时，选择把 MultiRAG 根依赖协同切换到
MCP SDK 2/FastMCP 4，而不是为旧 Server 新建独立 project/venv。`of_mcp` 的对应纯版本升级锚点为
EIM-F4 commit `23dd1fd`。

当前协议基线是 MCP SDK `2.0.0`/FastMCP `4.0.0b3`：

- MultiRAG outbound 使用官方 MCP 2 高层 `Client`，HTTP 现代优先并自动协商 legacy；
- MultiRAG inbound 使用 FastMCP 4/MCP 2 的 `2026-07-28` modern Server，同时保留 legacy 协议兼容；
- FastMCP 3 只以 PEP 723 + 独立 lock 的真实子进程 fixture 存在，不与根运行时混装；
- EIM-F9 后的 `make mcp-compat` 双向协议矩阵为 22/22：逐一覆盖 SDK 2 registry 的四个
  handshake revision 和 modern `2026-07-28`，未知 revision fail closed；通过依据包括实际协商
  分支，而不只是 tools/list/call 的业务结果。

这次依赖协同切换不把两个 MCP 角色合并成同一安全主体，也不证明身份/授权链已经落地。EIM-A1 后续
固定了 token/JWKS test vectors；EIM-A7 仍依赖 A1/P1，才实现 inbound OAuth Resource Server、
Principal、audience/scope 和工具可见性；EIM-U14 已在 P3/A4/C3 完成后把 `InputRequiredResult` 接入
持久化 InteractionSession、CAS、DB lease 和恢复前重授权。U14 默认关闭且不包含 U15 renderer，因此
仍不得据此宣称 inbound Resource Server、生产 delegated rollout 或飞书表单闭环完成。

HTTP timeout 的边界是取消本地等待和底层本地调用 task，并消除旧单 server FIFO 导致的 HOL；远端
是否停止仍依赖 transport/server 协作，可能在调用方超时后完成。因此 timeout 不是业务“未执行”证明，
写工具必须继续使用 Confirmation、幂等键和结果未知对账。回滚以 MultiRAG commit + 根 lock 为单位；
PEP 723 legacy fixture 是兼容证据，不是生产回滚运行时。

---

## EIM-ADR-20：Channel assertion、MCP access token 与 internal actor token 是三类独立信任工件

**状态**：Accepted
**日期**：2026-08-12

首期第三方 Channel 采用**平台托管 adapter**。飞书等 Provider 的事件先由受管 worker/adapter 按
transport 验证 webhook 签名/加密或受认证的长连接，并校验应用、租户、时间和重放，再把结构化但
仍不可信的外部标识交给 MultiRAG。
MultiRAG 只能结合服务端 binding、provider account 和目录查询，把它解析为自己的 Principal；
Channel payload 不得声明或覆盖 `principal_id`、`tenant_id`、role、scope、audience 或确认状态。

端到端链路存在三类不得互换的工件：

1. **ExternalIdentityAssertion**：Provider 事件中的外部身份材料，不是 OAuth/JWT access token；
2. **`mcp_access`**：MultiRAG 根据已验证 Principal 为一个精确 MCP resource 签发的短时用户委托；
3. **`mcp_internal_actor`**：of_mcp gateway 验证外部委托后，为一个精确 proxy service 换发的更短、
   scope 只减不增的内部委托。

EIM-A1 为后两类工件冻结项目私有、RFC 9068-shaped 的 ES256/JWKS profile。这里的
“RFC 9068-shaped”只描述本项目选择的 JWT claims 和验证规则，不表示 MCP 规范要求所有实现使用
JWT 或 ES256。两个 profile 使用不同 issuer/keyset/resource audience 和 `token_use`；gateway 与
proxy service 必须互相拒绝对方 profile，即使签名、用户和 scope 看起来合法。cross-profile 门禁
必须让合法 internal actor 在目标 proxy 可接受、同一 compact token 到 Gateway 被拒绝，不能只依赖
malformed/hybrid 样本。

`mcp_access.sub` 只使用不透明的 `platform_user_id`。Provider 原始 ID、姓名、邮箱、员工号、role、
group、department 和上游 access token 不进入 token。Provider 与认证方式保留在 Principal/审计；
只有上游确实证明认证保证时才映射到标准 `auth_time`、`acr`、`amr`。只有目标 resource 明确要求
时，才以最小、resource-local 的 `enterprise_subject={type, issuer, subject, tenant}` 签发；
`subject` 为不透明值，仍须独立通过业务对象授权。

外部托管 Connector、EMA/ID-JAG 和多个真实 issuer 仍属于 EIM-A8 闸门。没有真实需求时，不为
Channel 事件伪造 Identity Assertion grant，也不因为 FastMCP 提供 MultiAuth 就提前扩大 A1 profile。

---

## EIM-ADR-21：Resource Server 认证与工具授权分阶段、同入口 fail closed

**状态**：Accepted
**日期**：2026-08-12

of_mcp 的远程认证只能在 Gateway composition root 装配，service `build_server()` 不得持有 `auth=`。
EIM-A3 先交付一个可独立验证的 OAuth Protected Resource 认证边界：严格验证 `mcp_access`、发布
RFC 9728 metadata/challenge，并把客户端 token 错误与 verifier 基础设施故障分别映射为 401/503。
EIM-A4 已在同一个受保护入口内把 A3 allowlisted verified claims 投影为框架无关的 immutable
Principal，并执行工具 scope、tenant、assurance 与业务 policy。Principal 不复制 role/group/department、
Provider 原始标识或上游 token；FastMCP `AccessToken` 只存在于 auth adapter/composition 边界。分阶段
实现不允许产生第二条绕过 Gateway 的业务入口。

A3 production verifier 的 FastMCP `required_scopes` 固定为空。原因不是 scope 可选，而是 Gateway
承载多个工具：把所有 enabled service scopes 合并成 endpoint-level required set，会迫使只调用
`leave:read` 的最小权限 token 同时拥有 `medic:submit`，破坏 least privilege；只要求任意一个 scope
又会让它越权调用其他工具。FastMCP global scope 403 作为 typed HTTP seam 保留测试，真实
`tool -> required scopes` 已由 A4 在 post-assembly canonical tool catalog 上显式注册，并对
`tools/list` 和 direct `tools/call` 使用同一策略。`service.toml.scopes` 是词表，逐工具 policy 才是
执行授权；缺失/孤儿 policy、重复 canonical name、namespace collision 和未在当前 service scope 词表
登记的 scope 均 fail closed。
Gateway 生成确定性 `tool-policies.json` contract snapshot，`policy_revision` 是不含自身 revision 字段的
canonical policy document 的 SHA-256；A4 落地时的 format-1 revision 为
`6f79e7ddf8f630993a054f284ebd5213424ffe39b252c661d16a2967ed6fdd67`，A6 按 ADR-22 把 effect/replay
mode 纳入 format 2 后已产生新 revision。

A4 刻意保留两层重验。外层 ASGI preflight 在受保护 MCP HTTP request 上解析有界请求并返回真实
HTTP 403；内层 FastMCP middleware 用同一个 registry 过滤 `tools/list`，且在 `tools/call` 进入实际工具
前再次授权。这样既不把“不可见”误当成不可调用，也不把 preflight 结果跨越请求解析/执行边界当成
永久 authority proof。FastMCP 默认 SSE 会提前发 response start，项目 response guard 因此把它保留到
内层检查完成，确保 TOCTOU 二次拒绝/基础设施故障仍是 HTTP 403/500。缺 scope 返回
`insufficient_scope` 和完整 required scopes；tenant、assurance、
membership/role/business denial 不伪装 scope challenge。resolver 缺失、返回非法值或自身失败属于
服务端 policy infrastructure failure，不能降成普通用户 403，更不能 fail open。

部署 profile 同样分层但不能静默降级：

- `local` 的 `resource_auth_mode=disabled` 只用于 loopback 开发，不能绑定远程地址后冒充安全模式；
- `secure` 的 `resource_auth_mode=enforce` 缺 canonical issuer/JWKS/resource 配置即启动失败，只允许
  mount，且只装配 A1 scope registry 内服务；
- A5 完成 `mcp_internal_actor` 换发前，proxy 在 secure profile 下拒绝装配，外部 bearer 永不透传；
- RFC 9728 metadata 与最小 health 是显式公开面，health 不泄露 profile/服务拓扑/scope；这些公开
  route 和未知 route 上的 Authorization 不得触发 JWKS I/O，受保护业务 path 固定为精确 `/mcp`。
- A4 完成后 secure 与 local 仍由 CLI 机器拒绝绑定非 loopback；CLI 和 `fastmcp.json` 都启用
  `host_origin_protection=auto`。这是独立 remote-release gate，而不是 A4 完成条件的自动副作用；
  A2/P3 动态委托、企业主体、A6 审计/重放与上线证据未完成前继续保持 loopback。

因此，A3 通过只证明“Gateway 能正确认证属于自己的短 token，并在 trust source 故障时 fail
closed”；A4 通过证明“Gateway 能把该 token 构造成 Principal，并按完整工具策略快照同时约束发现与
执行”。两者仍不证明 MultiRAG issuer/request-scoped bearer 或飞书用户逐请求委托已闭环。

A4 的 external membership/role/business resolver 是 future seam，当前启用的 service policy 没有依赖
这些 resolver；业务对象输入也尚未经过统一 tool schema normalization，所以不能宣称已经具备生产级
对象授权。`auth_time` 目前只作为已验证 claim 携带并满足 `auth_time<=iat`，没有 freshness/max-age
策略。secure 继续保持 loopback；A6 phase 1 已接续但尚非生产完成态。MultiRAG 先推进身份数据、
binding、Channel assertion 与 P1/P2，再进入 A2/P3。

---

## EIM-ADR-22：工具副作用显式分类；JTI 是单 capability，replay guard 不冒充业务幂等

**状态**：Accepted
**日期**：2026-08-12

每个 of_mcp 工具 policy 必须显式声明 `effect=read|prepare|side_effect` 和
`replay_mode=reusable|single_use`。所有 policy model/registry/auth projection 都强制
`side_effect => single_use`；不得从工具名、description、scope 或 FastMCP annotation 推断风险。
effect/replay mode 属于可评审授权快照并进入 canonical `policy_revision`，Gateway runtime 与 contract
devkit 复用同一 builder。A6 format-2 local revision 为
`7bf9e09082ca4f1d529e51bf3fe8e6dd5c4334c62deaf9a5b6be204af9fca446`。

single-use replay key 只由 domain-separated `(token_use, issuer, audience, jti)` digest 构造，代表整枚
token/JTI 的一个 capability；它故意不包含 tool。完整 Principal、tool、policy revision 和 canonical
arguments 进入另一个 secret-keyed HMAC fingerprint：同 key/同 fingerprint 是 duplicate；同 key/不同
fingerprint 是 replay conflict。这样可阻止拿同一授权 capability 改参数、换主体或换工具。相应代价是
一枚 JTI 只能承载一个高风险逻辑执行；P3 已按每次逻辑执行换发新的短期 token/JTI，不能给一个 Agent
run 发一枚“多次提交券”。该实现默认关闭且未 rollout，真实跨仓证据仍是独立闸门。

coordinator 只能插在 A4 inner final allow 后、业务执行前。它先原子 claim、写 pre-execution audit、
标记 dispatched，再给出不可伪造的 process-local permit。duplicate/conflict/replay-or-audit unavailable
分别稳定映射为 409/403/503，均 no-store、无 OAuth scope challenge 且零业务调用。成功记录
`SUCCEEDED`；工具错误、异常和取消保守记录 `OUTCOME_UNKNOWN`。已经 dispatch 后的 outcome 持久化
失败不得释放 claim、自动重试或覆盖业务响应。

审计 schema 采用 frozen allowlist，不提供任意 metadata bag；低熵主体用 keyed HMAC，JTI 只保留
issuer-domain-separated digest，参数/结果/token/Provider PII/enterprise subject/业务正文禁止进入审计。
OTel 只是 best-effort 观察面：API adapter 可丰富 current span 和低基数 counter，但 exporter 故障不能
改变安全决定。

这个 replay guard **不是业务幂等、结果缓存或外部系统事实查询**。duplicate 只拒绝，不返回先前
结果；`OUTCOME_UNKNOWN` 也不能证明 OA/Jira 未执行。M3/M4 仍需业务 idempotency key、查询恢复和
unknown-outcome 对账。A5 未完成前也没有 `parent_jti_hash` 链。

采用分阶段交付：phase 1 落 domain contract、内存测试 oracle、OTel API 和 Gateway execution seam，
但 A6 保持 `🔵`。只有 shared multi-instance replay store、durable append-only audit、HMAC key 的 KMS
ownership/rotation、OTel SDK/exporter/collector 与 W3C 跨仓 trace、A5/P3/M3/M4 集成和 remote-release
演练完成后才可标 `✅`。memory store/sink 的结构属性固定不是 production-ready；真实 secure Gateway
没有生产 coordinator 时必须 fail-fast，不能用普通配置布尔值解锁。

---

## EIM-ADR-23：首期一个飞书企业一个 Tenant，Provider Account 与 binding 固定单 Tenant

**状态**：Accepted；Provider Account 与 Channel 的所有权形状由 EIM-ADR-24 取代
**日期**：2026-08-12
**取代范围**：收紧 ADR-01 中“一个飞书租户可由不同 binding、应用或服务端路由策略映射多个
MultiRAG Tenant”的例外措辞；ADR-01 的企业边界由服务端决定、消息不得选择 Tenant 继续有效。

MultiRAG 平台本身保持多租户，但首期每个接入企业采用单租户模型：一个已验证飞书
`tenant_key` 恰好对应一个 MultiRAG `Tenant.id`。一个飞书应用安装实例/Provider Account 恰好归属
一个 Tenant；一个 Channel binding 也恰好绑定一个 Provider Account 和一个 Tenant。该关系由服务端
onboarding 持久化并以数据库唯一约束强制，不能由消息、卡片、prompt、worker command、目录返回值
或运行时路由规则动态选择。

EIM-I2 因此新增两级 ownership 表，在身份数据入口机器强制：

```text
t_ai_identity_provider_tenants:
  UNIQUE(provider, provider_tenant_key) -> one tenant_id

t_ai_identity_provider_accounts:
  FOREIGN KEY(tenant_id, provider, provider_tenant_key) -> provider tenant ownership
  UNIQUE(provider, provider_tenant_key, provider_account_key) -> one tenant_id
  UNIQUE(channel_id) -> the same provider account and tenant_id
```

alias 与 event receipt 必须用 tenant/provider/provider-tenant/provider-account 的复合外键引用该
account ownership；account 又必须引用企业 ownership。只有 canonical identity 没有 app/account 维度。
这样，调用方即使篡改 `tenant_id`，也不能在另一个 Tenant 下重用同一安装实例、alias 或 event ID。
所有外键 `ON DELETE RESTRICT`，
解绑或停用不能级联抹掉身份历史。

未来集团级多 Tenant 只允许作为经过独立 ADR、迁移和上线评审的受控例外。每个目标 Tenant 必须使用
**不同**的 Provider Account/应用安装实例（以及对应独立 binding）；同一个 Provider Account 或
binding 在任何阶段都不能路由多个 Tenant。未来若要放开同一
`(provider, provider_tenant_key)` 归属多个 Tenant，必须新增 ADR 和显式 schema 迁移、数据冲突审计、
控制面策略及上线门禁；首期 schema 不预埋能绕过 enterprise ownership 的动态路由旁路，且无论如何
不能放开 account/binding 的单 Tenant 不变量。

这项 ownership 是 MultiRAG 身份/Channel 控制面的领域约束，不属于 MCP 或 FastMCP 的工具开放能力。
FastMCP 4 继续负责 MCP auth、工具发现/调用 middleware 和 transport 防护；它既不识别飞书安装实例，
也不能替代 Provider Account 到 Tenant 的持久映射。

I2 只建立持久化不变量；I3 repository 不得把 ownership 暴露为普通 CRUD。普通 Channel/管理员更新
禁止换绑 `tenant_id/provider/provider_tenant_key/channel_id`，所有 ownership 与 identity 历史禁止
hard-delete。verified onboarding/rotation 使用显式领域命令；状态、scope 和 revision 变化必须通过
`identity_revision` 的 compare-and-set，或同一事务内的行锁 + revision 复核。冲突 fail closed，不能
last-write-wins、删除重建或靠 FastMCP middleware 修补身份库竞态。

EIM-ADR-23 对 `ProviderTenant -> Tenant` 的固定单 Tenant 关系继续完整有效；其中
`IdentityProviderAccount.channel_id NOT NULL UNIQUE` 以及“Provider Account 从属于 Channel”的实现
形状，由下述 EIM-ADR-24 取代。Channel/binding 固定单 Tenant 的安全结论没有放宽。

---

## EIM-ADR-24：Provider Account 是独立企业连接，Channel 通过显式 link 引用

**状态**：Accepted
**日期**：2026-08-12
**取代范围**：取代 EIM-ADR-23 中 Provider Account 直接持有 `channel_id`、随 Channel 存在的关系
形状；不改变一个 Provider Tenant、Provider Account 和 Channel 均固定单 Tenant 的安全不变量。

Provider Account 表示一个服务端验证、平台管理的外部企业连接/应用安装实例。它可以先于 Channel
创建，也可以在没有聊天入口时用于目录同步、管理员预绑定，或未来的 Web OAuth/SSO adapter；因此
核心身份服务不能把 Channel 当成 Provider Account 的所有者。

Channel 是该企业连接的一个消费者。首期通过独立的
`IdentityProviderChannelLink` 建立 tenant-safe、provider-safe 的一对一引用：

```text
IdentityProviderAccount
  UNIQUE(id, tenant_id, provider)

IdentityProviderChannelLink
  UNIQUE(provider_account_id)
  UNIQUE(channel_id)
  FOREIGN KEY(provider_account_id, tenant_id, provider)
    -> IdentityProviderAccount(id, tenant_id, provider) ON DELETE RESTRICT
  FOREIGN KEY(channel_id, tenant_id, provider)
    -> ChatChannel(id, tenant_id, channel) ON DELETE RESTRICT
```

数据库同时拒绝跨 Tenant、跨 Provider、一个 Channel 关联两个 account，以及首期一个 account 关联
多个 Channel。后一条是一对一的首期保守约束：当前飞书 `app_secret` 仍由 `ChannelSecret` 持有，
在通用 Provider credential vault 落地前，不允许多个 worker/Channel 猜测或共享同一个 account 的
凭据。将来需要一对多必须另立 ADR、迁移凭据所有权并补并发、轮换和撤销门禁，不能只删除唯一约束。

EIM-I2.1 只完成持久化关系解耦。凭据关系仍是
`IdentityProviderAccount -> IdentityProviderChannelLink -> ChatChannel -> ChannelSecret`；这不是
Provider credential 已与 Channel 解耦，也不支持无 Channel account 调用 Provider API。I4 在通用
凭据库出现前必须沿唯一 link 精确取得 ChannelSecret；找不到、多条或 scope 不一致一律 fail closed，
不得按 `app_id` 猜测 Channel。

目标架构增加 `CustomerOrganization` 术语，表示真实客户企业/合同与治理边界。首期保持
`CustomerOrganization 1:1 Tenant`，只存在于架构语义，不新增表、claim、API 或运行时路由；
`IdentityProviderTenant` 仍直接固定到 `Tenant`。未来集团级多 Tenant 由新 ADR 决定
Organization、Tenant 和 Provider Tenant 的关系，不能借本 ADR 预埋动态路由。

MCP 规范、MCP Python SDK 2 和 FastMCP 4 都不定义 MultiRAG 的 Customer Organization、Provider
Account、Channel 或其数据库 schema。主流企业平台可借鉴的是“稳定企业连接/凭据资源与消费入口、
授权资源分层”的职责边界，不是某套可直接复制的统一表结构；本领域模型继续保持框架无关。

MultiRAG 仍按仓内 `port-ragflow-commit` Skill 对本地 RAGFlow 上游逐 commit 跟进。本轮只新增
加法式表、约束和迁移，不为假想 Git 冲突搬移 `api/db/db_models.py` 中的模型；遇到真实上游 commit
时再由 Skill 的语义移植、契约测试和适配层规则处理。

---

## EIM-ADR-25：Provisioning policy 与首次绑定是 revision-locked 的数据库事实

**状态**：Accepted
**日期**：2026-08-13

`preprovisioned/link_only/jit` 不是进程配置、Channel 参数或缺行时可猜测的默认值。每个启用企业身份
的 Tenant 必须显式创建一条 `IdentityTenantPolicy(mode, link_code_ttl_seconds, revision)`；缺行、非法
值或读取失败一律 fail closed。首次创建与后续 compare-and-set 更新使用独立最小权限 admin port，
不提供 delete/default/generic CRUD，也不把管理 capability 交给普通 identity resolution/provisioning。

I3 对 alias miss 生成的 verification-gated plan 必须携当时权威 policy revision。I6 在一个完整数据库
事务中重新锁定并核对 policy mode/revision、Provider Account revision/scope marker、fresh I4 proof 和
当前 User/UserTenant/ExternalIdentity 状态。任一代际变化都使旧 plan/code 失效；不能在 Provider 调用
与数据库写之间继续使用过期 action，也不能因策略缺失而回退到 JIT。

`link_only` grant 使用 192-bit CSPRNG raw code；raw code 只返回一次，数据库只保存 domain-separated
HMAC-SHA256 digest + key id、policy/account generation、目标 User、TTL 与状态。TTL 由 policy 显式
给出且只能在 60～900 秒内，数据库另以 15 分钟硬上限兜底。新码撤销同 account + target 的旧
pending 码；猜错、过期、撤销、scope/revision 变化和可探测 target conflict 对外统一为
`IDENTITY_LINK_REQUIRED`。

每个 ExternalIdentity 的首次绑定另写一条 append-only `IdentityBindingEvent`，记录绑定方式、
policy revision、Provider proof 时间、account-kind 变化和 keyed request fingerprint；不保存 raw
subject/alias/open_id/union_id、raw code 或 PII。复合外键需要的 server-owned provider tenant/account
scope natural keys 仍持久化，但 safe projection 隐藏。identity、link grant 和 request fingerprint 的
唯一约束使首次事实不可被第二次“补写”覆盖。User/UserTenant/identity/alias/code/event 必须同事务
提交或全部回滚；Provider 网络调用在事务外完成。所有阻塞锁取得后须用 PostgreSQL
`clock_timestamp()` 重新校验 proof 的 5 分钟窗口和 code expiry，并用该 post-lock time 写入/消费/
记录事件，不能让事务起点时间冻结等待期间的有效期。

选择这一形状的代价是：onboarding 必须显式创建 policy，策略变更会让在途 plan/code 重新开始，
first-binding event 也不记录每次普通 revalidation。收益是所有开户/绑定决定都能关联一个可重放审计的
权威 generation，并避免配置漂移、TOCTOU 和半写。后续 HTTP/UI 只能组合这些 ports，不能另建绕过
revision/transaction 的写路径。

---

## EIM-ADR-26：显式 link 是 ExternalIdentity 到既有 User 的绑定，不是双 User 合并

**状态**：Accepted；细化 EIM-ADR-10 的“账号合并必须显式”措辞
**日期**：2026-08-13

首期 `link_only` 的目标只能来自已经认证的当前 Principal 所签发的一次性 grant；
`preprovisioned` 的目标只能来自管理员预建的 `pending_link` identity。两者都把一个经过 Provider
验证的 canonical external identity 绑定到一个现有 `User.id`，并在需要时把该 User 的
`account_kind` 从 `local` 提升为 `hybrid`。它们不新建第二个本地 User，也不搬移会话、知识库、
Memory、API token 或业务对象。

因此，ADR-10 中的“显式合并”在 I6 语境下只表示**显式身份绑定**。如果 Provider canonical identity
已经属于另一个 User、目标 User 的同 Provider reverse slot 被占用、存在 inactive/冲突/revoked
历史，或 User/membership 不再有效，I6 必须拒绝；不得把两个 User 行自动合并后继续。姓名、显示名、
邮箱、手机号、employee_no 和 prompt 中的任何自述都不能用于搜索或选择目标。

真正的 User-to-User consolidation 若未来出现需求，必须另立 ADR、迁移和人工审核流程，明确数据
归属、不可合并资源、凭据撤销、引用重写、回滚与审计；不得复用 link code 或删除冲突 identity 来
偷偷实现。

---

## EIM-ADR-27：首期 issuer 内嵌部署、只公开 JWKS，签名能力与密钥存储解耦

**状态**：Accepted
**日期**：2026-08-13

EIM-A2 首期把逻辑 Authorization Server 与 MultiRAG API 同部署，但放在独立 identity issuer 包和
`identity.mcp_issuer` 配置下。唯一新增公共面是 `GET /.well-known/jwks.json`；token 签发只通过进程内
service，等待 P3 从 request-scoped Principal/tool policy 组合调用。本阶段不增加公开 token endpoint、
OAuth grant、refresh token 或 arbitrary third-party client registration。

issuer 固定一个显式配置的 canonical HTTPS issuer、first-party MultiRAG client、resource name 到精确
audience/scope registry 的映射，以及不超过 300 秒的 TTL。`sub/tenant_id` 只来自 canonical immutable
Principal；调用方不能选择 tenant、audience、未登记 scope 或任意 claim。`auth_time` 只投影真实上游
认证时间；`acr` 首期只投影 `ENTERPRISE_VERIFIED`；当前 Principal 没有经过冻结的 authentication-method
证据，因此不从 `AuthenticationSource` 猜测 `amr`。`enterprise_subject` 只有目标 resource 显式允许且
Principal 携带匹配的 verified subject 时才签发。

签名边界使用 vendor-neutral `SigningKeyProvider`：它只暴露 active `kid`、public JWKS snapshot 和
ES256 signing operation。首期实现从绝对路径、非 symlink、仅 owner 可读写的 PEM 文件加载 P-256
private key；public keyset 独立列出并必须包含与 active private key 匹配的 key。private material 不进
数据库、配置 dump、repr、日志、异常或 JWKS。云 KMS adapter、真实 key generation/rotation、DNS/TLS
和发布仍由 O1 的外部状态闸门决定，本 ADR 不选择 AWS/GCP/Azure SDK。

轮换必须采用三阶段：先把 next public key 加入 JWKS，再切 active signer；旧 public key 至少保留
`max token TTL + 30s skew + verifier JWKS cache TTL`，默认即 630 秒，之后才允许移除。A2 用 provider
snapshot/rotation contract 测试这个顺序；真实多副本配置发布与演练属于 O1，不能因单进程测试通过就
宣称生产换钥完成。


---

## EIM-ADR-28：Web 发布运行与只读草稿开发授权分离

**状态**：Accepted

**日期**：2026-10-03

Web 运行使用当前认证 Principal，发布目标由服务端选择精确 `UserCanvasVersion.id`；草稿目标使用
独立 `DraftExecutionTarget`，摘要覆盖真正执行的完整配置。草稿摘要不进入 `agent_revision_id`，
也不借用最新发布版本的 grant。团队运行先重查有效 membership，不继承 Agent 创建者凭据。

发布 grant 保持精确 tenant/user/agent/revision/resource 语义。format-2 grant 制品另设
`development_grants`，按 tenant、真实开发者、Agent、resource、scope 与 canonical tool allowlist
授权；草稿委托还要求当前 owner 编辑权限。首期 Web 委托限 read/reusable，prepare/side_effect、
Web 敏感确认与 MRTR 暂停恢复留在后续独立能力，ADR-18 的发布版本恢复约束继续生效。

新 Web 会话在自有来源表绑定运行用户、tenant、模式、精确发布 revision 与不可变配置快照。
会话与来源原子落库；续聊重查权限并恢复原配置和服务端会话状态。旧会话无可靠来源时不推断
发布授权。标题和客户端 `user_id` 仍可服务于展示/既有 replica，但不能构造 Principal 或授权目标。

实现放在自有 identity/service/table 层；Agent 仅复用现有 credential/interaction composition seam，
Canvas/Agent loop、DSL 结构和事件协议保持现有接口。迁移、grant 制品发布和 API rollout 分别核验，
本地代码和门禁通过不代表真实环境已部署。

当前行为、制品格式和迁移说明集中在 [MCP delegation README](../../api/identity/mcp_delegation/README.md)。


---

## EIM-ADR-29：网页飞书登录分两层，基础层按 App 范围身份认人

**状态**：Accepted

**日期**：2026-12-07

EIM-ADR-24 为网页 OAuth/SSO 留了位置，[CONTRACTS §3.1](CONTRACTS.md#31-user-演进) 要求恢复网页 OAuth
的账号动作必须经过受控的 OAuth adapter，且不按邮箱登录、注册或合并。开源部署通常只有一个企业
自建应用的凭据，不应为了网页登录强制接入企业连接。因此网页飞书登录分两层：

1. **基础层（默认）**：只需 App ID 与 App Secret，不需要通讯录权限。身份键是
   `(provider, issuer, subject)` = (`feishu` 或 `lark`, App ID, open_id)，存
   `t_ai_user_login_identities`（[CONTRACTS §3.15](CONTRACTS.md#315-网页登录身份与注册申请)）。
   open_id 只在本 App 内有意义，不跨 App 或跨企业使用；union_id、tenant_key、姓名和头像只是
   附带字段。永不按邮箱、姓名或手机号匹配、注册或合并账号。
2. **未知账号**：服务端发一次性票据，同一浏览器可以注册或证明拥有已有账号。注册方式三档：
   关闭、需管理员审批（默认）、开放。审批时只写 `t_ai_login_registration_requests`；批准或开放
   注册时在一个事务里建 `external` User、个人 Tenant（OWNER）、根目录与登录身份。这是自助平台
   账号，不是 EIM JIT 成员，JIT 禁止个人 Tenant 的约束不适用于它。
3. **关联已有账号**只能由本人发起：在登录页用原密码证明，或在已登录会话里发起。`local` 升级为
   `hybrid`，从不合并两个 User。解除关联不能移除账号最后一种登录方式。
4. **不复用 `t_ai_external_identities`**：那张表按 MultiRAG Tenant 加已验证 Provider Tenant 建模，
   前提就是企业连接；基础层恰恰不要这个前提。
5. **企业连接（第二层）**：飞书（不含 Lark）登录的 tenant_key 命中一个开启了网页登录的企业连接，
   且该连接的应用（Provider Account key）就是登录应用时，这次登录只走 EIM：I3 读绑定，I4 每次都查
   通讯录在职，I6 在一个事务里绑定或复核，再由提交后的 I3 快照构造 Principal。基础层的注册方式和
   允许组织对这些人不生效。open_id 只在签发它的应用内有意义，所以别的应用的企业连接不能接管。
   连接不健康或缺身份密钥环时拒绝登录，不回落基础层；管理员关掉开关才回到基础层。
   - **绑定目标**按序取：已有 EIM 绑定；管理员预置的身份；同一 App 与 open_id 的登录身份所属账号
     （绑定方法 `login_identity`）；关联流程里已登录的网页账号。都没有时按开通策略：JIT 新建，
     仅关联返回 LINK_REQUIRED（用原账号密码关联），预置返回 NOT_FOUND。几个来源指向不同账号时
     一律拒绝，不替用户选择。
   - **成员资格**：JIT 可以给已有账号补 NORMAL 成员；仅关联和预置要求账号已是该组织成员。
   - **登录身份**在同一事务里同步到绑定账号；一个账号在一个登录应用下只有一个飞书身份。由组织管理的
     登录身份不能在「登录方式」里解除，否则下次登录会被企业连接带回来。
   - **个人工作区**：经 EIM 的网页登录总会有个人 Tenant，首次登录时补建；渠道 JIT 仍不建
     （修订 [CONTRACTS §3.1](CONTRACTS.md#31-user-演进)）。
   - 按登录身份绑定也用于机器人渠道的首次绑定：同一个人不会因为先用网页再用机器人而有两个账号。
6. **配置与 Secret**：部署配置（`authentication.feishu`）逐字段优先并锁定后台；后台保存的
   App Secret 用 Channel 密钥环 AES-256-GCM 加密，边界 `platform` / `login:feishu`，只写不读。
7. **流程安全**：授权码 + PKCE S256，state 与浏览器持有的流程密钥都只以摘要存 Redis，一次性、
   10 分钟；Web 与 API 跨源时不依赖 cookie。授权码、verifier 与 token 不进日志或异常。
   飞书客户端内用 `tt.requestAccess` 取码（2026-12-08 补充）：没有跳转，飞书也不支持 PKCE，
   所以流程类型由 start 记在服务端，complete 据此换 token、不带 verifier；授权码不经地址栏，
   浏览器绑定仍靠流程密钥。不用已停止维护的 `tt.requestAuthCode`，旧客户端走整页授权。

局限：基础层没有通讯录权限，离职只能靠飞书拒绝停用账号的授权，已签发会话到期才失效；需要即时
失效的组织应启用企业连接。商店应用的跨组织登录没有实测条件，不宣称已验证。当前行为与排障边界
见 [web_login README](../../api/web_login/README.md)。

## EIM-ADR-30：I4 通讯录调用直接走 HTTPS，不在 API 进程加载 lark-oapi

**状态**：Accepted（修订 I4 的「官方 SDK、不自建 HTTP」实现约定）

**日期**：2026-12-08

I4 只调三个接口：Auth V3 取企业自建应用的 `tenant_access_token`、Tenant V2 查 token 所属企业、
Contact V3 查一个人。三者都只要 Bearer token，不需要请求签名。原实现用 `lark-oapi` 生成的异步
request/transport，并在首次调用时 import SDK。

EIM-I9 P3 真实验收暴露了这个选择的代价：`import lark_oapi`（1.7.2）在 Windows 主机上耗时
15–20 秒、加载约一万个模块、多占约 150 MiB，原因是包初始化与 `Client` 会 eager 导入全部 API
服务；上游 [oapi-sdk-python#175](https://github.com/larksuite/oapi-sdk-python/issues/175) 与
[#121](https://github.com/larksuite/oapi-sdk-python/issues/121) 仍未关闭，当时最新稳定版 1.9.0 也
没有改变。这次 import 落在事件循环上、又在 Provider 10 秒请求超时之内，重启后第一次企业登录必然
`IDENTITY_PROVIDER_UNAVAILABLE`，导入期间整个 API 进程无响应。把 import 挪到线程只能消除阻塞，
每个 API 进程仍要付这笔启动成本，并引入 SDK 的进程级 event loop。

决定：

1. `FeishuOpenApiDirectoryClient`（`api/identity/providers/feishu_openapi.py`）用 httpx 直接调这三个
   接口，按 Feishu/Lark 选择 `open.feishu.cn` 或 `open.larksuite.com`。`FeishuDirectoryClient`
   协议、Provider 行为、错误映射与脱敏约束不变（[CONTRACTS](CONTRACTS.md) I4 节）。
2. API 进程（网页登录、MCP、onboarding、对账）不再 import `lark-oapi`；SDK 只留在 Channel worker，
   它需要 SDK 的长连接与 IM/CardKit 能力（EIM-ADR-11/15 不变）。
3. 与已有做法一致：网页登录 OAuth（`api/web_login/feishu_oauth.py`）与 Channel 凭据校验
   （`api/channels/feishu/verify.py`）同样在 API 进程里用 httpx 调飞书开放平台。

后果：响应解析由我们自己的严格校验承担（原来也是如此，I4.1 已为 Auth V3 绕过生成类型）；飞书接口
变更不再随 SDK 升级获得，需要由接口契约测试与真实验收发现。不做启动预热：去掉 SDK 之后首次调用
不再有导入成本，预热没有需要解决的问题。
