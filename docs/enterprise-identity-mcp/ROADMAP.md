# EIM 实施路线图与进度账本

> 最后更新：2026-08-27
> 当前状态：文档基线、EIM-U0、EIM-U1、EIM-U4、EIM-U8～U13、EIM-U16 已完成；
> CHN-U15 迁移/API 重启已完成，CHN-U16 已完成；Channel 完整 UX 矩阵的真实 smoke 仍欠（C3 的
> Principal-owner live 不替代该矩阵），Channel 稳定性下一项 CHN-O9，随后稳定浸泡；
> EIM-A1、EIM-A3、EIM-A4 已完成；EIM-A6 durable backend 与跨仓验收已落但保持 `🔵`；MultiRAG 已完成
> EIM-I2 首期固定 Tenant ownership 与 identity schema；EIM-I2.1 已把 Provider Account 与 Channel
> 解耦为 tenant/provider-safe 显式 link；EIM-I3 repository/policy/service 与 EIM-P1 canonical
> Principal 已完成。EIM-F1 已以 `lark-oapi==1.7.2` 和 Contact V3/import contract fixture 收口；
> EIM-I4.1 已完成 EIM-I4 的 Auth V3 live-response 兼容与错误码阶段化：旧 stdin-collision
> sandbox 因实际空参数作废；有效直连与修正后 production adapter sandbox 均证明
> Auth/Tenant/Contact 三步 HTTP 200/code 0、tenant 匹配且用户 active，全量门禁已绿。
> EIM-I5 / CHN-X19 已完成 default-disabled enterprise-subject resolver/service/repository 与 Channel
> 可选组合：内建 Feishu authority 只证明逐字 `employee_no@feishu_contact`，五态闭合且成功
> `ENTERPRISE_VERIFIED` evidence 只来自持久化回读；I5 本身不实现 OA/workcode 等价、I7/I8 freshness、
> leave 业务或 production rollout。I7 后续已完成本地 consumer 但未 rollout；I8 已落
> default-disabled durable reconciliation slice，但风险感知 local fast path、public admin 面与 rollout
> 仍 deferred，故任务保持 `🔵`。不能据此推导真实 OA/workcode 等价或生产可用。
> EIM-I6 的权威 policy/link/event schema、framework-neutral domain service 与三种 PostgreSQL
> 原子 provisioning transaction 已完成，完整门禁与 current-tree 安全终审全绿；
> EIM-I2.2、EIM-C1、EIM-C2 与 EIM-I6.1 / CHN-X17 已完成；两个 Channel 的真实 Auth V3 +
> Tenant V2 ownership dry-run 在飞书侧补齐最小企业信息只读权限并重新发布后均通过，且证明属于同一
> 外部企业。受控 apply 已幂等落下 1 个 Provider Tenant、2 个 healthy Provider Account、1 个
> `jit/TTL=300` policy 与 2 条 Channel link。EIM-C3 / CHN-X7 的源码、自动门禁与新 API 真实飞书
> live 均已完成并标记 `✅`；EIM-P2 / CHN-X18 也已完成实现、自动门禁与本机 API rollout，
> Canvas/Dialog 双目标真实飞书各 1 条均形成 owned session 且终态完成，
> EIM-P3 request-scoped credential/bearer 接线已完成代码与自动门禁；EIM-P4 / CHN-X23 已增加按资源
> 条件签发的通用 Provider identity，并在 of_mcp 以 EIM-L3 接到 leave actor resolver。上述能力仍
> 默认关闭且未部署；
> EIM-A5 已在 of_mcp 完成本地实现与自动门禁；EIM-F9 已完成五个已发布协议 revision 的双向
> 兼容加固与未知版本拒绝；U14 与 U15/CHN-X15 已完成本地实现和自动门禁，源码仍默认关闭；
> 经用户批准，U15 已用单机临时 key/policy/grant、loopback TLS 和严格 P3 verifier 完成一次真实飞书
> native-form 跨仓 E2E。该证据不是生产部署；H5/URL、敏感写、生产 secret、私网 TLS、多实例 rollout
> 与 soak 仍是独立审批闸门。
> EIM-L2 / CHN-X20 已把 L1 身份边界与 U14/U15 原生表单闭环收口为 p2p-only 的低敏请假 OA
> 试算：代码、契约、双仓完整门禁与安全复核均完成并标 `✅`；
> `secure` interaction 配置只是 fail-closed 接线，不表示真实 OA authority、远程发布或生产 rollout。
> CHN-O9 可作为并行 Channel 可观测支线，EIM-C4 / CHN-X8
> 仍等待全部 runner 升级与 deployment soak；
> I5 已完成；I7 的 I4 前置已满足，可作为 identity 支线，但 I8 仍须同时等待 I6 + I7；
> Channel assertion 轨可独立推进；EIM-F5 /
> CHN-X14 和 EIM-O4 均保持挂起。

---

## 1. 维护协议（MANDATORY）

任何执行 `EIM-*` 的 Agent 必须：

1. **开工前重新核实**任务依赖、当前代码符号、仓库状态和 [VERSION_BASELINE](VERSION_BASELINE.md)。
   行号会漂移，以符号和实际代码为准；发现架构事实变化先更新文档。
2. 状态从 `⬜ 未开始` 改为 `🔵 进行中`，同一时间每个仓库原则上只有一个会触碰相同模块的
   任务处于进行中。
3. 一个任务一个可独立回滚的 PR/提交范围。依赖升级、schema、transport、身份、授权、UX 不混合。
4. 完成后把状态改为 `✅ 完成`，在本文“变更日志”追加日期、仓库、提交 SHA、实际修改、
   **任务特有的验证证据**。只写“verify 通过”不够。
5. 新发现不能塞进无关任务：追加新 ID。结论不成立时标 `❌ 取消` 并保留原因，不删历史。
6. 跨仓契约采用 additive-first；删除旧字段必须在所有长驻进程和调用方升级后单独执行。
7. 改 `api/channels/`、`api/channel_control/`、`api/channel_execution/`、
   `api/channel_runtime/` 的任务，提交标题同时带本表映射的 `CHN-*` ID，并更新 Channel
   `PROGRESS.md`。
8. 改 of_mcp 前完整读取其 `AGENTS.md`；契约 diff 按 breaking/behavioral/additive 处理。
9. 涉及飞书管理员审批、生产 Secret、DNS、重启、真实 Jira 工单或线上迁移的动作，必须在执行前
   获得用户明确批准；文档任务不构成这些授权。

状态取值：`⬜ 未开始` / `🔵 进行中` / `✅ 完成` / `🚫 阻塞` / `⏸ 挂起` / `❌ 取消`。

---

## 2. ID 规则

```text
EIM-Fn  Foundation / 版本与兼容
EIM-In  Identity data/service/provider
EIM-Cn  Channel identity transport
EIM-Pn  Principal propagation / MultiRAG runtime
EIM-An  MCP authentication / authorization
EIM-Ln  Leave read-only business workflow
EIM-Mn  Medic high-risk workflow
EIM-Un  User/admin experience
EIM-On  Operations / rollout
```

`EIM-*` 负责整个跨仓项目；`CHN-*` 只负责 Channel 子系统记账。映射任务提交时两个 ID 都要出现，
例如：

```text
feat(channel): tolerate structured actor identity (EIM-C1, CHN-X5)
```

---

## 3. 依赖总图

```mermaid
flowchart TD
    F0["EIM-F0 文档基线"] --> F1["F1 lark-oapi 升级"]
    F0 --> F2["F2 MCP v2 兼容测试"]
    F0 --> F4["F4 FastMCP b2 升级"]
    F0 --> F5["F5 RAGFlow Canvas/Channel 上游审计 (held)"]
    F2 --> F6["F6 MCP 依赖拓扑决策闸门"]
    F6 --> F7["F7 执行 client/server 依赖边界"]
    F7 --> F3["F3 MultiRAG MCP Client v2"]
    F7 --> F8["F8 MultiRAG inbound modern Server"]

    F0 --> I1["I1 User 外部账号模型"]
    I1 --> I2["I2 Identity tables"]
    I2 --> I21["I2.1 Provider Account / Channel link"]
    I21 --> I3["I3 Repository + policy"]
    F1 --> I4["I4 Feishu directory provider"]
    I3 --> I4
    I4 --> I5["I5 Enterprise subject resolver"]
    I3 --> I6["I6 Link/JIT provisioning"]
    I4 --> I6
    I4 --> I7["I7 Contact events"]
    I6 --> I8["I8 Reconciliation"]
    I7 --> I8

    F0 --> C1["C1 tolerate DTO"]
    C1 --> C2["C2 worker emit DTO"]
    I6 --> C3["C3 verified Principal"]
    C2 --> C3
    C3 --> C4["C4 remove legacy subject"]
    F1 --> C5["C5 official Channel SDK"]
    C4 --> C5

    F0 --> U0["U0 execution stream + ReplySession"]
    U0 --> U1["U1 Feishu progressive reply"]
    U1 --> U4["U4 queue/cancel/feedback"]

    I3 --> P1["P1 Principal model"]
    C3 --> P2["P2 Principal propagation"]
    P1 --> P2

    F3 --> A1["A1 token contract vectors"]
    F4 --> A1
    P2 --> A2["A2 MultiRAG issuer"]
    A1 --> A2
    A1 --> A3["A3 of_mcp resource auth"]
    A3 --> A4["A4 Principal/scope middleware"]
    A2 --> P3["P3 request-scoped MCP token"]
    A4 --> P3
    A4 --> A5["A5 mount/proxy delegation"]
    P3 --> A5
    A4 --> A6["A6 audit/OTel/replay"]
    F8 --> A7["A7 MultiRAG inbound Resource Server auth"]
    A1 --> A7
    P1 --> A7
    A2 --> A8["A8 EMA/MultiAuth/Horizon 采用闸门 (held)"]
    A4 --> A8
    A7 --> A8

    A5 --> L1["L1 leave read identity binding"]
    I5 --> L1
    L1 --> L2["L2 leave native-form read-only preview"]
    U15 --> L2
    A5 --> M1["M1 medic Principal"]
    I5 --> M1
    M1 --> M2["M2 business authorization"]
    M2 --> M3["M3 confirmation workflow"]
    M3 --> M4["M4 idempotency/recovery"]
    I6 --> U2["U2 identity admin/link UI"]
    I8 --> U2
    P2 --> U5["U5 references/artifacts"]
    U0 --> U5
    U5 --> U6["U6 multimodal"]
    C3 --> U7["U7 sensitive confirmation card"]
    M3 --> U7
    M4 --> U7
    U15 --> U7
    U7 --> M5["M5 end-to-end"]
    I8 --> M5
    U1 --> U3["U3 optional group policy"]
    U2 --> U3
    C3 --> U3

    F3 --> U14["U14 MRTR 持久化暂停/恢复"]
    P3 --> U14
    A4 --> U14
    C3 --> U14
    U1 --> U15["U15 飞书 CardKit 表单闭环"]
    U4 --> U15
    U14 --> U15

    I8 --> O1["O1 production config/secrets"]
    A6 --> O1
    M5 --> O2["O2 staged rollout"]
    U1 --> O2
    O2 --> U3
    O2 --> O3["O3 independent broker review"]
    A8 --> O3
```

可并行但不共文件的首批支线：`F1/F2/F4/I1/C1`；`F2` 完成后必须先做 F6，MultiRAG
的 F7/F3/F8 再按已选整根方案原子落地，F4 可在 `of_mcp` 独立推进。授权主线不可简化成
“A1 后 A2/A3 同时开工”：`P1+C3 -> P2`，`F3+F4 -> A1`，随后 `A1+F4 -> A3 -> A4`
与 `A1+P2 -> A2` 才能跨仓推进，`P2+F3+A2+A4 -> P3`。U14 必须等待 F3/P3/A4/C3，
U15 再接飞书渲染；A8/O3 是出现真实企业 IdP、多 issuer 或托管平台需求后的评审轨，
不在首期关键路径。

---

## 4. Phase F · 版本与兼容基础

| ID | 仓库 | 任务 | 状态 | 依赖 | 验收证据 |
|---|---|---|:---:|---|---|
| EIM-F0 | MR docs | 建立并维护本权威文档集、版本和上游快照 | ✅ | — | 本目录 13 份文档互链；官方/PyPI/HEAD 于 2026-08-12 复核 |
| EIM-F1 | MR | `lark-oapi` 1.7.1 -> 1.7.2；增加 Contact V3 与 import-boundary contract fixture，不改变生产身份行为 | ✅ | F0 | contract 7 passed；广义 Feishu/Channel 101 passed；lock/完整 verify 全绿、unit 2012 passed |
| EIM-F2 | 两仓 test fixture | 建并维护**双方向**兼容矩阵：MultiRAG 生产 Client、真实 inbound Server、官方 MCP 2 fixture 与隔离 FastMCP 3 legacy fixture；覆盖 modern/回退握手、SSE、401/403、tool error、取消/超时 | ✅ | F0 | PEP 723 独立锁固定 MCP 2 与 FastMCP 3 oracle；每格记录实际协商路径而非只看业务成功；迁移前 12/12，迁移后增加 inbound legacy 反向格为 13/13；无 sibling import、真实 Secret、固定端口或残留进程 |
| EIM-F3 | MR | `common/mcp_tool_call_conn.py` 迁到官方 `mcp.Client` v2；保留 legacy 自动回退 | ✅ | F2,F7 | HTTP `mode=auto`、SSE `mode=legacy`，不再手调 initialize；现代/legacy fixture 全绿；`InputRequiredResult` 只表面化给 Host；并发调用无旧串行队列/HOL；timeout 取消本地调用，远端取消明确为协作式 |
| EIM-F4 | of_mcp | FastMCP 4 b1 -> 开工时最新 beta（b2），纯版本 PR | ✅ | F0 | exact b2；mount/proxy/contract snapshots；`uv run --locked ofmcp verify` 116 passed、2 skipped，六步全绿；提交 `23dd1fd` |
| EIM-F5 | MR docs + 上游审计 | RAGFlow Canvas/Agent/Channel 逐 commit 对齐审计，定义来源基线、滚动兼容基线和单次移植 commit 三层版本语义；按“直接跟进 / 语义移植 / 适配层吸收 / 暂不采纳”分类并判断 no-store/checkpoint 执行缝 | ⏸ | F0,U13；Channel 完成 CHN-U15 rollout/真实 smoke、CHN-U16、CHN-O9 与稳定浸泡；用户明确恢复从约 2026-04-24 本地同步点逐 commit 跟进 | 固定恢复同步时的 HEAD；同步区/反腐层边界清单；移植冲突预算；契约测试建议；给出继续 candidate、采用上游缝或向上游提交可合入重构的单一结论；审计不改运行行为 |
| EIM-F6 | MR docs + resolver PoC | 冻结 MCP client/server 依赖拓扑：复现 FastMCP 3 的 `mcp<2` 与 MCP SDK 2 冲突，审计顶层 `mcp/` 同名边界，并在独立 runtime、全根协同 beta、等待 stable 三案中决策 | ✅ | F2 | 用户确认当前无生产 FastMCP 3 服务，选择单根环境原子升级；exact pin `fastmcp==4.0.0b2`、`mcp==2.0.0`；本地 `mcp/` 继续无 `__init__.py` 且入口保持文件路径；F3/F7/F8 因 import/依赖原子性同提交落地 |
| EIM-F7 | MR | 执行 F6 选定的单根 FastMCP 4 / MCP SDK 2 运行时边界 | ✅ | F6 | 根 lock 确定解析为 FastMCP/slim 4.0.0b2、MCP/mcp-types 2.0.0、sse-starlette 3.4.8；启动、SSE、HTTP、tools/list/call 和结构化结果全绿；未引入身份功能 |
| EIM-F8 | MR MCP server | 将 inbound MultiRAG RAG MCP Server 升到 `2026-07-28` modern era，同时保留受门禁控制的 legacy 兼容 | ✅ | F2,F7 | 真实跨进程 `server/discover`、`Mcp-Method/Mcp-Name`、无 session、structured result 全绿；隔离 FastMCP 3 legacy Client/Server 路径保留；未引入 Principal/scope/EMA |
| EIM-F9 | 两仓 protocol compatibility | 按 MCP SDK 2 官方枚举收紧协议版本边界：区分 SDK supported / 项目 verified / production allowed；所有已发布 handshake revision 使用官方 `legacy` 协商且未知版本 fail closed；扩展双方向真实进程矩阵并锁定 A5 modern 精确版本、legacy 精确 era | ✅ | F2,F3,F8,A5 | SDK 枚举快照与未来版本 review ratchet；`2024-11-05`、`2025-03-26`、`2025-06-18`、`2025-11-25`、`2026-07-28` 双方向 list/call/协商证据；未知版本拒绝；最老/latest legacy/modern 风险分层；A5 全版本分类、无 bearer/header 串线；两仓完整门禁。FastMCP b3 升级、配置 schema 与真实 rollout 未混入本项 |
| EIM-F10 | 两仓 runtime | FastMCP 4.0.0b2 → 4.0.0b3 独立版本升级；MCP SDK 保持 2.0.0 | ✅ | F9 | exact b3 与 `uncalled-for` 0.4 lock；复用 b3 `Depends`/`CallArgument`；mount/proxy/auth/MRTR/contract 无漂移；22 格真实协议矩阵与两仓完整门禁；不夹带身份或 rollout |

F1/F3/F4/F7/F8 禁止携带身份功能。F2 只是 characterization/兼容矩阵，不得修改根 `pyproject.toml`
或 `uv.lock`；F6 只做依赖拓扑决策和可解析 PoC，F7 才实施选定边界。F5 是只读决策任务，
长期 upstream-first 原则不变，但当前不是近期任务；
只有上述稳定性闸门完成且用户恢复逐 commit 同步后才解除挂起。F5 不得顺手实现 Canvas runtime 或
启动 O4。若升级或移植审计失败，记录 `🚫` 和上游 issue，不通过放宽门禁解决。

### EIM-F1 完成边界与 I4 交接

- 根依赖下界和 lock 已对齐 `lark-oapi==1.7.2`；本任务只升级官方 SDK 并固定兼容契约，不新增
  `FeishuEnterpriseIdentityProvider`、目录 cache、身份写入、Principal 或 Channel transport 迁移。
- `tests/fixtures/eim_f1/contact_v3/get_user_success.json` 与
  `tests/unit/test_lark_oapi_contract.py` 固定 Contact V3 `GET /open-apis/contact/v3/users/:user_id` 的
  `user_id_type=open_id` request，以及 `GetUserResponse/User/UserStatus` typed response 白名单字段。
- 1.7.2 顶层 `lark_oapi` import 会安装 SDK 模块级 event loop；契约只接受“loop 存在但 idle、未运行、
  无 task、无新增 thread”。平台 control/provider/verification/identity 模块必须不加载 SDK，且在原本
  没有 loop 的进程中导入后仍没有 loop。该已知边界不能被写成“SDK 完全没有 import-time 副作用”。
- SDK `TokenManager` 有按 SDK cache key（自建应用 tenant token 当前以 `app_id` 分区）的本地 cache
  和提前过期，但 cache miss 路径没有
  single-flight。F1 不自己重写 token client；I4 必须在项目 Provider adapter 层按正确 account scope
  合并并发刷新，并用测试证明不会把 token 或刷新任务串到另一个 Provider Account。
- 完成证据：contract **7 passed**，广义 Feishu/Channel 定向 **101 passed**；`uv lock --check` 通过；
  `make verify` 的 Ruff format/check（1222 files）、7 import contracts、async DB gate、mypy 73 source
  files 全绿，unit **2012 passed in 30.95s**。F1 已解锁 I4，但没有提前实现 I4 运行时能力。

---

## 5. Phase I · MultiRAG 身份数据与服务

| ID | 仓库 | 任务 | 状态 | 依赖 | 主要锚点与完成条件 |
|---|---|---|:---:|---|---|
| EIM-I1 | MR | 让 `User` 支持 external-only：nullable email、`account_kind`、登录/找回密码兼容 | ✅ | F0 | `api/db/db_models.py::User`、auth/user APIs；存量迁移 + fresh DB；null email 不 500，不造假邮箱 |
| EIM-I2 | MR | 新增 provider tenant/account ownership、canonical identity、alias、enterprise subject、event receipt 六表与 Alembic | ✅ | I1 | [CONTRACTS §3](CONTRACTS.md#3-数据模型) 的固定单 Tenant、唯一/复合外键、RESTRICT、脱敏与安全回滚约束；并发 insert 真库测试；head `8f2c4d6e7a9b` |
| EIM-I2.1 | MR | Provider Account 去除 Channel 所有权；新增 tenant/provider-safe 一对一 `IdentityProviderChannelLink`，迁移旧关系且保留现有 ChannelSecret 归属 | ✅ | I2 | forward revision/单 head `9a3b5c7d8e0f`；account 可无 Channel，link 两端复合 FK + 双唯一 + RESTRICT；旧 account→link 无损 backfill；account/link 任一有数据则 downgrade fail closed；不宣称凭据已解耦 |
| EIM-I2.2 | CHN-O15 / MR | 修复存量库启动编排：Alembic 先安装父约束、model-first 后补缺表；全新库仍 create→stamp，并安全恢复一次失败启动留下的零行 partial schema | ✅ | I2.1,I6 | unit 顺序/失败短路；隔离真 PostgreSQL old schema→head；用户知情豁免备份后无 CASCADE 恢复；head 与新 API smoke |
| EIM-I3 | MR | `api/identity` contracts/repository/policy/service 骨架，三种 provisioning policy | ✅ | I2.1 | `ProviderContext + AliasKey` 单 SQL 权威快照，revision + scope marker/alias proof freshness；五个窄 port；定向 57 passed，完整 verify 1969 / integration 82 |
| EIM-I4 | MR | `FeishuEnterpriseIdentityProvider`：open_id -> user_id/status/employee_no，token/cache/限流；I4.1 修正 Auth live response 与阶段化错误码 | ✅ | F1,I3 | I4+F1 定向 118；credential 真 PG 1；production adapter live sandbox 三步通过；完整 verify/integration 全绿 |
| EIM-I5 | CHN-X19 / MR | default-disabled `FeishuEmployeeNumberResolver` + 可插拔 authority/SPI + 持久化回读后 Principal 提升 | ✅ | I4 | 五态闭合；同槽/跨用户冲突不覆盖；`UNAVAILABLE` 零写；Feishu 只证明 employee_no，不等于 OA workcode；无 I7/I8 freshness 或 rollout 声明 |
| EIM-I6 | MR | 权威 policy generation、`preprovisioned/link_only/jit` 原子事务、digest-only link grant 与首次绑定审计 | ✅ | I3,I4 | domain/model unit 143；四个 identity 真 PG 面 84；verify unit 2188；integration 128；无显示字段匹配/双 User merge |
| EIM-I6.1 | CHN-X17 / MR | 经验证的企业连接 onboarding：复用加密 Channel 凭据验证 Auth/Tenant ownership，原子创建 Provider Tenant/Account/Link/Policy，并提供独立 Identity HMAC keyring 与受控 CLI | ✅ | I2.1,I4,I6,C2 | 双 Channel live dry-run 同企业；apply 为 1/2/1/2 且两次重放零 action；六张用户身份 sidecar 与 User/Membership 不变；完整 verify 2316、integration 159、smoke 全绿；本任务本身不交付 C3/X7 |
| EIM-I7 | CHN-X21 / MR | Contact created/updated/deleted/scope 事件规范化、receipt 幂等、cache/revision 失效 | ✅ | I4 | managed-only capability；generation-scoped private API；原子 receipt/CAS；deleted→revoked、inactive update→inactive；scope/unknown user durable revision fence；不枚举全员 |
| EIM-I8 | CHN-X22 / MR | 已链接活跃用户兜底 reconciliation、identity health、管理员可观测性 | 🔵 | I6,I7 | CHN-X22 本地 slice `✅`：default-disabled、无全员枚举、durable checkpoint/keyset/target proof、故障续跑与内部脱敏 snapshot；public admin route、风险感知纯本地 fast path 与 rollout deferred |
| EIM-I9 | MR + web | 网页飞书登录基础层（EIM-ADR-29）：会话按 User.id、App 范围登录身份与注册申请两表、start/complete/register/link、注册方式与组织白名单、后台配置与审批队列；之后是新登录页（P2）、企业连接路由（P3）与客户端内免登（P4） | 🔵 | I1,I6 | P0 会话主体 `82f5ae96`；P1 后端见变更日志，已用企业自建测试应用完成真实飞书验收；P2 web（对话式登录页、回调页、登录方式、登录与注册后台）已实现；P3 企业连接路由（后台按连接开启、I6 按登录身份绑定、每次登录查通讯录）已实现，已用企业自建测试应用完成真实飞书验收（见变更日志）；P4 客户端内免登（`tt.requestAccess`）已实现，尚未在飞书客户端内实测；不按邮箱认人。审批界面与 EIM-U2 的身份管理 UI 有重叠，合并设计 |

### EIM-I1 开工简报

- 先全库搜索 `User.email` 的非空假设、密码登录、注册、找回密码、管理员和序列化路径。
- migration 先加 nullable/account_kind，再改业务代码；不要把外部用户伪装成已认证本地密码用户。
- 对现有用户的 backfill 必须确定且可回滚；PostgreSQL unique nullable 行为用真库验证。

### EIM-I2 开工简报

- 先实现模型和迁移，再 repository；不要让 ORM `create_all` 掩盖缺失 Alembic。
- 首期用 `provider tenant ownership` 机器强制 `(provider, provider_tenant_key) -> exactly one
  tenant_id`；I2 当时以 account 直接引用 Channel 逐级固定到同一 Tenant，I2.1 再把该关系迁为显式
  tenant/provider-safe link。未来集团多 Tenant 不预埋动态路由旁路，必须不同安装实例并另走
  ADR/schema 迁移。
- 用两个并发 AsyncSession 模拟相同 open_id 首次解析，证明唯一约束而非应用层先查后插承担最终保护。
- enterprise subject/API/log 默认脱敏；JSONB attributes 只能白名单写入。
- I2 是 MultiRAG 身份持久化，不 import FastMCP；后续 A7/P3 的 MCP 暴露继续优先复用 FastMCP 4
  auth、AccessToken 和 list/call middleware，不把领域 identity/Principal 改造成框架类型。

### EIM-I2.1 开工简报

- 不重写已提交的 I2 revision；用 `9a3b5c7d8e0f` 加法式迁移把旧 account `channel_id` backfill 为
  显式 link，再删除旧列。model-first 近似 schema、跨 Tenant/Provider link、缺失 backfill 或无法
  无损 downgrade 都 fail closed；当前 downgrade 仅允许 account/link 两表都为空。
- Provider Account 是可独立创建的企业连接；首期 link 同时 `UNIQUE(provider_account_id)` 和
  `UNIQUE(channel_id)`。普通路径不得 unlink/rebind；未来一对多必须先迁移 credential ownership。
- 飞书 Secret 仍位于 `ChannelSecret`。I4 在通用 Provider credential vault 前只能沿唯一 link 精确
  获取，不能按 `app_id` 猜测；无 Channel 的 account 只能 onboarding/pending，不能调用 Provider API。
- `CustomerOrganization` 仅进入目标架构，首期与 Tenant 1:1，不落表/claim/API。MCP/FastMCP 不拥有
  该领域 schema；本轮也不为假想 RAGFlow Git 冲突搬移模型，真实上游提交仍按
  `port-ragflow-commit` Skill 语义移植。

### EIM-I3 开工简报

- 当前实现的 identity core 只接受服务端构造的 `ProviderContext + AliasKey`，没有 `channel_id`、飞书
  SDK、FastMCP 或 Channel import。`IdentityService` 只依赖 `IdentityLookupRepository`；repository
  用一条 SQL 返回 account + alias/canonical identity + live `User/UserTenant` 快照。返回 `None` 只表示
  Provider Context 无效；有效 account 下 alias 缺失用 `snapshot.identity=None` 明确表达，不能混成同一
  “not found”。
- `preprovisioned/link_only/jit` 只返回 verification-gated action plan，不在 I3 创建 `User/UserTenant`、
  写 link、调用 Contact、激活 identity 或构造 Principal。真正 Provider 验证属于 I4，开户/绑定事务
  属于 I6，Principal 属于 P1/C3。
- `ProviderContext` 同时携 account revision 与 `provider_account_last_scope_change_at`；read query 精确
  匹配二者并投影 `alias_verified_at`。旧 alias proof 早于最新 scope marker 时结果要求 Provider 重验；
  conflict/revoked 终态仍优先返回各自结果且不提示可重验，不能被 freshness 掩盖。
- 写命令都携带完整 `ProviderContext`，repository 先锁 Provider Account 并复核 revision + scope marker，
  再从权威 account 派生 tenant/provider scope。ordinary mutation 只允许 pending identity insert 和
  单向收紧状态 CAS；verified identity mutation 独占 alias 新建/刷新与显式 activation；provider-account
  control 独占 health/scope/event marker CAS；ownership 仍独立且只暴露两个 verified insert。
- alias proof 早于 scope marker 时写入拒绝；比现有 proof 更旧的时间不得倒退 alias `verified_at`。
  account health CAS 中省略的时间字段保留原值，显式 scope/event 时间只能单调前进；所有 Core
  INSERT/UPDATE 显式写 BaseModel 审计时间。`conflict/revoked` 是终态。
- lookup、三种 write/control capability 与 ownership ports 相互分离，普通 service 只拿 lookup。所有
  协议都没有 generic CRUD、commit/rollback/delete、Channel unlink/rebind；事务边界由调用方拥有。
  结构/长度/attributes allowlist 在 SQL 前校验，SQLAlchemy/driver 异常统一脱敏为稳定 repository code。
- 完成证据：领域 unit **40 passed**、真 PostgreSQL repository **17 passed**，合计定向 **57 passed**；
  repository + identity schema 连续真库 **40 passed**；`make verify` 全绿（Ruff format/check、**7** 条
  import contracts、async gate、mypy **71 files**、unit **1969 passed in 28.85s**）；
  `REQUIRE_SERVICES=1 make integration` **82 passed in 12.48s**。I3/P1/F1/I4.1/I6 均已完成。

### EIM-I4.1 完成边界

- 已新增框架无关 `api.identity.providers` 边界：
  `FeishuEnterpriseIdentityProvider.resolve()/refresh()/invalidate()` 只消费服务端
  `ProviderContext`、外部 assertion 和 credential port，不依赖 Channel、FastMCP、数据库模型或
  Principal。
- 官方 `lark-oapi==1.7.2` 按需加载；预期调用顺序为 Auth V3
  `tenant_access_token.ainternal()` -> Tenant V2 `tenant.aquery()` 精确验证 `tenant_key` ->
  Contact V3 `user.aget()`。Tenant/Contact 显式传递 project-scoped token，不走 SDK 同步、
  `app_id` 全局 cache 的 `TokenManager` cold path。三个 endpoint 的 request/resource/async transport
  继续使用官方 generated SDK，Tenant V2/Contact V3 的 nested body 保持 typed model；Auth V3 因
  generated model 与 live wire 不一致，顶层 token/expire 由项目 strict adapter 有界解析后再投影为
  framework-neutral domain DTO。未重写 HTTP client/签名。
- 真实响应复核发现 1.7.2 生成的 `InternalTenantAccessTokenResponse` 只声明 `data` body，原
  production adapter 也从 `response.data` 取 token；但 live Auth V3 成功响应把
  `tenant_access_token/expire` 放在顶层。I4.1 已在不重写 SDK transport/签名的前提下兼容并严格
  校验该 live shape。
- 2026-12-08 起（EIM-ADR-30），三个调用改由 `FeishuOpenApiDirectoryClient` 直接用 httpx 发出，API
  进程不再加载 `lark-oapi`；上面两条记录的是 I4.1 当时走 SDK 的实现。
- 临时 credential composition 位于 `api.identity_adapters.channel_credentials`；它从精确
  Provider Account 出发，沿唯一 tenant/provider-safe link 读取 Channel 公开 `app_id/domain`，
  再用注入的 `SecretStore` 解密 `ChannelSecret`。缺失/多条/跨 scope/停用/污染明文/解密失败
  全部稳定映射为 `IDENTITY_PROVIDER_CREDENTIAL_UNAVAILABLE`，不按 `app_id` 猜测。
- token 和 directory result 的 cache/single-flight key 绑定 account id + revision + scope marker +
  `ChannelSecret.version` + Feishu/Lark domain。token 最多 512 项、identity 最多 2048 项、全局
  distinct in-flight 最多 512；正向/NOT_FOUND·NOT_IN_SCOPE·INACTIVE 负向 TTL 分别为
  300/30 秒，token 在 Provider expiry 前 600 秒过期。同 key cold miss 折叠，等待者取消
  不取消共享 producer，失败不缓存并释放 slot；跨 account/generation/domain 绝不共享。
- Contact 按 account 限制为 15 calls/s，最长排队 2 秒；容量或排队耗尽、timeout、transport
  失败都 fail closed 为可重试 `IDENTITY_PROVIDER_UNAVAILABLE`。scope/不可见、inactive、
  assertion/tenant/link conflict 保持独立稳定分类；五个 status primitive 全部必须是真
  `bool`，只有 activated 且未 frozen/resigned/exited/unjoin 才是 active。
- SDK response 只投影 `user_id/open_id/union_id/employee_no/display_name/status`；空的可选
  `employee_no/display_name` 归一为 `None`。完整 SDK model、raw response、token、Secret 与
  任何真实个人信息均不进入 domain repr、日志或持久化。
- Auth/Tenant/Contact 三个 endpoint 都必须同时保留 HTTP status 与业务 code；即使 code 为 0，
  非 2xx HTTP envelope 仍按失败处理。业务码必须按 endpoint stage 解释，不能全局复用：
  `10003` 不是 credential code；Auth credential mismatch 当前以 `10015/20002` 分类。
  Auth/Tenant 控制面任何 403/404 都不得伪装成 identity `NOT_IN_SCOPE/NOT_FOUND` 并进入开户/JIT。
- 旧 sandbox 的 Python 源码和 credential 共用 stdin，导致脚本实际读到空参数；该记录全部
  作废，也不能用于 credential 错误码分类。新的有效直连 sandbox
  使用真实非空参数，Auth V3、Tenant V2、Contact V3 均为 HTTP 200/code 0，tenant 精确匹配且
  用户为 active；只保留这些布尔/状态证据，没有 credential、token、tenant/user ID 或个人字段落盘。
  修正后的 production adapter sandbox 也完成 Auth V3 HTTP 200/code 0/token present/expiry valid、
  Tenant V2 HTTP 200/code 0/tenant present且匹配、Contact V3 HTTP 200/code 0/user present/open_id
  匹配/stable user id present/activated true 且 frozen/resigned/exited/unjoin 全 false；同样无原始
  标识、PII、Secret 或 token 落盘。
- 完成证据：广义 I4+F1 定向 **118 passed in 5.29s**；Channel credential 真 PostgreSQL
  **1 passed in 0.76s**；`REQUIRE_SERVICES=1 make integration` **84 passed in 12.52s**；
  `make verify` 全绿（Ruff format **1234 files**、Ruff check、7 import contracts、async gate、
  mypy **78 files**、unit **2123 passed in 34.53s**）。
- I4 不新增明文配置或 token 数据库表，不持久化首次 tenant ownership，不写
  ExternalIdentity/Alias/User/UserTenant，不实现 I5/I6/I7/C3/Principal 传播。

### EIM-I5 / CHN-X19 完成边界

- 新增 framework-neutral `api.identity.enterprise_subjects`：声明式 authority、五态 result、窄 resolver/
  repository/service ports；通用 service 不 import Channel、FastMCP 或飞书 SDK，也不含客户/vendor
  `if/else`。
- 内建 `FeishuEmployeeNumberResolver` 只消费当前 I4 `ProviderIdentity`：subject type 为
  `employee_no`、issuer 为 `feishu_contact`、issuer tenant 为 provider tenant、proof time 为 I4
  `verified_at`；逐字保留值，不 trim/补零/改大小写，不推断 `workcode/talent_id`，不伪造
  `source_revision`。
- resolver 调用在事务外；repository 每次自开短 async transaction，以唯一约束、确定性 advisory lock
  与行锁收敛。`RESOLVED` evidence 必须从持久化回读重建；同槽换值或跨 user/slot 占用进入 conflict，
  negative 只单向收紧，陈旧 proof 不倒退/复活；`UNAVAILABLE` 与持久层异常零写。
- `identity.enterprise_subject_resolution` 默认关闭。关闭时 C3 维持原 `DIRECTORY_VERIFIED` 且零新写；
  开启后 `NOT_FOUND/UNAVAILABLE` 允许普通 RAG directory-only、subject-required 工具拒绝，
  `AMBIGUOUS/INACTIVE` 拒绝本次 linked execution，只有 persisted `RESOLVED` 可提升
  `ENTERPRISE_VERIFIED`。
- 并发冲突有短发现窗口：首个 claimant 可能先返回，后续冲突事务隔离行并使 subsequent readback
  不再返回 active subject；I5 没有 retroactive token revocation。
- 沿用 I2 既有 `EnterpriseSubjectLink` 表，无 migration。未实现真实 OA/HR adapter、leave wrapper、
  Contact event/freshness/reconciliation、公开 API/UI、配置启用、服务重启、部署或真实企业 subject live。
- 验证证据：resolver/service/Channel 定向 unit **87 passed**，subject repository + Channel 真
  PostgreSQL **10 passed**；`make verify` 全绿（8 条 import contracts、mypy **114 source files**、
  unit **2663 passed**）；`REQUIRE_SERVICES=1 make integration` **181 passed**；
  `make mcp-compat` **22/22 PASS**。未用先前 U15 live 或旧运行进程健康替代 I5 证据。

### EIM-I6 完成边界

- 新增每 Tenant 显式、revisioned 的权威 provisioning policy：mode + link code TTL（60～900 秒）
  只能由独立 admin port 首次创建/CAS 更新；无 delete/default，缺 policy fail closed。I3 plan 已携
  `provisioning_policy_revision`，P1 builder 拒绝把带 plan revision 的结果提升为 Principal。
- link code 使用 exact 24-byte/192-bit CSPRNG，raw code 只在签发结果返回一次且 `repr` 隐藏；数据库
  只存 domain-separated HMAC-SHA256 digest + key id、policy/account generation、target 与状态。
  新签发撤销同 account + target 旧 pending code，TTL 有 15 分钟数据库硬上限；猜错、过期、撤销、
  generation 变化与 target conflict 对外统一 `IDENTITY_LINK_REQUIRED`。
- `IdentityBindingEvent` 是 append-only 首次绑定证据，按 identity、link grant、keyed request digest
  去重；记录 `jit/preprovisioned/link_code`、policy revision、Provider proof 与 account-kind 变化，
  不记录 raw subject/alias/open_id/union_id、raw code 或 PII；复合外键所需的 server-owned account
  scope natural keys 仍落库并由 safe projection 隐藏。
- I6 application service 只接受 I3 plan + fresh I4 proof；proof 距锁后墙钟不得超过 5 分钟、不得晚于
  该墙钟或早于 scope marker。repository 每个完整 use-case 自开一个 async transaction，重新锁 policy/account
  generation；所有阻塞锁后用 PostgreSQL `clock_timestamp()` 重验 proof/code 并作为 write/consume/
  event 时间，再原子写 User/UserTenant/identity/alias/code/event；Provider 网络调用不在事务内。
- `preprovisioned` 只激活已有 pending identity/live membership，不开户；`link_only` target 只来自
  当前 authenticated Principal 创建的 grant；`jit` 只创建 external-only User + active
  `UserTenant(NORMAL)`。active membership partial unique 与全状态 reverse identity unique 是最终并发
  防线；inactive/conflict/revoked 不自动恢复。
- “显式 link”只把 ExternalIdentity 绑定到现有 User，并可能 local→hybrid；不合并两个 User，也不按
  name/email/mobile/employee_no 匹配。合法 display name 仅规范化/截为 100 字符展示；I6 不写
  EnterpriseSubject；“I5 未开始”是 I6 提交时的历史边界，后续 I5 仍为独立后置 use case。
- 本任务只交付 framework-neutral domain、schema/migration、async PostgreSQL repository/application
  transaction 与测试；不接 HTTP/UI、Channel/C3、Principal 传播、I7 事件或 FastMCP/of_mcp。
- 完成证据：domain/model unit **143 passed in 5.49s**；identity schema + provisioning schema + I3
  repository + I6 repository 真 PostgreSQL **84 passed in 7.80s**；`make verify` 全绿（Ruff format
  **1241 files**、Ruff check、**7** 条 import contracts，832 files/2611 dependencies、async DB gate、
  mypy **81 source files**、unit **2188 passed**）；强制 integration **128 passed in 16.40s**；
  Alembic 单 head `b4c6d8e0f2a4`；`git diff --check` 通过；current-tree 安全终审无 blocker。

### EIM-I7 / CHN-X21 完成边界

- 只有 generation-scoped preflight 广告 `identity_event_receipt=true`，且 managed transport 实现
  `IdentityEventChannel` capability 时，才会在 `start()` 前安装 handler；当前 Feishu 因此注册四个
  Contact V3 processor。旧响应缺字段、404/超时与 demo/legacy 均不安装 handler；本任务未改配置、
  未替管理员在飞书后台订阅，也未 rollout。
- worker 只规范化 allowlist 事件 header 与 `open_id/user_id/union_id/status`，不转发姓名、邮箱、手机、
  部门或 scope 用户列表。private DTO 有界、`extra="forbid"`、identifier 与 observed proof 均 repr 隐藏；
  body 不接受 MultiRAG tenant/account authority。`event_id` 同时作为 ASCII-visible
  `Idempotency-Key`，HTTP body 最大 4 KiB，成功、duplicate 与 durable terminal failure 都只返回
  no-store 204；只有未提交的瞬时失败才要求 Provider 重试。
- API 先非锁读 binding 定位 Channel，再按
  `Channel → Tenant → ProviderTenant/Account+Link → Binding → receipt → Alias/ExternalIdentity`
  锁序重新验证 generation/enabled/provider，以及 DB authority 与 event header 的 app/tenant proof。
  合法 binding/channel 但零 link 是 204 NO_LINK、零 receipt/零 mutation；多 link、dangling 或跨 scope
  fail closed。
- receipt 用 PostgreSQL `INSERT ... ON CONFLICT DO NOTHING RETURNING` 原子 claim；claim、identity/account
  CAS 与 succeeded/failed receipt 位于同一事务，瞬时失败整体 rollback。account `identity_revision` 是
  跨 API 进程 correctness fence，provider cache invalidation 只在 commit 后加速，失败不回滚已提交事件。
  identity conflict 会持久化原始 safe error、bump 一次并 ACK；重放保留该 code，不泛化且不重复 mutation。
- user stale floor 取该 identity 的 `verified_at/last_seen_at/已成功 linked receipt event_at` 最大值，
  不使用全局 account marker 阻挡其他用户；旧 distinct user/scope event 记 succeeded/STALE 且不 bump。
  unknown created/updated 不 JIT 但仍 bump negative-cache fence。updated 只可收紧为 `inactive`，deleted
  只可收紧为终态 `revoked`；created/active update 不激活，reactivation 独立后置。scope 只推进 account
  revision/marker，不枚举用户；锁后 DB 时钟拒绝超过 5 分钟的未来事件，不设置全局旧事件年龄丢弃。
- I7 只完成事件失效与 durable fence；I8 reconciliation、可配置 freshness/纯本地快速路径、管理员
  可观测、真实后台订阅、API/worker 重启、staging/live 与 production rollout 均不在本任务。

### EIM-I8 / CHN-X22 当前完成边界（CHN-X22 本地 slice `✅`；EIM-I8 保持 `🔵`）

- runtime 默认关闭；disabled API lifespan 不读取 DB lifecycle、不构造 secret/provider，也不暴露 HTTP
  operation。启用时每个 API 进程只有一个串行 worker，多进程通过 PostgreSQL lease 协调；未改配置
  默认值、未迁移真实环境、未重启或 rollout。
- seed 只从本地 Provider Account 建 checkpoint；target keyset 只选择 account alias 存在、canonical
  identity 为 active `user_id`、User 与 `UserTenant(owner/admin/normal)` 均 active、且 `last_seen_at`
  落在近期窗口的已链接主体。不会调用飞书 list/page API，也不枚举部门或全员。
- per-account checkpoint 保存 cycle cursor/计数/health/lease，per-account×identity target 保存 account
  revision、scope marker、identity revision、proof 与 NOT_FOUND 确认状态。claim/apply 都是短事务；
  Provider I/O 完全在事务外，所有可能阻塞的行锁取得后再读 PostgreSQL wall clock 验 lease/fence；
  `NOT_FOUND` 确认也只用 DB clock，pending 到期重验 active window，Tenant 禁用在 claim/apply 两段
  都闭合 lease/cycle 并拒绝 canonical 写入。
- Feishu `reconcile()` 绕过 identity result cache、复用同一进程 provider/token runtime，并使用独立的
  per-account 1 call/s 低优先级 limiter；credential/KMS/token/tenant/limiter/Contact 全链路受
  `min(lease remaining, configured lease)-safety margin` 约束（默认 `60-5=55s`）。`RESOLVED` 只前移 proof/identity revision，绝不刷新
  `last_seen_at`；`INACTIVE` 单向收紧；`NOT_FOUND` 至少跨确认窗口二次命中才可收紧；
  `NOT_IN_SCOPE` 不收紧 canonical identity；`UNAVAILABLE` 零 identity 写并按有界退避续跑。
- 每周期收紧数量有 circuit breaker；只有完整、处理过 target 且零 error 的 clean cycle 才可把 account
  health 恢复 healthy。repository 提供 tenant-filtered admin snapshot；其中 repr-hidden stable opaque
  `account_ref` 是 domain-separated SHA-256 对 tenant ID + 随机 provider account ID 取 128-bit 截断的
  诊断引用，不是 authority，且不返回 raw checkpoint/account ID、provider tenant/natural key 或
  employee ID。当前没有 public admin route。风险感知 freshness policy 与 C3 纯本地 fast path 仍
  fail closed，因此整个 EIM-I8 不改为 `✅`。

---

## 6. Phase C · Channel 身份契约

| ID | CHN ID | 仓库 | 任务 | 状态 | 依赖 | 完成条件 |
|---|---|---|---|:---:|---|---|
| EIM-C1 | CHN-X5 | MR | private command tolerate 新 `ExternalIdentityAssertion`，仍读 legacy subject | ✅ | F0 | extra-forbid 兼容测试；C1 前 producer 等价 legacy shape -> 新 API 活体通过；更新 Channel CONTRACT |
| EIM-C2 | CHN-X6 | MR | Feishu worker emit tenant_key + 全部 ID；execution 仍不消费 identity 并保留 legacy 字段 | ✅ | C1 | 新 worker -> 新 API；缺字段/重复 kind 拒绝；重启与部署证据 |
| EIM-C3 | CHN-X7 | MR | execution 调 IdentityService，把 verified user 提升为 `TrustedChannelContext.principal_id`/Principal | ✅ | C2,I6,P1 | claim 后 authority→I3→I4→I6→final I3→P1；外部 subject 永不直通，owner-aware session/target 隔离与 full-window tombstone 已覆盖；新 API smoke 与双 account 真实私聊 live 已完成 |
| EIM-C4 | CHN-X8 | MR | 所有 runner 升级后删除 legacy `ChannelActor.subject` | ⬜ | C3 + deployment soak | tolerate/emit/remove 第四步；先 API 后 supervisor；日志无 extra_forbidden |
| EIM-C5 | CHN-P14 | MR | 对官方 `lark-channel-sdk` 做 transport PoC；门禁全过才切换，失败则保留现有实现 | ⬜ | C4,F1 | 身份字段无损；公开生命周期；去重、卡片、长连接、凭据日志、回滚实测；audit 后才 strict |

C1 已完成 pure consumer/tolerate；C2 在此兼容面上完成 producer/emit。飞书 adapter 现在要求事件
header `tenant_key` 与 sender `open_id`，保留所有存在的 `user_id/union_id`；sender tenant 有值时必须
与 header tenant 一致，header app 有值时只与本地配置账户核对且绝不进入 assertion。transport-neutral
`IncomingIdentityAssertion` 经 Bridge、regenerate 与 runtime client 进入 `ChannelActor.identity`；legacy
`provider/subject/conversation` 仍必填，其中 subject 继续固定为 `open_id`，无 identity 的旧 dump/request
保持不变。private API 继续 `extra="forbid"` 并拒绝 Tenant/Principal/Provider Account/app/role/scope/token
夹带，公开 `channel-api/v1` 不 bump。

C2 代码提交为 `896c582d`：定向 **104 passed in 2.03s**、独立兼容矩阵 **153 passed**、安全扫描
**0 findings**；`make verify` 全绿（**8** 条 import contracts、mypy **86 source files**、unit
**2265 passed in 37.20s**），`make smoke` 的 ping/healthz 六组件全绿。supervisor 于 10:08 按仓库脚本
重启，两个飞书 worker（generation 2/11）均 connected；约 10:10 的真实消息只留下脱敏结构证据
`identity_present=true`、tenant key present、identifier kinds 为 `open_id,user_id,union_id`、count 3，随后
private execution HTTP 200 并 `execution_completed`。最新 Canvas 记录仍为 `user_id=""`、
`exp_user_id=null`、errors 为空，10 张 EIM sidecar 均为零行。resolver 仍不 consume assertion、
`principal_id=None`；因此
C2 只完成 emit，未接 Contact/I3/I6、未建立数据库映射或 Principal。该句是 C2 完成时的历史边界；
C3/X7 后续已完成部署和真实飞书 live；本段只保留 C2 当时的历史边界。

### Channel 部署硬规则

`RuntimeBindingConfig`/command 都是 `extra="forbid"` 且 worker/supervisor 是长驻进程。每个半步
部署前读 Channel README 的 tolerate-then-emit 规则。C1/C2/C4 的活体验证不能只靠单测。

C3 不允许在 `binding_bridge.py` 里直接把 `message.sender_id` 填进 Principal；唯一合法路径是：

```text
server binding tenant + provider account + structured assertion
  -> EnterpriseIdentityService
  -> verified platform User/UserTenant
  -> Principal
```

C3 只在成功 claim 后执行这条链，并在进入 target 前完成 Principal promotion。linked event
逻辑上每次都做 I4（允许命中同 generation 的有界 cache），再按当前 I3 结果执行 I6 reverify 或
provision，最后 fresh I3 与 P1 精确绑定。NO_LINK 保留 legacy anonymous 行为；LINKED 的 assertion、
authority 或 proof 任一损坏都 fail closed。它只把 `principal_id` 用于 Dialog/Canvas owner 与会话隔离，
不会把 Principal 传播进 Agent/RAG/Memory/Workflow/MCP；后者仍属于 P2。

---

## 7. Phase P · Principal 与 MultiRAG 执行链

| ID | Channel ID | 仓库 | 任务 | 状态 | 依赖 | 完成条件 |
|---|---|---|---|:---:|---|---|
| EIM-P1 | — | MR | 扩展/统一 immutable Principal 与 AuthenticationContext，不把 ORM 对象带出请求 | ✅ | I3 | [CONTRACTS §4](CONTRACTS.md#4-identity-service-接口)；web/token auth 基线不回归 |
| EIM-P2 | CHN-X18 | MR | 把 C3 immutable Principal 从 Channel Execution 显式传入 Dialog/Canvas Graph、Agent/RAG/Memory/Canvas workflow 与 MCP call context seam；按 tenant + platform user 隔离 | ✅ | P1,C3 | `api.identity.run_context.RunContext`、Channel target driver、Canvas Graph 构造、Memory component/service 与 MCP instance-local call context 已接线；LINKED 不再用 `principal_id or ""` 静默匿名，NO_LINK 保留显式 legacy；未签 token、未取 credential、未发 bearer |
| EIM-P3 | — | MR | MCP request-scoped credential provider；按 Principal/resource/scope 获取 token | ✅ | P2,F3,A2,A4 | `api.identity.mcp_delegation` 消费 A4 secure snapshot + MR grant snapshot；`RunContext` 绑定 published Canvas agent/revision，`MCPToolBinding` 分离 alias/canonical name；SDK 2 operation-scoped `httpx2.Auth` 每逻辑调用新 token/JTI。cache key 绑定 principal/tenant/agent+revision/server/resource/canonical tool/scope/policy+grant revision/generation，只缓存 grant/scope decision，assurance 每次重验；默认 disabled，未 rollout |
| EIM-P4 | CHN-X23 | MR + of_mcp contract | P3 按资源条件签发严格四字段 `provider_identity`，保留平台 `sub`；A4 format 3 policy 用 exact Provider coordinates 申请该 claim | ✅ | P3,C3,I4,A4 | Channel event + Contact V3 + final I3 证明绑定 `VerifiedProviderIdentity`；issuer 仅对显式 resource allowlist 投影；P3 接受 format 2/3 且 exact-match 当前 Principal；A1 v2 跨仓语料覆盖 access/internal actor 保真与畸形拒绝；默认 disabled、未 rollout |

P1 已完成现有消费方审计：唯一 owner 是 `api.identity.principal.Principal`，
`api.utils.api_utils.Principal` 只是同一 class object 的兼容 re-export，存量 route import 迁完即删。
legacy Web/API 只活查 personal OWNER context，不代表一般多 Tenant 选择；C3/P2、A2/P3/A7
继续按独立任务验收。

P2/CHN-X18 已完成：`TrustedChannelContext.principal` 在 target executor 构造 frozen、repr-safe 的
`RunContext`，并在 `Graph.load()` 前进入 Dialog/Canvas、Agent、RAG/Memory、Canvas component workflow
和 MCP instance-local call context seam。LINKED 的 session/Memory user key 只取
`Principal.platform_user_id`，Memory ID 同时校验 tenant；DSL/模型输入不能覆盖服务端主体。

本步没有修改飞书 wire、C3 authority/I3-I6/P1 proof 链，没有删除 NO_LINK legacy，也没有签发 token、获取
request-scoped credential、不发送 bearer；这些仍属于 C4 与 A2/P3。这里的 Workflow 专指 Channel
当前实际运行的 Canvas Graph/component workflow，不顺手改独立 `workflow/`、`workflow_v2/` 或
`api.run_platform`。CHN-O9 可并行补 binding 级可观测，不构成 P2 前置；C4/CHN-X8 只有在全部 runner
升级并完成 deployment soak 后才能删除 legacy `subject`。

---

## 8. Phase A · MCP 认证与授权

| ID | 仓库 | 任务 | 状态 | 依赖 | 完成条件 |
|---|---|---|:---:|---|---|
| EIM-A1 | 两仓测试/文档 | 固定 `mcp_access`/`mcp_internal_actor` claims、ES256 test JWKS、语言中立 corpus 和正反 vectors | ✅ | F3,F4 | PyJWT/joserfc 独立解析同一固定 token 并得到相同 normalized claims/稳定错误类；cross-profile、aud/kid/JOSE/time/scope/privacy 全覆盖；两仓 corpus 摘要一致；无真实 Secret |
| EIM-A2 | MR | issuer 模块、KMS/file key provider、JWKS、短 token 签发和轮换 | ✅ | A1,P2 | scopes 取交集；audience 固定；5 分钟；private key 不入 DB/log；轮换测试 |
| EIM-A3 | of_mcp | gateway protected-resource metadata、WWW-Authenticate、JWT/JWKS + strict profile verifier | ✅ | A1,F4 | `RemoteAuthProvider`/自定义 verifier 组合；认证层 401 与 verifier 故障 503 分层；保留可测 403 seam、真实工具级 403 交给 A4；issuer/resource/JOSE/claims/clock/profile 全验；A3 handoff 保持 local/secure loopback；无 auth 绕过路由 |
| EIM-A4 | of_mcp | immutable Principal dependency、service scope enforcement、tool visibility/step-up | ✅ | A3 | A1 verified claims 独立投影为 immutable Principal；post-assembly canonical tool registry 完整覆盖并生成带 `policy_revision` 的确定性快照；outer HTTP 403 preflight + inner `tools/list` filter/`tools/call` 执行前重验；scope/tenant/assurance 分层且 domain/core 不 import FastMCP；external business resolver 与 `auth_time` freshness 明确保留为 future seam；local/secure 继续 loopback |
| EIM-A5 | of_mcp | proxy `mcp_internal_actor` 换发，mount/proxy Principal 与授权等价 | ✅ | A4,P3 | 独立 issuer/keyset/service audience；scope/TTL attenuation；外部 token/header 不透传；逐逻辑调用新 bearer/client；精确镜像 modern/legacy protocol era；内建 raw catalog cache 后逐请求授权；两形态成功/拒绝/audit 等价 |
| EIM-A6 | of_mcp | auth audit、OTel、jti 高风险重放防护、指标和脱敏 | 🔵 | A4 | **phase 1 已落**：显式 effect/replay policy、canonical runtime revision、冻结 audit schema、原子 replay coordinator、OTel API 和 A4 最终 allow 后执行边界；A5 已把 `parent_jti_hash` 纳入 audit v2；**durable backend 已落**（of_mcp `46de58d`：PostgreSQL 跨实例原子 claim、append-only audit ledger、migration head `0001_a6_security_ledger`，49 条真实 PostgreSQL 测试刻意不 skip）；fingerprint HMAC key 已是 active-first ring、支持例行轮换（`f0332c9`），identity HMAC key 刻意单把不轮换；OTel SDK/OTLP exporter 与**入站** W3C traceparent 已落（`9356c7c`，审计 trace_id 现在等于上游 trace id）；**跨仓 trace 已闭环、跨仓验收已完成**（2026-08-27：MultiRAG 出站由官方 MCP SDK 2 自己注入，MultiRAG 侧零代码改动；真实 P3 bearer 在真实 PostgreSQL 台账上跑通 409/403/**重启后仍 409**，落库审计 trace_id 等于 MultiRAG 侧 span trace id，证据见 TESTING_SECURITY §3.7）；EIM-O5 又以真实飞书 p2p + 显式 simulator 完成 loopback JWKS CA、Gateway TLS、fresh form/terminal、跨仓 trace/A6 ledger 与 write-zero 纵切；**尚欠完成门禁**：HMAC 与 ES256 key 的 KMS 托管与生成、企业 PKI/DNS、collector 部署、M3/M4 业务幂等与结果查询、remote-release 演练；审计无 token/PII，高风险重复/冲突 fail closed |
| EIM-A7 | MR MCP server | 把 inbound MultiRAG MCP 变成独立 OAuth Resource Server：protected-resource metadata、audience、scope、Principal 和工具可见性 | ⬜ | F8,A1,P1 | inbound/outbound resource 与 bearer 不复用；401/403/WWW-Authenticate 标准化；`tools/list` 与 direct call 均授权；dataset/tenant 隔离；legacy API-key 仅按明确迁移门禁保留 |
| EIM-A8 | 两仓架构/PoC | 企业托管与多 issuer 采用闸门：有真实企业 IdP/外部 MCP client 需求时评估 EMA + ID-JAG；FastMCP MultiAuth 只作为组合实现候选；Horizon 只作托管平台 build-vs-buy | ⏸ | A2,A4,A7 + 真实需求 | ADR/威胁模型区分标准、扩展、框架实现和托管产品；EMA fixture 使用真实形状的 IdP assertion，不伪造飞书事件；首期短时 issuer/resource-token 路径不回归；无需求不引入依赖或平台锁定 |

### EIM-A1 test vectors

使用明确的 test-only P-256 key/JWKS 生成并提交**固定 token bytes**；测试只读 corpus，不在断言时
重新签发。`manifest.json` 固定 validation time、30 秒 clock skew、4096 bytes 上限、两个 profile、
resources、scope registry，以及分层的 `cases`、`issuance_policy_cases`、
`delegation_cases`。Resource Server token 校验、MultiRAG signer policy 与 gateway delegation policy
分别断言，不能把“拒绝签发/拒绝换发”伪装成伪造 token 后的 401。

正向至少包括：

- 合法 `mcp_access`，以及带多个合法已登记 scope 的 token；
- 普通低风险 token 不带 `enterprise_subject`；需要业务主体的 token 使用
  `{type, issuer, subject, tenant}` 最小结构；同一无主体 token 调要求 assurance 的工具时在授权层
  返回 403 `enterprise_subject_required` 且不发 scope challenge，不能在认证层误报 401；
- old/new `kid` 在轮换重叠期都能验证；
- `mcp_internal_actor` 顶层 `sub` 保持用户，`act.sub` 为 gateway workload，并带
  `parent_jti_hash`、service audience、trace 和 scope attenuation。

JOSE/JWKS 负向至少包括：

- 缺失/错误 `typ`，缺失/未知 `kid`，`alg=none`、算法混淆、错误 `kty/crv/use/alg`；
- 重复 `kid`、JWKS 私钥参数、`jku/x5u/jwk`、未知 critical header；
- header/payload/signature 篡改，malformed compact JWT/Base64/JSON，超长 token。

时间/claims/scope 至少包括：

- expired、not-yet-valid、未来 `iat`、`exp<=iat`、超过 profile TTL；
- wrong issuer、wrong audience、尾斜杠 audience、必需 claim 缺失/空值/
  类型错误、多 audience；
- malformed、重复、未知 scope；合法额外 scope 必须仍通过认证，缺工具所需 scope 必须进入
  403 `insufficient_scope` 而不是 401；
- 有效 token 的 wrong tenant 在授权层返回 403；缺失/畸形 tenant claim 才是 401。

`issuance_policy_cases` 必须证明 `open_id`/Provider 原始 ID 不能被请求为 `sub`，role/department/
Channel 内容不能被加入 claims，调用方声明的 tenant/scope 不能扩大服务端交集；这些情况由 signer
拒绝签发，不能伪装成 Resource Server 收到危险 token 后再返回 401。

cross-profile/resource 至少证明 Channel workload/assertion、MultiRAG inbound token、gateway
`mcp_access`、proxy `mcp_internal_actor` 和不同 proxy service audience 不能互换。gateway 必须拒绝
internal token，proxy service 必须拒绝 external gateway token，即使签名、用户和 scope 合法。
corpus 必须让同一份合法 `mcp_internal_actor` compact bytes 在目标 proxy 的 internal profile 下通过、
在 Gateway 的 access profile 下拒绝，不能用 malformed 或 hybrid token 代替这条 confused-deputy 边界。

fixture 中企业主体使用低熵重复占位值，避免 gitleaks；private key 若为生成器所需，只能作为明确的
test-only 资料保留，运行时 JWKS 只含 public parameters。corpus 不能包含姓名、邮箱、电话、员工号、
飞书/OA token、聊天/表单正文或真实 Secret。

### EIM-A1 corpus 与跨仓交付

- 两仓各自保存字节一致的 `manifest.json`/schema、`jwks/access.json`、
  `jwks/internal_actor.json`、`jwks/invalid/*.json`、`tokens/*.jwt` 和 `SHA256SUMS`；
  CI 不做 sibling import、网络下载或共享 verifier。
- canonical `scripts/generate_eim_a1_vectors.py` 使用 PEP 723 锁定依赖和 deterministic RFC 6979
  ES256，输出 token、manifest/schema、JWKS 与摘要；生成器只处理 test-only key，验证读取固定输出。
- MultiRAG 用显式 direct dev dependency `PyJWT[crypto]==2.13.0`；of_mcp 用显式 direct test
  dependency `joserfc==1.7.4`。两端都要叠加项目 profile oracle，不能把依赖库默认校验当完整契约。
- `validation_time` 是唯一测试时钟；底层库的 wall-clock `exp/nbf/iat` 校验须关闭，再由项目 oracle
  确定性执行。测试比较稳定错误码，不锁第三方异常文案。
- 初次交付按 of_mcp corpus/tests、MultiRAG 同一 corpus/tests/docs 的顺序完成。门禁未满足阶段
  ROADMAP 保持 `🔵`；清单中的跨仓 commit 可以写 `pending`，但 corpus 摘要必须从实际文件计算，
  禁止填写占位 hash 或猜测 SHA。本轮两仓门禁与字节一致性现已全部通过。
- 只有两仓各自完整 verify 全绿、corpus 文件集合与 SHA-256 一致，并在本页变更日志登记两个 commit
  和 corpus aggregate digest（`sha256(SHA256SUMS raw bytes)`）后，A1 才能改为 `✅`。A1 不添加
  生产 issuer/verifier、DB/JWKS route、Channel Principal、动态 Authorization 或 KMS。

最终冻结 corpus 为 **91 个文件：79 个 `cases` + 7 个
`issuance_policy_cases` + 5 个 `delegation_cases`**；`sha256(SHA256SUMS raw bytes)` 为
`59f82684aa06365f45623ce9bfad336d487f2c9351879266a6b2ab21bf8fe208`。两仓目录字节一致；
MultiRAG EIM-A1 定向测试 **96 passed**，完整 `make verify` 的 Ruff format/check、6 条 import
contracts、async DB gate、mypy 65 files 全绿，unit **1904 passed in 25.76s**；of_mcp 已 amend 为
`3e1d5ac`，定向 **100 passed**，完整 `uv run --locked ofmcp verify` **216 passed、2 existing
skipped**。A1 状态为 `✅`。

### EIM-A3/A4 装配边界

auth 属于 of_mcp root composition，不能加到 service `build_server(auth=...)`。公共 metadata、
受保护的 MCP endpoint、最小健康端点和只由 verifier 访问的 issuer JWKS trust source 必须逐条列出，
不得用“一律放行 health”掩盖 service 缺失。

A3 已由 of_mcp `e4ab560` 完成：

- 新增独立 `ofmcp-auth` 平台包；production verifier 以 joserfc 做真实 ES256 验签，再执行 A1 冻结的
  `typ/kid/issuer/audience/time/max_ttl/token_use/claim/scope-registry/cross-profile` 严格规则，最后才
  投影为 FastMCP `AccessToken`；运行时代码不 import A1 测试 oracle。
- Gateway 用 FastMCP 4 `RemoteAuthProvider` 发布 RFC 9728 metadata 和 challenge，但用项目自定义
  bearer middleware 消除两个框架默认缺口：只在精确 `/mcp` 校验 Authorization，以及把 typed
  verifier outage 映射为 `503 verifier_unavailable` 而不是 500/401。
- JWKS trust source 是启动时冻结的固定 HTTPS URI；无重定向/环境代理、响应与 key 数有界。cache
  使用 last-known-good 的**新鲜**快照、原子全量替换、single-flight、每 `kid` 负缓存、跨未知 `kid`
  的全局 refresh cooldown 和负缓存条目硬上限；慢失败按请求完成时钟开始 backoff。没有新鲜可信
  snapshot 时 fail closed 为 503，不把过期 key 无限延寿；NaN/Infinity cache/timeout 配置在启动时拒绝。
- `local` profile 仍匿名；`secure` profile 缺 issuer/JWKS/resource 配置即
  fail-fast，只允许 mount，并显式关闭 scope registry 外的 hello。A5 完成 actor token 前，任何
  proxy 在 secure profile 下都拒绝装配。
- production profile/scope constants 与 A1 manifest 逐字段锁定，防止测试 corpus 与运行时信任词表
  单边漂移。
- A3 handoff 时 `local` 和 `secure` 都由 CLI 机器拒绝绑定非 loopback；`fastmcp.json` 固定 loopback，
  CLI 与 JSON 启动面同时启用 `host_origin_protection=auto`，覆盖 Host/Origin/DNS rebinding 防线。
  这条部署门禁在 A4 完成后仍保留，不能随工具授权落地而自动开放远程入口。
- Protected Resource Metadata 与 `/health/live`、`/health/ready` 是公开 route；health 只返回最小
  状态，公开/未知 route 上的 bearer 不触发 JWKS。除这些显式公开面外，业务入口固定为受保护的
  `/mcp`。
- A3 的 production `required_scopes=[]` 是安全边界，不是“无需 scope”：endpoint verifier 只判断
  token 是否属于当前 resource 和登记词表；若此处要求所有 enabled service scopes，会把合法的
  最小权限 token 错误拒绝。FastMCP global scope denial 的 403 seam 单独以 HTTP 测试钉住；真实
  tool registry 授权由 A4 接续。
- production verifier 已逐条消费 A1 的 **68** 个 Gateway 认证 case；定向 **126 passed**；
  `uv run --locked ofmcp verify` 六步全绿、**342 passed、2 existing skipped**，contract 无漂移。

A3 是安全的“先部署验证能力”半步：它不构造领域 Principal，不消费 role/group/department，也不
实现 internal actor token、audit/PDP、确认或幂等。

A4 已由 of_mcp `74117a0` 完成：

- A3 strict verifier 的 allowlisted claims 经独立 bridge 投影为框架无关、不可变的领域 Principal；所有
  A1 Gateway authentication-accepted vectors 都经过该投影回归。Principal 不包含 role/group/
  department、Provider 原始标识或上游 token，core/domain 不 import FastMCP auth 类型。
- `service.toml.scopes` 保持服务词表，逐工具 policy 才决定授权。registry 在 mount/namespace assembly
  完成后的 canonical tool catalog 上构造，缺失/孤儿 policy、重复 canonical name、namespace collision
  和未在当前 service scope 词表登记的 scope 在启动或 contract check 时 fail closed。
- `ofmcp contract` 生成排序稳定的 `apps/gateway/contract/tool-policies.json`；其
  `policy_revision=6f79e7ddf8f630993a054f284ebd5213424ffe39b252c661d16a2967ed6fdd67`，由不含
  revision 自身的 canonical policy document 计算 SHA-256。策略变更从此是显式 contract drift。
- 外层 ASGI authorization preflight 对真实 MCP request 返回标准 HTTP 403；内层 FastMCP middleware
  用同一 policy registry 过滤 `tools/list`，并在 `tools/call` 实际执行前再次授权。缺 scope 返回完整
  required scopes；tenant/assurance/business denial 不伪装 scope challenge。默认 SSE 响应在内层检查
  完成前不会提前发出 200，TOCTOU 二次拒绝/基础设施故障仍分别保持真实 403/500。
- tenant、ACR/AMR 与可选 `enterprise_subject` 的配置化判断已落地；`auth_time` 只携带并满足
  `auth_time<=iat`，未实现 freshness/max-age。external membership/role/business resolver 只是
  fail-closed future seam，当前 service policy 未启用；业务对象输入也未形成统一 schema-normalized
  production authorization contract。
- A4 完成后 `local` 与 `secure` 仍 machine-enforced loopback，并继续启用 Host/Origin protection。独立
  remote-release gate 至少仍等待 P3 动态委托、企业主体、A6 审计/重放与上线证据。

A4 定向 **201 passed**；`uv run --locked ofmcp verify` 六步全绿、**417 passed、2 existing skipped**，
contract snapshot 无漂移。这是 A4 完成当时的快照；当前 MultiRAG P1/P2/A2/P3 与飞书
`ExternalIdentityAssertion -> binding/directory -> Principal` 链已完成代码，P3 已把独立 issuer 接入
SDK 2 request-scoped bearer，但默认 disabled、未配置真实制品或部署，因此尚无跨仓 E2E。

### EIM-A6 phase 1 安全中间态（仍为 `🔵`）

当前代码已经建立可测试、可替换但尚非生产完整态的执行安全边界：

1. 每个 `service.toml [tool_policies.*]` 必填 `effect=read|prepare|side_effect` 与
   `replay_mode=reusable|single_use`；模型、registry 和 auth projection 都强制
   `side_effect => single_use`。leave create/submit 与四个 medic submit 为
   `side_effect/single_use`，其余当前工具为 `read/reusable`；完整真实工具覆盖仍由 A4 registry 门禁。
2. `ofmcp.core.policy_snapshot` 是 devkit 与 Gateway 唯一 canonical snapshot/revision 算法。format 2
   把 effect/replay mode 纳入 hash；local revision 为
   `7bf9e09082ca4f1d529e51bf3fe8e6dd5c4334c62deaf9a5b6be204af9fca446`。runtime 发布 registry 与
   revision 的同一不可变快照，A6 不读硬编码值或文件 mtime。
3. framework-independent coordinator 在 A4 inner middleware 最终 allow 后、业务 `call_next` 前，使用
   同一个 evaluation policy、runtime revision、Principal 和 canonical arguments。单次工具以
   `(token_use, issuer, audience, jti)` 的 domain-separated digest claim；这个 key 表示整枚 token/JTI 的
   **单一 capability**，不按 tool 再切一份。HMAC request fingerprint 才绑定完整 Principal/tenant/
   Agent/client、tool、policy revision 与 canonical arguments；因此同一 JTI 只能对应一个高风险逻辑
   操作，P3 已按逻辑执行换发短期 token/JTI。
4. same-fingerprint duplicate 返回 HTTP 409 `duplicate_operation`；同一 replay key 搬到不同参数或
   主体返回 HTTP 403 `replay_detected`；replay/audit 前置依赖不可用返回 HTTP 503。三者均
   `Cache-Control: no-store`、无 OAuth challenge，且业务函数零调用。成功记 `SUCCEEDED`；tool error、
   异常和取消保守记 `OUTCOME_UNKNOWN`。post-dispatch outcome 持久化失败保留 `DISPATCHED`，只写安全
   日志，不篡改已经形成的业务响应，也不自动重放。
5. audit 是无扩展 bag 的冻结 schema；主体/tenant/agent/client 用 keyed HMAC，JTI 只存 SHA-256，记录
   resource、tool、effect、replay mode、policy revision、request fingerprint、trace/call correlation、
   decision/reason/state，不记录 token、参数、结果、Provider PII、企业 subject 或医疗正文。OTel adapter
   只依赖 API，给 current span 增加受控属性并发出低基数 counters；不配置 SDK/exporter 时 no-op，
   telemetry 故障不改变认证、授权或 replay 决策。
6. secure Gateway 必须显式注入 coordinator；`production_ready` 只能由 multi-instance-safe replay store
   与 durable audit sink 共同成立，不能靠配置布尔值伪造。内存实现仅供测试/显式 test-only 启动。
   生产后端已落（见下节），真实 secure CLI 在配好 DSN + fingerprint key + schema 到 head 后可启动；
   loopback/remote-release gate 继续关闭。

共享持久 replay store 与 append-only audit sink 已于 of_mcp `46de58d` 完成，容量/故障/过期/
重启/跨实例语义均有真实 PostgreSQL 覆盖。fingerprint HMAC key 的例行轮换已完成（active-first ring，退役 key 只在 CONFLICT 复核路径上使用）。
OTel SDK/provider/exporter 与**入站** W3C trace 继承也已完成：审计 `trace_id` 现在等于上游 trace id，
metric dimension 在真实 SDK 下仍是 effect/replay_mode/result 闭集。
A6 仍不得改为 `✅`，直至另外完成并验证：
HMAC key 的 KMS 托管与生成、MultiRAG 侧**出站** traceparent 注入与 collector 部署、
P3/A5 动态 bearer 后的真实主体链、
业务级 idempotency/result lookup（M3/M4）以及 remote-release 演练。replay claim 只阻止同一 capability
重复进入代码，不能证明外部系统未执行，也不能替代业务幂等或结果缓存；duplicate 只拒绝，不回放
先前结果。P3 已实现但默认关闭、未 rollout；secure 又因没有生产 coordinator 后端 fail-fast，所以这条
token/JTI 消费纪律还没有取得真实 MultiRAG 委托流证据。

### EIM-A5 两种 token

外部 token audience 是 gateway。A5 已在 of_mcp `5b4162a` 落地：proxy 路径由 gateway 在已验证
Principal 与 A4 `ToolPolicy` 基础上签发最长 60 秒的 `mcp_internal_actor`，scope/TTL 只减不增，
并使用独立 issuer、P-256 keyset、workload client 与精确 service resource；远端独立 composition root
通过 `RemoteAuthProvider`/Protected Resource Metadata 和 strict internal profile 再验 token 与本地策略。
Gateway 不转发外部 `Authorization` 或透明 incoming headers。

代理使用 FastMCP 4 的异步、逐请求 `ProxyProvider.client_factory`；每次逻辑目录/调用操作创建新的
`ProxyClient(..., auth=<actor bearer>)`，不共享含用户 bearer 的 client/session。后端精确镜像前端已协商
的 protocol era：modern `2026-07-28` 使用同一版本，legacy 使用 `legacy`，不得静默落回 auto/legacy。
ProxyProvider 内建 cache 只缓存远端 raw metadata；Gateway 的用户级 visibility 与授权仍在每个请求后
应用，远端在执行前也重验。Principal、token、policy 与 replay 状态保持 request-scoped 或外部持久化，
modern sessionless 路径不依赖跨请求 `Context.set_state`/transport session。

A5 同时把 `parent_jti_hash` 纳入 audit schema v2，并验证 mount/proxy 的 Principal、可见性、直接调用
拒绝和审计关联等价。这里只完成代码与自动化门禁；未配置真实 key/service artifact、私网 TLS/mTLS，
未重启、部署、发送真实流量或做跨仓 rollout。

### EIM-A7 inbound Resource Server 边界

MultiRAG inbound MCP 与 of_mcp 是两个不同的 OAuth resource。它必须拥有自己的 canonical resource
URI、audience、scope namespace、protected-resource metadata、审计和回滚面；任何 bearer 都不得在
两个方向间透传。A7 只做入站认证授权，不引入 EMA、MultiAuth 或托管平台。

### EIM-A8 官方边界

- EMA 是 MCP 官方 auth extension，适用于真实企业 IdP 参与的托管授权；它不把飞书机器人事件升级为
  ID Token/SAML，也不取代 MultiRAG 的 Principal 解析。
- ID-JAG 是 EMA 所依赖的 IETF 工作项；在其规范/库状态变化时必须重新核验，不能把 draft 当成本项目
  已实现的稳定登录协议。
- MultiAuth 是 FastMCP 的多认证提供方组合实现，不是 MCP 协议；是否采用必须由实际多 issuer 路由、
  冲突和 fail-closed 测试证明。
- Horizon 是 Prefect/FastMCP 的托管平台产品，不是标准组件，也不是搭建企业 MCP 服务中心的前置条件。

---

## 8A. Phase L · leave 只读业务身份接线

| ID | 仓库 | 任务 | 状态 | 依赖 | 完成条件 |
|---|---|---|:---:|---|---|
| EIM-L1 | of_mcp | leave 身份相关只读工具消费 request-scoped Principal 的 exact OA enterprise subject；`oa_user_id` 保持 optional、所有模式始终 ignored | ✅ | A5,I5 | `get_leave_balance` 为 read/reusable，`preview_leave` 为 prepare/reusable，`verify_leave_request` 为 read/reusable，均绑定 server-owned `leave_applicant`；service 固定 `subject_type=ecology_userid`，secure 只覆盖 issuer/tenant，任何 type 漂移启动 fail-fast；dependency 独立重验 `ecology_userid` 后才可调用 OA；verify 同响应 owner/workflow/form fence；输出最小化；写工具无条件 `LEAVE_WRITE_DISABLED` 且 OA 零调用；contract snapshot 与完整 verify 全绿 |
| EIM-L2 | of_mcp + MR/飞书（CHN-X20） | `preview_leave_form` 用 U14/U15 原生 CardKit form 收集 7 个低敏试算字段，接受后只为当前 Principal 做 OA preview，并以严格 terminal envelope 投影安全结果 | ✅ | L1,U15 | p2p-only；字段仅为 4 种低敏假种 + 起止日期/小时/半小时；`leave:read` + prepare/reusable + `leave_applicant`；接受前 OA 零调用，接受后 `doCreateRequest` 调用数仍为 0 且不创建草稿/审批；modern `2026-07-28` 对 `end<=start` 返回 fresh correction `InputRequired` 并可多轮重开，legacy 仍 terminal；direct/FastMCP terminal envelope 严格校验；H5/URL、敏感写、真实 authority 与 rollout 后置；初始双仓门禁见变更日志，modern correction 为 of_mcp `f9bda8d`、verify **584 passed / 2 skipped** |
| EIM-L3 | CHN-X23 | of_mcp leave | 将 L1 的 direct enterprise subject 前提替换为通用 `BusinessActorResolver`：飞书 verified `user_id` 按已确认业务契约逐字作为 Ecology userid | ✅ | P4,A5,L2 | `leave_applicant` 改为 exact Provider binding；list types 不需身份，balance/preview/native form/verify 服务端解析；FastMCP b3 嵌套 `Depends` 隐藏 resolver；`oa_user_id` 参数继续忽略；write 工具仍硬关闭；无 DB/额外 OA mapping I/O；format 3 policy snapshot 与 A1 v2 双仓语料 |
| EIM-L4 | CHN-X24 | of_mcp + MR/飞书 | 提供 contract-faithful、write-disabled 的本地 Ecology simulator，并把 accepted preview 从纯文本终态升级为严格 v2 结构化飞书结果卡 | ✅ | L2,L3,U15 | simulator 验证 RSA secret/userid、实现六个 auth/read/preview endpoint 与 OA-owned 时长，第七个 create 永远 403 且只能显式启动；v2 六键 envelope 有界 title/message/1..8 unique label-value，v1 只读兼容；Card JSON 2.0 无控件整卡替换；不降级 P3/Provider/grant/Host、不冒充真实 OA authority；源码全门禁与 2026-08-25 本机真实飞书 live 均已通过 |

`leave_applicant` 已作为 composition root 拥有的命名 binding 落到代码，不是 tool argument、prompt、
CardKit 字段或任意 Provider 字段别名。service binding 声明把 `subject_type=ecology_userid` 固定为不可变
语义锚点；secure override 只能提供或替换权威 issuer/tenant，不能改 type。把它改成 `employee_no`、
缺失/未知/空值、与工具策略漂移或 authority 不匹配，都是工具目录发布前的启动期 invariant failure。
local 默认 authority 只用于 auth-disabled 契约测试，不会产生 Principal 或可信证明；仓库未提供生产
binding，功能默认关闭且未 rollout。

L1 已给上述三个无副作用读/预览工具增加独立 `current_verified_read_subject` dependency；
`list_leave_types` 不需要企业主体，`oa_user_id` 在 local/secure、mount/proxy 等所有模式都只保留 schema
兼容并始终忽略。dependency 还必须独立于 policy 做 defense-in-depth：即使 policy 与 Principal 同时
漂移成 `employee_no`，也要在构造 Ecology client 或调用 OA 前拒绝。`verify_leave_request` 只接受同一个
OA 响应同时证明 owner、配置的 workflow 和 form；任一缺失/不符均返回同一安全错误。读结果不回显
真实 subject，provider raw/表单正文不直出，只保留有界 allowlist、计数、布尔或
`current`/`redacted` 占位。

`create_leave_draft`、`submit_leave` 不得复用 read dependency，现已无条件返回
`LEAVE_WRITE_DISABLED`，并在构造 Ecology client 或任何 OA 调用前结束。I5 内建
`employee_no@feishu_contact` 只证明飞书通讯录字段，不等于 Ecology userid 或 OA workcode；真实
OA/HR resolver、L2、U7、I7/I8 freshness 与任何 rollout 均不属于 L1。

L2 只在 L1 的只读身份围栏内增加一个原生表单入口，不改变 Principal 来源或 OA 写边界。表单 schema
固定为 7 个 flat/ref-free 字段：`leave_type`（仅事假、年假、星光假、阳光假）、`start_date`、
`start_hour`、`start_minute`、`end_date`、`end_hour`、`end_minute`；分钟只能是 `00`/`30`。
不收集 reason、身份、项目经理、抄送人、备注或其他人员字段。接受后只调用当前主体的 OA preview，
且 `doCreateRequest` 调用数为 0；decline/cancel/expire、operator/tenant/revision 不匹配、身份过期或工具 gate
失败都不得调用 OA。当前跨字段 `end > start` 的错误发生在资源端恢复校验：modern MCP
`2026-07-28` 的首次无效响应从 initial request id/state 切换到独立 correction id/state；连续无效可
重复返回同一 correction form。Host 每次持久化新的 interaction revision/presentation，并下发 fresh
one-time response nonce；legacy revision 继续 terminal failed。两条路径都必须 OA 零调用。

L2/L4 的终态展示是窄 opt-in 契约：只接受 direct envelope 或 FastMCP `result` wrapper。当前 producer
精确生成 `kind/version=2/title/message/fields/preview_only=true` 六键；title/message 分别最多 64/240，
fields 为 1..8 个唯一、精确二键且 label/value 最多 32/160。Host 继续只读兼容历史精确四键 v1。
任何额外键、错误类型/版本、控制字符、多行、首尾空白、重复 label、超长或其他 tool result 均显示固定
generic 文案，不把原始结果交给卡片。该投影是展示协议，不是授权或确认事实。

---

## 9. Phase M · medic 真实副作用收口

| ID | 仓库 | 任务 | 状态 | 依赖 | 完成条件 |
|---|---|---|:---:|---|---|
| EIM-M1 | of_mcp | medic 工具注入 Principal；`workcode` 改 optional+ignored | ⬜ | A5,I5 | 所有 medic tools 使用同一 dependency；伪造 workcode 无效；contract diff 正确申报 |
| EIM-M2 | of_mcp | `medic:submit` scope + 企业主体类型 + 业务授权 adapter/preflight | ⬜ | M1 | allow/deny/unavailable；业务拒绝不泄露规则；真实执行前检查 |
| EIM-M3 | 两仓 + of_mcp | prepare/confirm/execute 两阶段、Confirmation Store、过期/取消/操作者绑定 | ⬜ | M2,U14 | action digest 固定；他人点击无效；参数变化需重确认；持久化状态机 |
| EIM-M4 | of_mcp | 端到端幂等、Jira request key/查询恢复、unknown outcome 队列 | ⬜ | M3 | 双击、网络超时、模型重试不重复建单；未知结果不自动重放 |
| EIM-M5 | 两仓 integration | 从飞书消息到测试 Jira 的完整成功/拒绝/离职/重放测试 | ⬜ | M4,U7,I8 | sandbox/test project；零真实生产工单；跨仓 trace/audit 对账 |

M1 只处理 medic：需要修改 medic 每个工具文件，但先在共享 submission/application service 收口企业
主体，不复制四份授权逻辑。domain 仍不 import FastMCP；dependency 只存在 tools/adapters 边界。
leave 的读身份 binding 只能由 L1 实现，不能借 M1 顺带接线。

---

## 10. Phase U · 用户与管理员体验

实现契约、交互状态和测试矩阵以 [FEISHU_BOT_UX](FEISHU_BOT_UX.md) 为准。SDK transport PoC
EIM-C5 与 U0/U1 并行，不是前置依赖。

| ID | CHN ID | 仓库 | 任务 | 状态 | 依赖 | 完成条件 |
|---|---|---|---|:---:|---|---|
| EIM-U0 | CHN-X9 | MR | `runtime_client` 以加法暴露 async execution event stream；新增 transport-neutral ReplySession，保留 `ask()` 兼容聚合 | ✅ | F0 | `stream()` 是唯一 HTTP/SSE 核心路径；BindingBridge 直接消费 stream；默认 buffered session 完成时单次发送；wire、旧 `AgentReply`、reasoning 过滤、截断、session、幂等/顺序/安全状态语义均由测试锁定 |
| EIM-U1 | CHN-U8 | MR + 飞书 | Typing reaction、CardKit 2.0 流式卡片、Markdown/post/text renderer、delivery uuid 和 fallback | ✅ | U0 | 首 ack/首卡 SLO；<=4 QPS 节流；strict sequence；最终 flush/finish；卡片失败不重跑 Agent且仍交付文本 |
| EIM-U2 | — | MR + web | tenant identity policy、link code、自身身份、冲突/revalidate 管理 UI/API | ⬜ | I6,I8 | Secret/subject 脱敏；管理员权限；link-only 完整流程；additive-first |
| EIM-U3 | CHN-U10 | MR + web/飞书 | 可选群聊：@ only、群 allowlist、thread session、reply hydration、高风险工具默认关闭 | ⏸ | U1,U2,C3,O2 | 单独风险评审；群内身份隔离；机器人 loop guard；未批准前不启用 |
| EIM-U4 | CHN-U9 | MR + 飞书 | follow-up 有界队列、queued/running/final 状态、纯生成取消、重新生成和低风险反馈 | ✅ | U1 | 队列满不静默；每来源消息独立状态；副作用已开始不伪装回滚；回调幂等 |
| EIM-U5 | CHN-X10 | MR + 飞书 | `references_ready/artifact_ready` 安全事件、来源和产物渲染 | ⬜ | U0,P2 | 不解析内部 tool/A2UI payload；资源可见性；无本地路径/临时 token URL；降级可用 |
| EIM-U6 | CHN-X11 | MR + 飞书 | 图片、文件、输出 artifact、语音转写的结构化附件链 | 🔵 | U0,U5,C3 | 首批仅飞书私聊生成图输出。后续覆盖 message_id+resource key 下载、大小/MIME/扫描/TTL、tenant/user/session 隔离及不支持类型提示 |
| EIM-U7 | CHN-X12 | MR + 飞书 + of_mcp | 敏感确认卡、`card.action.trigger`、取消/完成/失败与持久化恢复 | ⬜ | U15,M3,M4 | 操作者/tenant/digest/expiry/nonce 绑定；重复点击一次执行；重启恢复；执行前重授权 |
| EIM-U8 | CHN-U11 | MR | 飞书渐进式回复 transport Protocol 运行时可检查，恢复 beartype 对 reply session 构造入口的参数校验 | ✅ | U1 | supervisor 启动不再产生对应 `BeartypeClawDecorWarning`；结构化 transport 可通过运行时实例检查；不合规实现被拒绝 |
| EIM-U9 | CHN-U12 | MR + 飞书 | CardKit 自适应增量合并，减少模型四字 delta 与同步 patch RTT 叠加造成的碎片化慢更新 | ✅ | U1 | 首个正文快速显示；持续输出时后续 patch 默认至少合并 16 字或等待 1s；patch RTT 不计入下一批等待；final flush 不丢 |
| EIM-U10 | CHN-U13 | MR + 飞书 | CardKit 后台单写者刷新与客户端流式打印参数，彻底解除模型 delta 消费对飞书 patch RTT 的背压 | ✅ | U9 | `append()` 不等待 CardKit 网络；最多 1 个 patch 在途且只保留最新待发快照；定时刷新不依赖后续 delta；终态 drain + final flush；显式 `fast` 打印策略 |
| EIM-U11 | CHN-X13 | MR | Provider/Target capabilities、启动预取与目标私有 driver；Dialog 为主目标、Canvas 为扩展目标，拆除具体目标方法组成的通用 session manager | ✅ | U4 | Provider × Target 无组合分支；现有行为逐事件等价；新增目标不修改既有 Provider；见 [执行架构](../channel-program/EXECUTION_ARCHITECTURE.md) |
| EIM-U12 | CHN-U14 | MR | Dialog detached working copy + 终态单次 CAS，移除 Dialog 候选会话写放大；私有 SSE 按 consumer/tolerate → worker 部署 → producer/emit 执行 | ✅ | U11 | generation 8 worker 先部署 consumer；terminal commit barrier 前失败/取消/仅推理零公开历史写；并发头冲突不覆盖；新会话终态才发布；普通/重新生成均无候选 insert/delete |
| EIM-U13 | CHN-U15 | MR | Canvas candidate strategy 独立化、候选元数据显式化、TTL GC 移出请求热路径 | ✅ | U11、U12 | 保持 MultiRAG Canvas 同步区零 Channel 私参；周期批量回收 Canvas 与 U14 前遗留 Dialog 候选；公开历史 CAS；完整 `make integration` |
| EIM-U14 | — | 两仓 runtime/contract | 建 transport-neutral 的持久化 `InteractionRequest`/`InteractionResponse` 暂停恢复状态机，承接 MCP 2026 MRTR `input_required`，也允许 legacy server 适配到同一内部契约 | ✅ | F3,P3,A4,C3 | 缺参时不阻塞连接；状态绑定 principal/tenant/tool/参数 digest/expiry/idempotency；重启可恢复；恢复前重授权；超时/取消/重复响应 fail closed；renderer fallback 绝不重跑工具 |
| EIM-U15 | CHN-X15 | MR + 飞书 | 在 U14 上实现 CardKit native form“点击 -> 表单 -> 提交 -> 后端处理 -> 原卡结果页”闭环；卡片只负责渲染与收集，不承担授权；H5/URL mode 明确后置 | ✅ | U14,U1,U4 | 本地实现、自动门禁和一次单机临时启用的真实飞书/P3/of_mcp E2E 完成；源码默认关闭且未生产部署；`card.action.trigger` 3 秒内校验 app/tenant/operator、去重、持久接收并应答；verified Principal、当前 revision CAS 与 MCP 恢复异步执行；成功/字段错误/授权拒绝/过期/取消/未知结果均更新原卡；本任务不启用敏感写，后续 U7 仅在 M3/M4 完成后开放 |
| EIM-U16 | CHN-U19 | MR + 飞书 | 修复 U14 resume 只重建平台 Principal、遗漏 live `provider_identity`，导致按 P4 要求 Provider claim 的 native form 在提交后被二次授权拒绝 | ✅ | U14,U15,P4 | 仅从 active ExternalIdentity + 当前 interaction presentation + generation-matched enabled binding + healthy exact Provider Account/Channel link 重建 `VerifiedProviderIdentity`；缺失、重复、停用、跨 tenant/provider/account 或 provider tenant 漂移全部 fail closed；重新经过当前 tool policy/grant 并签发新 bearer，不持久化/反序列化旧 claim，不放宽 side-effect；自动门禁、真库查询和真实飞书表单提交恢复均已通过 |

所有工具过程卡片只显示服务端白名单安全摘要；不能显示完整 MCP 参数、模型推理、企业工号、token、
文件内容或底层错误。纯输出 U1 不订阅 `card.action.trigger`；U4 低风险 action、U15 native form 与
U7 敏感确认分别使用自己的交互契约，不能互相复用授权事实。

> **U15 完成与 rollout 边界（2026-08-23，本地实现 `✅`）**：源码已按 native form-only 方向接上
> U14 pause、generation-scoped delivery claim/ACK、encrypted durable callback receipt、API 后台
> Principal 重验/current-revision resume 与原卡 terminal delivery；未改 RAGFlow 主循环、依赖或
> `of_mcp`。只有 callback receipt 短事务提交后才快速 ACK，同步路径不执行 MCP。当前 managed
> transport 是 app-bound WebSocket + tenant/app/operator/message lineage，不能写成 webhook signature
> 已验。安全部署固定为“migration + 新 API disabled → 重启全部 supervisor/child consumer → 启用
> producer 并重启 API”；回滚先关闭 producer。功能仍默认关闭；真实 migration、配置、API/worker
> 重启、producer 启用和飞书 live 均未执行，因此 `✅` 不表示 rollout。

> **U15 本机 live 补充（2026-08-24）**：上一段是 2026-08-23 完成提交时的历史边界。用户随后批准
> 本机真实源码测试；单机临时 rollout 已完成 Canvas/Principal/P3 动态 bearer → 测试 MCP
> `input_required` → U14 持久暂停 → 飞书原生表单 → encrypted durable receipt → fenced resume →
> 第二次 MCP 调用 → 原卡 completed terminal ACK。live 发现并修复 CardKit `update_multi`、日期 offset
> 规范化和可恢复字段错误 fresh-nonce 重投；生产 rollout、H5/URL 与 U7 敏感写仍未开始。

> **U16 现场触发（2026-08-25）**：L4 本机 native form 已成功投递并收到用户提交；callback receipt
> `claimed`，但 resume job 在第二次 MCP 调用前以 `INTERACTION_REAUTHORIZATION_DENIED` 终态失败。
> 现场 authority snapshot 证明 ExternalIdentity revision、User/UserTenant、MCP server、grant/policy、
> presentation/binding/link 与 healthy Provider Account 均有效；根因是 resume builder 未把这些服务端
> 当前事实重新组装为 P4 所需的 `VerifiedProviderIdentity`。本项修重建缝，不复用卡片字段、旧 token
> 或持久化 Principal，也不把提交动作升级为业务授权。

U14/U15 首期不依赖 MCP Tasks 或 MCP Apps：MRTR 只定义跨请求补充输入，持久化状态、授权、幂等和
结果恢复仍由两仓负责；Tasks 当前实现成熟度不足以替代本项目 run/interaction ledger。MCP Apps 要求
host 支持受控 web UI，飞书 CardKit 不是 Apps host；未来另有 Web host 需求时再单独立项。

> **U14 完成边界（2026-08-22）**：用户批准按双仓修正版契约实施。RAGFlow `origin/main`
> 动态只读基线为 `f796721ff25f0f86e4499c166f0c49228d5f6ad7`；这不是恢复 F5/X14 逐 commit
> 移植。Interaction 状态机、加密、恢复租约和授权放在 MultiRAG 自有模块；上游同步文件只保留
> transport-neutral pause/outcome 注入缝，并以契约测试保护删除条件。MultiRAG 以加密 Interaction/
> response job、revision/CAS、DB-time lease、重启恢复、每轮 live reauthorization/new bearer 与持久
> outputSchema 复验收口；of_mcp root 使用稳定可轮换 requestState key ring，并为 modern MRTR 与显式
> ask-before-effect legacy guard 提供同一业务语义。首期只恢复 `read/prepare`，URL renderer 未开放，
> `side_effect` 继续等待 U7/M3/M4；真实 config、迁移、重启、部署和跨仓 live E2E 均未执行。

---

## 11. Phase O · 运维、上线和长期演进

| ID | 仓库/环境 | 任务 | 状态 | 依赖 | 完成条件 |
|---|---|---|:---:|---|---|
| EIM-O1 | 两仓 + infra | production config、issuer/resource DNS+TLS、KMS/JWKS、Secret rotation、网络策略 | 🔵 | I8,A6 | file-key bootstrap 脚本/runbook 已落；仍需 KMS、DNS/TLS、网络策略、多副本 rotation/rollback 演练；proxy 不可公网直达；配置无明文 |
| EIM-O2 | 两仓 + 飞书 | 分阶段 rollout：shadow identity -> RAG Principal -> read-only MCP -> medic canary | ⬜ | O1,M5,U1 | 每阶段 rollback/指标/审计；离职演练；管理员签字；无 big-bang |
| EIM-O3 | 架构评审 | 判断是否抽独立 identity-broker，以及是否把 A8 已验证的企业 IdP/多 issuer 能力平台化 | ⏸ | O2,A8 + 实际需求 | 满足 README 抽取条件；独立 ADR/威胁模型；不提前实现 |
| EIM-O4 | MR + 架构评审 | Channel API 侧 durable run ledger、单会话单活和 cancel/final CAS；Provider worker 继续只走内部 API/SSE，不替代或复制 Canvas 目标 checkpoint runtime | ⏸ | U11～U13 + 明确的 `kill -9`/主机故障、跨实例取消或终态结果未知恢复需求 | 不按 token 写库；DB 约束兜底单活；已接受取消不被迟到成功覆盖；未满足需求前不实现完整 workflow runtime。正常可控重启的卡片终态化由 CHN-U16 解决，不构成启动本项的理由 |
| EIM-O5 | 两仓 + 飞书（CHN-O16） | secure leave simulator 可重复本地纵切：外部密钥/PKI、显式 TLS trust、policy/grant、两阶段 Channel 启动、doctor、脱敏证据和真实飞书预览验收 | ✅ | A6,P3,L4,U15 | 2026-08-30 在 macOS 宿主机以真实飞书 p2p + 显式 Ecology simulator 完成七字段表单、等待输入时重启、同一交互 strict terminal v2 结果卡、跨仓 trace/A6 ledger 对账与 16/16 脱敏证据检查；复用当前 MR 数据库并为 A6 使用独立库，`create/draft/submit/doCreateRequest` 始终为零；Linux 支持由自动化/同一 POSIX 路径覆盖，不宣称真实 OA 或 remote rollout |

推荐 rollout：

1. **shadow**：解析身份但不影响执行，对比 open_id/user_id/员工状态，不签 token。
2. **platform principal**：只用于会话/Memory 隔离，MCP 仍关闭。
3. **read-only MCP**：小范围用户、只读工具、短 token 和完整审计。
4. **medic test tenant**：测试 Jira + 确认 + 幂等。
5. **medic canary**：指定部门/用户 allowlist，观察后扩展。

---

## 12. 当前任务推荐顺序

Channel 近期只走下面这条稳定性收口路径：

```text
CHN-U15 迁移/API 重启已完成，补 Dialog/Canvas 真实飞书 smoke   <- 仍然欠着
CHN-U16 优雅停机终态化 + 跨层测试                          <- ✅ 2026-08-11 完成
  -> CHN-O9 最小可观测                                     <- 当前下一项
  -> 稳定浸泡
  -> 用户恢复从约 2026-04-24 本地同步点逐 commit 跟进时，再启动 EIM-F5 / CHN-X14
```

U16 先于现场 smoke 落地并不注销那条：跨层测试证明的是进程行为（卡片终态、零执行调用、流被
关闭），真实飞书会话行为仍要现场跑。

CHN-U16 只保证正常、可控的 supervisor/worker 停机不会留下 queued/running 卡片；不恢复进程内
队列或旧 action，不涵盖 `kill -9`、主机掉电、跨实例恢复和数据库终态不确定性，在 Windows 上也
不涵盖 supervisor 触发的停止（`TerminateProcess` 不给合作窗口）。后者继续由挂起的
EIM-O4 / CHN-O14 守门。CHN-U16、CHN-O9 均沿用 Channel 账本自己的 ID，不新造 EIM 映射。

EIM-F5 / CHN-X14 仍是长期 upstream-first 的上游审计入口，但当前状态为挂起，不得因为文档已经
登记就提前刷新滚动兼容基线、批量拉取上游或实现 Canvas execution port。

当前 of_mcp 与 MultiRAG 身份候选：

```text
EIM-A6  🔵 durable backend + key rotation + OTel + 跨仓 trace 与跨仓验收已落；剩 KMS、真实 TLS、collector
EIM-F1  ✅ lark-oapi 1.7.2 + Contact/import contracts
EIM-I1  ✅ User 外部账号模型
EIM-I2  ✅ provider ownership + external identity schema
EIM-I2.1 ✅ Provider Account / Channel explicit link
EIM-I3  ✅ repository + policy/service
EIM-P1  ✅ canonical immutable Principal
EIM-I4  ✅ I4.1 Auth live-response/阶段化错误码、adapter sandbox 与全门禁已收口
EIM-I6  ✅ authoritative policy + digest link + atomic provisioning 已完成
EIM-I6.1 ✅ verified enterprise connection onboarding + Identity HMAC runtime
EIM-C1  ✅ 本地门禁与 C1 前 producer 等价 legacy-shape 飞书活体均通过
EIM-C2  ✅ worker emit 与新 worker -> 新 API 活体通过
EIM-C3  ✅ verified consume、新 API smoke 与双 account 真实飞书 live 已完成
EIM-I5  ✅ default-disabled 五态 resolver + persisted readback + Channel optional composition
EIM-L1  ✅ 代码/契约与完整门禁已完成；默认关闭，未配置真实 authority 或 rollout
EIM-L2  ✅ p2p-only 低敏请假原生表单 + OA preview + 严格终态投影；modern 无效时间窗可多轮纠正，legacy 仍 terminal；未 rollout
EIM-I7  ✅ managed Contact-event receipt/CAS/invalidation 已完成；未 rollout（I8 现已解锁）
EIM-I8  🔵 default-disabled durable reconciliation slice 已落；public admin/风险感知 fast path/rollout deferred
EIM-I9  🔵 网页飞书登录：P0 会话主体、P1 基础层后端（真实飞书验收）、P2 web、P3 企业连接路由与 P4 客户端内免登已落；P4 未在飞书客户端内实测
```

MCP Foundation 的实际串并行轨道：

```text
                 +-> F4 of_mcp FastMCP 4 b2 beta（✅ `23dd1fd`）
F0 -> F2 (✅) ---+
                 +-> F6 单根环境决策 -> F7 原子依赖升级 -> F3 outbound Client v2（✅）
                                                          -> F8 inbound modern Server（✅）

协议基础轨、A1 契约轨与 of_mcp A3/A4 Resource Server 认证授权轨已完成。后续不得把它们或
P1/A2 独立签发面误写成生产动态委托已经打通；P3/U14/U15 源码已完成，且 U15 已完成一次单机临时
真实飞书/P3/of_mcp E2E，但生产 rollout 仍未开始，
A7 仍按自己的入站 Resource Server 依赖推进。
```

体验快速通道（不等待身份/MCP/SDK 迁移）：

```text
U0 -> U1 -> U4 -> U11 -> U12/U13
```

身份、MCP 与敏感操作主通道（`+` 表示全部前置均需完成）：

```text
I1 -> I2 -> I2.1 -> I3 -> P1
F1 + I3 -> I4 -> I6
C1 -> C2 -> C3                         (C3 另需 I6 + P1)
P1 + C3 -> P2

F2 -> F6 -> F7/F3/F8                   (已按整根方案原子完成)
F3 + F4 -> A1 (✅)
A1 + F4 -> A3 -> A4                   (✅)
A1 + P2 -> A2
P2 + F3 + A2 + A4 -> P3
F8 + A1 + P1 -> A7
F3 + P3 + A4 + C3 -> U14 -> U15
A4 + P3 -> A5
A4 -> A6

I4 -> I5                               (✅ default-disabled；无 OA/workcode 等价或 rollout)
I4 -> I7 (✅); I6 + I7 -> I8          (durable slice 已落；完整任务仍 🔵)
A5 + I5 -> L1                          (✅ code/contract；named binding，secure fail-fast，未 rollout)
L1 + U15 -> L2                         (✅ native form read-only preview；p2p-only，未 rollout)
A5 + I5 -> M1 -> M2 -> M3 -> M4 -> U7 -> M5
I6 + I8 -> U2 -> O1/O2 -> U3

A8 -> O3  仅在真实企业 IdP、多 issuer 或托管平台需求成立后解除挂起。
```

A3/A4/A5 已完成，of_mcp 的 A6 phase 1、PostgreSQL durable backend 与跨仓验收（TESTING_SECURITY §3.7）均已落，但 A6 整体仍进行中。
内存 store 已不再是生产路径上的可选项：enforce profile 在 profile validator 与结构性 `production_ready`
两道**独立**门禁上都选不到它；fingerprint key 的例行轮换与 OTel 导出/入站 trace 继承也已支持。of_mcp 侧现在**两个入站来源都能接**：HTTP `traceparent` header 与 MCP `params._meta`（后者是 MCP SDK 2 client 的默认出站通道，`inject_trace_context` 每次 `call_tool` 自动注入）。MultiRAG 配 SDK 后的跨仓 trace 已于 2026-08-27 验收；EIM-O5 fresh 飞书纵切又于 2026-08-30 完成，下一步是 HMAC key 的 KMS 托管、collector、remote-release 演练及独立的表单提交后即时终态化 UX 收口。MultiRAG 已完成 F1/I2/I2.1/I3/I4/I5/I7/P1、
I6、C2、C3、P2、A2、P3、U14 与 U15/CHN-X15；U15 默认关闭，单机临时 live 已通过但生产 rollout 未开始。CHN-O9 是可并行的 Channel 可观测支线，
C4/CHN-X8 仍等待 deployment soak。I7/CHN-X21 已完成本地 managed event consumer，但未做飞书后台
订阅、重启或 live；I8 的 default-disabled durable reconciliation slice 已落，但 public admin、
风险感知 fast path 与 rollout deferred，状态保持 `🔵`。
L1 与 M1 的代码依赖 A5 + I5 均已满足。L1 的代码、contract snapshot 与完整 verify 已完成并标
`✅`，但仍默认关闭、未 rollout；L2/CHN-X20 已在这个围栏内增加 p2p-only 的七字段低敏 form 和
`doCreateRequest` 零调用的 OA preview，并在双仓门禁全绿后标为 `✅`；of_mcp `f9bda8d` 又让 modern
`2026-07-28` 的 `end<=start` 进入 fresh correction `InputRequired` 多轮重开，legacy 保持 terminal，
两类无效窗口均 OA 零调用。`ecology_userid` 是 service-owned
不可变语义锚点，secure 只能提供 issuer/tenant。真实 leave/OA authority 必须通过 `leave_applicant`
独立证明，不能把 Feishu employee_no 当成 Ecology userid/workcode 的等价 proof。M1 保持 medic-only，
不因 L1/L2 接线而扩成泛化领域工具任务。
`F3 + A2 + A4 + P2` 已共同完成 P3，A5/U14/U15 也已完成本地实现；U15 保持 native form-only，
H5/URL 后置，单机临时 live 不替代生产 rollout；A7 保持独立入站
resource；A8 仍无真实需求不启动。这个顺序既保留 of_mcp 的 fail-closed verifier/authorizer 先行，
又不把未验证的 Channel subject 塞进 token；A4 的 Resource Server Principal 不能替代
MultiRAG 已完成的 P2 执行链传播。

C5/CHN-P14 在 C4、F1 后单独做 transport PoC，可与 U1 之后的体验任务并行；不得为了迁移 SDK
把 UX 任务重新绑回 C5。

实际开工仍以依赖图和当时仓库状态为准。

---

## 13. 变更日志

| 日期 | ID | 变更 | 仓库/提交 | 验证证据 | 记录人 |
|---|---|---|---|---|---|
| 2026-12-17 | EIM-U6 / CHN-X11 | API 按 worker 能力协商图片事件，仅发送已提交、可见且文件来源匹配的生成图。支持私有候选会话续聊。 | MR worker `bd7a6cfa`，API 本次提交 | 流兼容及关停单测 103 条（含实际 worker 客户端经 ASGI 读取注册路由图片）、执行与续聊单测 173 条、隔离集成 20 条通过。未验证真实飞书应用权限及端到端发送，未部署。 | Codex |
| 2026-12-17 | EIM-U6 / CHN-X11 | worker 先支持 `artifact_ready`，在终态校验通过后上传并原生回复。图片失败时保留文本并提示，不重新运行 Agent。 | MR 本次提交 | SDK 请求、原消息约束、部分失败和去重单测。未向飞书发送消息，未部署。 | Codex |
| 2026-12-12 | EIM-I9 | 分支审查第 6 项：Go 侧把凭据换成用户时，统一检查账户还能否登录。新增 `entity.User.CanSignIn`（状态有效、已激活、已认证、非匿名，nil 安全）与 `SignedOut`（退出登录后 access_token 带 `INVALID_` 前缀）。skills API 的 `Authenticate` 此前只查退出标记：网页 JWT 或 API access token 指向的账户被停用、未激活、未认证或为匿名时仍能通过，现在答 401，与 Python `load_user`、Go `UserService.GetUserByToken` 一致。`UserService` 的 `validAuthenticatedUser`/`activeUser` 与 Dify 检索入口改用同一判断；Dify 入口原本已查这四项，行为不变。`docs/references/hybrid-authentication.md` 补一句。第 4、5 项已随 MultiRAG 9fad9dde 与 web 68ba895b 提交：admin 飞书路由的 `user` 参数补类型；端内 `requestAccess` 超时不再当作用户拒绝，兜底卡片改为单独的「没有回应」提示 | MultiRAG `feat/feishu-login`（未合并） | Docker `golang:1.26.4`（本机无 Go；原生分词库换成只供链接的空实现，只在一次性容器里，不入库）：改动文件 gofmt 无输出，`go vet` entity/skills/handler/service 通过；`go test -race`：entity 新增 `CanSignIn`/`SignedOut` 表驱动用例通过；skills 新增 `TestSessionTokensNameUsersWhoCanStillSignIn`（有效账户通过，停用、未激活、未认证、匿名、已退出各答 401）与 `TestAccessTokensNameUsersWhoCanStillSignIn`（四种拒绝），连同原有 skills 用例通过；handler `-run Dify` 19 项通过，`TestDifyCredentialSQLAndScope` 需 Dify scratch 库，本机跳过。未覆盖：service 包测试（需 PostgreSQL/Redis/MinIO 与原生库）；CI 未运行 | Claude |
| 2026-12-09 | EIM-I9 | 分支审查的三项修复。(1) 用票据注册（`/auth/feishu/register`）和用密码关联已有账号（`/auth/feishu/link`）走基础层时，按当时的设置再查一次 `allowed_tenant_keys`，不在名单答 `tenant_not_allowed`（注册时票据作废）：此前只在换到 profile 时查，票据 10 分钟内名单收紧、或签发票据的企业连接之后关掉网页登录，都能绕过名单。(2) 端内免登改为整页加载回调页（`window.location.replace`），登录页和设置页不再用应用内路由跳转，消除 P4 记下的风险：飞书按页面加载的地址判断能否调 `requestAccess`。(3) 两个发起接口按客户端限流：新部署配置 `authentication.feishu.start_limit_per_minute`（默认 120，`0` 不限），登录按客户端地址计（IPv6 按 /64），设置页关联按用户计，计数键只存摘要；超出答 `unavailable`、不存流程，日志 `web_login_event=start_limited`。Redis 计数每次都 `EXPIRE … NX`，丢了 TTL 的计数会在下一次计数时补上。README 补配置项、安全边界（含代理不在本机时要设 `FORWARDED_ALLOW_IPS`）和排障 | MultiRAG `feat/feishu-login`；web `feat/feishu-login`（未合并、未推送） | Windows 本机 MR：改动文件 ruff、format，mypy（`api/web_login`、`common/app_config.py`）通过；`test_web_login_feishu.py` + `test_web_login_routes.py` + `test_app_config.py` unit **183 passed**（新增：注册与密码关联在名单收紧后答 tenant_not_allowed 且不建账号，六种地址的限流分桶，超限不存流程、计数键不含地址、另一地址与关联用户各自计数，0 不计数；路由把地址或用户传给服务）；integration `test_web_login_feishu.py` **17 passed**（`.test-results/20261209-154010-18740`）；本机真实 Redis：计数 1、2、3，TTL 在 60 秒窗口内，去掉 TTL 后下一次计数补回，已有 TTL 不被延长。web：tsc 0 报错，eslint 0 error，vitest（auth、登录方式、侧栏退出）9 个文件 77 通过。未覆盖：飞书客户端内实测（整页加载回调页后的 `requestAccess`）；反向代理后的真实客户端地址；CI 未运行 | Claude |
| 2026-12-09 | EIM-I9 | 网页登录的 Redis 流程与票据记录改用 Pydantic `TypeAdapter` 严格解码（`strict=True`、`extra="forbid"`），写入也用同一结构。此前字段类型不符时 beartype 在构造 dataclass 时抛出非 `TypeError`/`ValueError` 的异常，`complete` 回 500；现在类型不符、未知或缺少字段、非对象、JSON 损坏都当作没有记录：流程答 `expired`（不换 token），票据失效。没有 `kind` 的旧记录仍按 redirect 读。`api/web_login/README.md` 安全边界补一条 | MultiRAG `feat/feishu-login`（未合并、未推送） | Windows 本机 MR：改动文件 ruff、format，mypy `api/web_login` 通过；`test_web_login_feishu.py` + `test_web_login_routes.py` unit **99 passed**（新增：七种坏流程记录被消费并读作无记录，坏记录的 complete 答 expired 且不请求飞书，三种坏票据记录读作无票据、带中文名的票据往返一致）；integration `test_web_login_feishu.py` **17 passed**（`.test-results/20261209-133909-94860`）；本机真实 Redis 经 `RedisOneTimeStore` 往返：端内流程与带中文名的票据写入后读回一致，读后即被消费。未覆盖：CI 未运行 | Claude |
| 2026-12-08 | EIM-I9 P4 | 飞书客户端内免登。在飞书客户端（内置浏览器）里打开时，网页用 JSAPI `tt.requestAccess` 取一次性授权码，不跳授权页。`POST /auth/feishu/start` 与 `/users/me/login-identities/feishu/start` 接受可选 `{"in_client": true}`（`extra="forbid"`、严格布尔；没有请求体时行为不变），返回 `state`、`app_id`、`flow_secret`、`expires_in`，不生成 PKCE。Redis 流程记录新增 `kind`（`redirect`/`in_client`；旧记录按 redirect 读；有无 verifier 必须与 kind 一致），complete 按服务端记录的 kind 换 token：端内请求体只有 `grant_type`、`client_id`、`client_secret`、`code`（同飞书端内接入指南），端点仍按 `token_endpoint_version`。新日志 `web_login_event=flow_started provider intent kind`，`provider_refused` 带 kind。不实现已停止维护的 `tt.requestAuthCode`，requestAccess 不可用时网页自动改走整页授权。requestAccess 在回调页（已登记的 redirect_uri）上调用，飞书后台不用新增重定向 URL。web：UA 含 Feishu/Lark 且 `domain` 为 feishu 时，登录页自动发起端内登录（退出登录或改用其他方式后，本标签页不再自动发起，下次登录成功后恢复），设置页关联同样走端内；官方 CDN JSSDK 1.5.50 带 SRI、只加载一次；用户拒绝（2700002）显示兜底卡片（在飞书中授权登录 / 输入邮箱登录，附技术详情），errno 103、缺接口、JSSDK 加载或 ready 超时自动改走整页授权；中英韩三语。`api/web_login/README.md` 新增「飞书客户端内」一节与排障，ADR-29 第 7 点补充 | MultiRAG `feat/feishu-login`；web `feat/feishu-login`（未合并、未推送） | Windows 本机 MR：改动文件 ruff、format，mypy（`api/web_login` 与路由）通过；`test_web_login_feishu.py` + `test_web_login_routes.py` unit **88 passed**（端内 start 不返回授权地址、不生成 PKCE，存储记录的 kind，两种流程各自的换 token 请求体，v2/v3 端内请求体，旧记录兼容，kind 与 verifier 不一致被拒，路由可选请求体与 422，flow_started 日志不含 state 与 flow secret）；integration `test_web_login_feishu.py` **17 passed**（`.test-results/20261208-163049-22048`，新增端内登录与整页授权落到同一账号、各自的换 token 请求体）。8123 重启后实测：`{"in_client": true}` 返回端内字段，空请求体仍返回授权地址，非布尔值 422，日志分别记 `kind=in_client` 与 `kind=redirect`；普通浏览器打开 5173 登录页不加载 JSSDK、不自动登录。web：tsc 0 报错、`vite build` 通过（本机补装缺失的 `xlsx` 后）、eslint 0 error、`check:i18n-types`、文件体积棘轮、`verify:test-inventory`，vitest（auth、登录方式、layout、locales）162 通过，韩语条数校验已更新；JSSDK 的 SRI 用官方 CDN 文件复算一致。未覆盖：飞书客户端内实测全部未做（首次授权弹窗、静默登录、退出后不自动登回、拒绝后的兜底卡片、企业连接下的端内登录）；回调页是应用内跳转，若飞书按页面初次加载的地址校验，端内取码会失败并静默改走整页授权（日志可见 `in_client` 后紧跟 `redirect`）；Lark；CI 未运行 | Claude |
| 2026-12-08 | EIM-I9 P3 / EIM-I4 | P3 真实飞书验收，并修复验收中暴露的 I4 缺陷：原 `LarkOapiFeishuDirectoryClient` 首次调用时在事件循环里同步 import `lark_oapi`（Windows 本机约 20 秒、约一万个模块），既卡住整个 API，又落在 Provider 10 秒单次请求超时之内，服务重启后第一次查通讯录必然 `IDENTITY_PROVIDER_UNAVAILABLE`（网页企业登录没有重试，直接失败；onboarding 没套超时，所以此前没暴露）。先试过每进程在工作线程里加载一次、不计入请求超时：不再卡住 API，但重启后第一次企业登录的通讯录一步仍要 21.7 秒（SDK 导入 20.3 秒），超过 web 30 秒请求超时，浏览器显示「暂时连不上」。最终按 EIM-ADR-30 改为 `FeishuOpenApiDirectoryClient` 用 httpx 直接调 Auth V3/Tenant V2/Contact V3，API 进程不再加载 SDK（只留在 Channel worker），删除 `lark_oapi.py`，协议不变；非 JSON 的 5xx 改按可重试的 unavailable 处理；CONTRACTS §I4、ARCHITECTURE、RUNBOOK、ONBOARDING、TESTING_SECURITY、VERSION_BASELINE 同步，不做启动预热。本地环境改用企业自建测试应用、旧应用停用：飞书渠道凭据换成测试应用（本机缺渠道凭据主密钥，在忽略的本地配置补一把后重新加密保存），本地配置补 I6 身份密钥环；测试应用补开企业信息与通讯录权限并发布后，`scripts/onboard_feishu_identity.py --mode jit` dry-run 5 个动作 → apply → 再 dry-run 0 个动作 | MultiRAG `feat/feishu-login`（未提交） | Windows 本机（httpx 版）：改动文件 ruff、format，全量 mypy 203 文件，lint-imports 9/9；新 `test_feishu_openapi_directory_client.py` **48 passed**（移植原适配器全部用例，补非 JSON、连接错误与超时、业务码类型，子进程确认导入与调用都不加载 `lark_oapi`、不装事件循环）；Provider、onboarding、web_login、lark 契约单测合计 **179 passed**；identity/feishu/web_login/lark/provider 关键字单测 1782 passed，1 failed + 42 error 均为本机问题（本地沙箱需 POSIX、secure-leave e2e）；integration `test_identity_web_sign_in.py` + `test_identity_reconciliation_recovery.py` + `test_web_login_feishu.py` **44 passed**（`.test-results/20261208-144822-4404`）。真实飞书（测试应用，5173 web worktree + 8123；开关、绑定与回落三项在线程加载版上完成）：后台「登录与注册 › 企业连接」显示该连接（正常、自动开通成员），界面开启开关（PUT 200）；用飞书登录后没有新建账号，P1 建的外部账号经 `login_identity` 绑定为企业身份（active、按 user_id、已校验），成为连接租户 NORMAL 成员，个人 Tenant 保留；登录方式页显示「组织管理」、不能解除；无 `enterprise_refused`。经 Admin API 关掉开关后「组织管理」消失（不能解除的原因变为唯一登录方式），再用飞书登录走基础层：complete 200、无企业连接处理，绑定事件、企业身份与成员关系不变。换 httpx 后：独立进程冷查一次通讯录 1.42 秒（三步 0.68/0.30/0.43 秒，全程未加载 `lark_oapi`）；重新打开开关、重启 8123 后第一次企业登录 complete 200、无 `enterprise_refused`，企业身份当次重新校验（`verified_at` 更新），登录身份 `last_login_at` 同事务更新，账号、绑定事件与成员关系不变。未覆盖：该次 complete 的端到端耗时没有记录（浏览器资源计时缓冲已满），只知在 web 30 秒超时之内；首次经 EIM 登录补建个人 Tenant 未实测（该账号已有）；企业 TLS 检查 `open.feishu.cn` 时目录调用只用默认信任（与原 SDK 相同）；CI 未运行 | Claude |
| 2026-12-07 | EIM-I9 P3 | 网页飞书登录接入企业连接（EIM-ADR-29 第 5 点）。路由：飞书（不含 Lark）登录换到 profile 后，登录人的 tenant_key 若有开启 `web_login_enabled`、且应用就是登录 App ID 的企业连接（Provider Account），只走 EIM：I3 读绑定，I4 用该连接凭据查通讯录（每次登录都查），I6 在一个事务里绑定或复核并同步 App 范围登录身份，再由新的 I3 快照构造 Principal；这时基础层的注册方式与组织白名单不生效；连接不健康、缺身份密钥环或缺开通策略时一律拒绝、不回落基础层，关掉开关回到基础层。I6 绑定目标在已有绑定、预置身份之后新增「登录身份的主人」（同 App + open_id，binding method `login_identity`），机器人首次绑定同样适用；jit 可补 NORMAL 成员，link_only/preprovisioned 要求已有成员；任何冲突 fail closed、整笔回滚。首次经 EIM 登录网页时补建个人 Tenant。网页新结果 link_required / not_provisioned / not_a_member / directory_inactive / identity_conflict / enterprise_unavailable；组织管理的登录身份不能解除。迁移 `c7e9b1d3f5a7`：Provider Account 加 `web_login_enabled`（只用数据库默认值，旧 revision 的插入不提这一列）、binding event CHECK 接纳 `login_identity`；存在已开启的连接或 `login_identity` 事件时拒绝降级。Admin `GET/PUT /api/v1/admin/auth/feishu/enterprise-connections[/{id}]`，只有登录 App 的连接能开启。web：后台「登录与注册 › 企业连接」开关、回调页 6 个新结果、登录方式页「组织管理」标记。I21/I6 迁移测试的 scratch 库先用本迁移自己的 downgrade 回退（`tests/support/database.py::rewind_enterprise_web_login`）。CONTRACTS §3.1/§3.3/§3.13/§4.6、ADR-29 第 5 点、`api/web_login/README.md` 同步 | MultiRAG `feat/feishu-login`；web `feat/feishu-login`（未合并、未推送） | Windows 本机：MR 改动文件 ruff、mypy（配置范围 203 文件）、lint-imports 9/9；identity 与 web_login 相关 unit **518 passed**（web_login 单测 55 项，含路由先于基础层、拒绝结果映射、link_required 票据保留）；integration 14 个 identity/渠道/web 登录文件 **209 passed**（`.test-results/20261207-212538-84732`，含新增 `test_identity_web_sign_in.py` 27 项：各开通方式下按登录身份绑定、冲突整笔回滚、适配器路由与拒绝、迁移往返与拒绝降级），`test_db_bootstrap.py` **17 passed**；web：tsc（除本机未装 `xlsx` 的既有报错）、eslint 0 error、`check:i18n-types`、文件体积棘轮、受影响 vitest 129 通过。本机 8123 重启后本地库由 `b4d6f8a0c2e4` 升到 `c7e9b1d3f5a7`；Admin 8130 实测企业连接列表、未知连接 `not_found`、缺字段或非布尔 400、未登录 401；5173 后台页显示企业连接空状态。真实飞书验收见 2026-12-08 行；CI 未运行 | Claude |
| 2026-12-07 | EIM-I9 P2 | 网页飞书登录 web 层（yuehong136/web）。登录页改为对话式：先问邮箱，开启飞书时再选「用飞书继续 / 输入密码」，只开飞书或只开密码时直接给对应入口；记住的上次飞书账号只作展示。`/auth/feishu/callback` 每个 state 只完成一次（StrictMode 不重复 complete），随即从地址栏去掉 code/state；流程凭据按 state 存 sessionStorage，绑定发起的标签页。回调页按 outcome 给下一步：注册或申请、用邮箱密码关联已有账号、待审批、组织不允许时复制申请信息、取消授权或过期时重试。设置 › 登录方式：关联/解除飞书，只剩一种登录方式时不给解除，后端拒绝时在确认框里说明原因。管理 › 登录与注册（经 Admin 服务）：飞书开关、区域、App ID、只写的 App Secret（更换/删除/撤销）、回调地址，部署配置锁定的字段只读并标「部署配置」；注册方式、组织白名单、注册申请队列（批准/拒绝及冲突提示）。保存只发改动且可编辑的字段，并在前端先拦下后端会拒绝的组合（开启缺凭据、换 App ID 不换 Secret、回调地址非 http(s)）。飞书按钮按主流规格（Sign in with Google：40px 按钮、18px 标识，与其他登录方式同等分量），记住的账号像 Google 个性化按钮那样头像在前、飞书标识在后。中英韩三语。后端顺带：飞书 profile 带 `tenant_key`；`tenant_not_allowed` 与登录成功（`signed_in`、登录页 `linked`）的答复也带 profile，前者供申请文案，后者让登录页记住飞书头像 | web `feat/feishu-login`；MultiRAG `feat/feishu-login`（未合并、未推送） | web：tsc（除本机未装 `xlsx` 的既有报错）、eslint 0 error、i18n 硬编码棘轮 0 新增、`check:i18n-types`、文件体积棘轮、`test:api` 355 通过、`test:unit` 1979/1980（失败项为设置导航顺序断言，已随新入口更新并复跑通过；另 4 个文件因本机缺 `xlsx` 无法加载）、新增登录页/回调/设置/后台测试 44 项；本机 5173 + 8123 实测对话式登录、错误密码提示、设置页发起关联：飞书拒绝授权后回到登录方式，授权后因该飞书身份已绑定 P1 审批开通的外部账号而显示 `identity_in_use`，本地账号不变；登录页「用飞书继续」授权后以 P1 审批开通的外部账号登录并回到首页，退出后登录页出现「以…继续」（8123 未重启，头像随 profile 返回这条未实测）；Admin 8130 实测锁定字段展示、注册方式保存后还原。MR：web_login 单测 53 通过，`test_web_login_feishu.py` integration 12 通过（`.test-results/20261207-182536-28332`），mypy 通过。未覆盖：真实关联成功与新用户注册（测试飞书身份已被占用）、Lark 区域；CI 未运行 | Claude |
| 2026-12-07 | EIM-I9 P1 验收 | 用企业自建测试应用在本机做真实飞书验收（临时回调页代替 P2，8123 后端，本地开发库）。验收发现两处并已修：①公司网络把 `accounts.feishu.cn` 交给内网 TLS 检查（企业 CA 签发），后端按 certifi 校验失败、换 token 报 `provider_unreachable`；新增仅部署配置 `authentication.feishu.extra_ca_bundle_file`，PEM 只追加给飞书登录请求、不动全局信任，读文件的加固逻辑从 MCP delegation 抽到 `common/tls_trust.py` 两边共用（MCP 行为与报错不变）；②v3 token 端点收到 PKCE `code_verifier` 回 20049，与飞书授权页「使用 PKCE 时暂时搭配 v2」一致，`token_endpoint_version` 默认改 v2（v3 留作飞书支持后切换） | MultiRAG `feat/feishu-login`（未合并、未推送） | 真实飞书：拒绝授权 → `access_denied`；首登 → `account_not_found` + 票据（昵称、头像）；密码关联 → `linked`、账号变 hybrid；再登 → `signed_in` 同一账号、`last_login_at` 更新；重放回调 → `expired`；登录方式列表、解除关联 → 回到 local；申请开通 → `pending_approval`，待审再登仍 `pending_approval`；审批（registration_review 服务）后登录 → `signed_in` 新 external 账号（无邮箱无密码、个人租户 owner、根文件夹各一）；解除其唯一登录方式被拒 `last_sign_in_method`；密码账号设置页关联同一飞书 → `identity_in_use`。未实测：`not_in_app_scope`（需可用范围外账号）、组织白名单、open/closed 注册、驳回、Lark。本机：unit 新增/受影响 **138 passed**（MCP delegation 3 项主机已知失败与改动前一致，POSIX 权限分支由 CI 覆盖）；integration `test_web_login_feishu.py` `--suite db` **12 passed**；改完后重启再登一次仍 `signed_in`；ruff、全量 mypy 201 文件、lint-imports 9/9 通过 | Claude |
| 2026-12-07 | EIM-I9 P1 | 网页飞书登录基础层后端（EIM-ADR-29）。新增 `api/web_login/`：部署配置逐字段优先并锁定后台、后台 App Secret 以 Channel 密钥环加密且只写不读；不依赖 lark-oapi 的 httpx OAuth 客户端（PKCE S256，v3 token 默认、可切 v2，错误码映射到页面结果）；Redis 一次性流程与票据只存摘要；按 `(provider, App ID, open_id)` 认人，注册方式 closed/approval/open、组织白名单、本人用密码或已登录会话关联、不能解除最后一种登录方式。迁移 `b4d6f8a0c2e4` 新增两表；`/auth/login-options`、`/auth/feishu/*`、`/users/me/login-identities*`；Admin `/auth/feishu` 与注册申请审批；通用变量接口不再读写 `auth.feishu.*`。CONTRACTS §3.1 修订、新增 §3.15 | MultiRAG `feat/feishu-login`（未合并、未推送） | Windows 本机：新增 unit **50 passed**（OAuth/配置/流程 38 + 路由 12），既有 user 路由与配置/模型单测通过（bash 渲染与符号链接 7 项为主机已知失败）；integration `test_web_login_feishu.py` **12 passed**（`--suite db` 仅 PostgreSQL：开放注册事务、并发首登一账号、审批与失败回滚、拒绝后关联、票据 5 次烧毁、两条唯一键、组织白名单、停用账号、解绑规则、Secret 加密与锁定、Admin 路由）；`test_db_bootstrap.py` 与新 head 共 **28 passed**；ruff、全量 mypy（新包严格档）、lint-imports 9/9、async 门禁通过。真实飞书验收与 CI 未跑 | Claude |
| 2026-08-30 | EIM-O5 / CHN-O16 | `✅`：完成真实飞书请假预览安全纵切。仓库外幂等 bootstrap、独立本地 CA、显式 TLS trust、外部 overlay、最小 policy/grant、A6 独立库/migration、Stage A/B consumer-before-producer 编排、进程 ownership、doctor/probe/evidence verify 全部落地；真实 p2p 固定提示产生七字段原生表单，等待输入时完成 API/supervisor 重启，提交后同一交互显示 strict terminal v2 预览卡。验收中发现并修复 terminal outbox 在 API 切换瞬时 HTTP 503 后退出的问题，改为有界退避继续领取。当前同步 callback 只回 toast，结果卡到达前旧表单仍可再次点击；后端已在行锁内消费 state/nonce 并以 receipt/resume 唯一约束阻止第二个逻辑预览，该 UX 缺口另立 Channel 切片，不回改本任务安全结论 | MultiRAG `a546441368ba08862441119cdb7fd5be3fe620ac`；of_mcp `d81c209431ed1054817bf605239481a36fbd44cb` | 证据 `/Users/xldu/.local/share/multirag/secure-leave-e2e/evidence/eim-o5-20260830T060041Z-1847e961` 独立 verify 为 `status=verified`、5 文件、16/16 checks；callback/resume/terminal 各一次、无 safe_error、trace/A6 stage pair 对账、写调用全零。of_mcp verify **1010 passed / 2 skipped**、contract 零漂移；MR `make fix`、verify **2998 passed**、integration **227 passed**、smoke PASS、MCP compatibility **22/22** | Codex |
| 2026-08-28 | EIM-A6 secure policy snapshot 产出路径 | MultiRAG 的跨仓验收暴露出一个缺口：P3 要消费 of_mcp `profile=secure` 的 policy snapshot 来校验 grant，但仓库里只提交了 `local` 那份，而 `ofmcp contract snapshot --profile secure` 走完整 `build_gateway()` —— 要 requestState key ring、认证四件套、A6 的 DSN 与两把 HMAC key 加一个已迁移的库。**判读后缺口不是「secure 快照没提交」，而是「没有受支持的产出方式」**：那份快照嵌的是**已解析的** provider / enterprise subject 坐标（真实租户标识），且 `policy_revision` 是整份文档的 SHA-256，因此**逐部署不同** —— 提交它既泄漏部署信息，又会造出一份必然漂移的假契约。它是**部署期制品**，由运维产出后交给 MultiRAG。of_mcp 新增 `build_policy_snapshot()` 与 `ofmcp contract policy-snapshot --profile secure --out <仓库外路径>`：只要求 `OFMCP_GATEWAY_AUTH_*` 的 binding 覆盖，不要 requestState key、不要 DSN 与 HMAC key、不要活库；缺 binding 覆盖时 fail closed（绝不回退 `service.toml` 的测试默认坐标），profile 声明 proxy 服务时拒绝产出，写入仓库内任何 `contract/` 目录被拒。**MultiRAG 无代码改动**，本行只登记消费方的取用方式。 | of_mcp `e02478e`（`master`，已推送） | of_mcp 定向 **16 passed**（master）与 **17 passed**（与在途 EIM-M1 分支的合并树；多出的一条是该分支新增 binding 带来的 fail-closed 用例 —— 测试从 profile 实际声明推导 binding 名，不写死）；`uv run --locked ofmcp verify` 除本机固定的 Windows symlink 特权失败（`WinError 1314`，OS 特权问题）外全绿，**989 passed / 3 skipped**；`contract` 步零漂移；`git diff --check` 通过 | Claude |
| 2026-08-27 | EIM-A6 跨仓验收（MultiRAG caller）与跨仓 trace 闭合 | 第一次用 MultiRAG P3 动态签发的短期 bearer 在**真实 PostgreSQL 台账**上跑通 side-effect/single_use 工具，补上 of_mcp 单侧证据一直缺的那半边。**MultiRAG 无生产代码改动**：`common/observability.py` 的 `init_otel()` 早已是进程唯一 SDK 装配点，本次只用 `MULTIRAG_OBSERVABILITY__*` 打开。核实并更正了任务书两处前提：(1) MultiRAG 委托路径用的是**官方 MCP SDK 2.0.0**（`mcp.client.Client`）而非 FastMCP client，但 SDK 2 自己在 `mcp/shared/jsonrpc_dispatcher.py` 每次 outbound request 都开 CLIENT span 并 `inject_trace_context(out_meta)`，键名与 FastMCP 的 `TRACE_PARENT_KEY` 同为 `traceparent`，所以「只配 SDK、不手写注入」的结论成立、机制不同；(2) `FASTMCP_TELEMETRY_MODE` 在 MultiRAG 侧无关（SDK 2 不看它），只在 of_mcp 侧关键。另核实 `HTTPXClientInstrumentor` 只 patch `httpx`，MultiRAG 出站走 `httpx2`，因此不产生 HTTP header 传播，`_meta` 是唯一通道、与 of_mcp「HTTP 优先」不冲突。**两条卡点必须记进部署前提**：of_mcp 的 JWKS fetcher 是 `httpx2.AsyncClient(trust_env=False)`，跳过 `SSL_CERT_FILE` 只认系统信任库，且 `build_gateway_for_deployment` 没有 `jwks_fetcher` 注入口 —— 本机验收靠用户手工导入一次性 CA 完成，**生产必须用真实受信 TLS，不能靠这条**；`ofmcp serve` 在 Windows 上起不了 A6 durable backend（`anyio.run()` 给 ProactorEventLoop，psycopg 拒绝 async），本次用仓库外 launcher 先设 `WindowsSelectorEventLoopPolicy` 再调它自己的 `serve()`，**未改兄弟仓库源码**（对照：MultiRAG 自己在 `api/multirag_server.py` 用 uvicorn `loop=` 解决同一问题）。未做：HMAC/ES256 的 KMS 托管、真实 DNS/TLS、collector 部署、M3/M4 业务幂等与结果查询、remote-release 演练；**A6 保持 `🔵`** | MultiRAG 本次变更（仅 markdown，5 个文件）；of_mcp 只读消费 `743b049`，工作树保持干净 | 见 TESTING_SECURITY §3.7「EIM-A6 跨仓验收本机证据」：`production_ready=True`（真实 PostgreSQL、无 test-only override）、10 条启动期 fail-fast 逐条取反全部拒绝且无 DSN/口令/驱动名泄漏、409 `duplicate_operation` / 403 `replay_detected` / **Gateway 重启后同一枚 bearer 仍 409**（均 `no-store`、无 `WWW-Authenticate`）、落库审计 `trace_id` 等于 MultiRAG 侧 span trace id 且两仓 10 span 同属一条 trace、最小权限 runtime 角色对台账正文 42501、13 条脱敏针全部 absent、Gateway 全程只持 loopback 连接、Ecology OA 与飞书调用数为零 | Claude |
| 2026-08-27 | EIM-A6 入站 trace 来源修正 | 复核 FastMCP 官方实现后发现上一片（`9356c7c`）只提取 HTTP `traceparent` header，在**默认客户端路径上接不上**：FastMCP 的 client 在 `client/mixins/tools.py:182` 每次 `call_tool` 都调 `inject_trace_context(meta)`，把 traceparent 注入 **MCP `params._meta`** 而不是 HTTP header；而 FastMCP 自己的 `extract_trace_context` 跑在 `server_span` 里、`server_span` 又在 middleware **之后**才建立，A6 的 coordinator 就在 middleware 里，等它提取时审计早已记完。更糟的是上一版在 ASGI 层无条件建的 span 开了 SDK 后会成为 valid root，使 FastMCP 判定「已在 trace 中」而放弃 `_meta`，**主动破坏**了 `_meta` 传播。改为在**传输边界一次性、从所有来源、按明确优先级**解析：已签名的 A5 `trace_id` claim > HTTP traceparent > MCP `_meta` traceparent > 本地铸造；为此把 body 读取上提到边界（它本来就被授权 preflight 读，只是位置在 trace id 计算之后），顺带消除了读取与授权逻辑交织的旧结构。优先级与 FastMCP 自己一致，且因为提前接管 `_meta`，它稍后那次提取会正确让位，两者不再冲突。span 保留且必需 —— 不建的话当前 span 是上游那个 NonRecordingSpan、`set_attribute` 为空操作，A6 属性会被静默丢弃；我们的是传输层 span、FastMCP 的是 MCP 操作层 span，构成正常层级而非重复，故保持 `FASTMCP_TELEMETRY_MODE` 默认 `native`。**对 MultiRAG 的影响：无需编写任何注入代码**，只需配置 OTel SDK 让当前 span 有效 | of_mcp `064adb9`；MultiRAG docs / 本次提交 | 完整 `uv run --locked ofmcp verify` 本机 Windows **969 passed、3 skipped**，仅一条既有 symlink 特权失败；`ofmcp contract diff` 零漂移；`git diff --check` 通过。关键证据：`_meta` 里的 traceparent 落进真实 PostgreSQL 台账（这才是 MultiRAG 实际路径，只测 HTTP header 会给出看似通过、实际接不上的假证据）；两来源并存时 HTTP 优先；坏的 HTTP header 不废掉可用的 `_meta` | Claude |
| 2026-08-27 | EIM-A6 OTel 导出与入站 W3C trace | of_mcp 把 A6 的可观测面从「有代码但接不上」变成真实可用。核实到两件事：`OpenTelemetrySecurityTelemetry` 在生产代码里**从未被构造**；审计 `trace_id` 是**本地随机数**（`_current_trace_id()` 读 OTel current span，无 SDK 时恒为 INVALID，于是每次落到 `secrets.token_hex(16)`），因此跨仓毫无共享标识。新增 `ofmcp.auth.tracecontext` 提取入站 traceparent 并在其下另起 `mcp.request` server span。两个非显然点由实测定下：`TraceContextTextMapPropagator` 属于 **API 包**，所以**不装 SDK 也能**让审计 trace_id 等于上游；必须另起 server span，否则当前 span 是上游那个 NonRecordingSpan、`set_attribute` 是空操作，A6 属性会被静默丢弃（且实测 `ProxyTracer.start_as_current_span` 不会遮蔽已 attach 的远端 context，故无需守卫）。trace_id 优先级不变：A5 已签名 `trace_id` claim > 入站 traceparent > 本地铸造。只读 `traceparent`/`tracestate`，不用全局 composite propagator（避免把调用方可控的 `baggage` 读进遥测）。SDK 与 OTLP exporter 只在 `apps/gateway`、**默认关闭**，`packages/` 保持 opentelemetry-api-only。信任边界已写入文档：traceparent 由调用方提供，接受它是**关联污染而非权限提升**（trace id 不参与任何认证/授权/replay 判定），**remote-release 开闸前必须重新评估**。未做：MultiRAG 侧**出站** traceparent 注入（跨仓，另行审批）、collector 部署（P4）、HMAC KMS 托管 | of_mcp `9356c7c`；MultiRAG docs / 本次提交 | `uv lock --check` 通过；完整 `uv run --locked ofmcp verify` 本机 Windows **964 passed、3 skipped**，仅一条既有 symlink 特权失败（`WinError 1314`；该测试文件与其被测模块 `internal_actor.py` 均与 HEAD 逐字节相同，且同提交在 ubuntu-latest 上六步全绿）；`ofmcp contract diff` 零漂移；`git diff --check` 通过。关键证据：真实 HTTP + 真实 PostgreSQL 台账里落库的 `trace_id` 等于上游 W3C trace id；子进程隔离的真实 SDK 端到端确认导出 span 的 trace id 继承自上游、A6 属性在 span 上、metric 维度恰好是 effect/replay_mode/result 闭集 | Claude |
| 2026-08-27 | EIM-A6 fingerprint key rotation | of_mcp 把 A6 的一把 HMAC key 拆成两把，因为它们寿命相反：`request_fingerprint` 的值只在一次 claim 的保留窗口内被比较，而主体 hash 与 `mcp_call_id` 永久存在于 append-only 台账里。`fingerprint_hmac_keys` 改为 active-first ring —— active key 签名使台账收敛到新 key，命中 CONFLICT 时先用退役 key 复核 store 返回的在位记录，任一匹配即判为 409 而非 403；复核完全在 coordinator 内完成，**不改** `ReplayClaimStore` 协议。`identity_hmac_key` 保持单把不轮换（ring 对只产出、不比较的值没有意义），换它是需要单独评审的 re-keying 事件。**刻意不给审计 allowlist 加 key id 字段**（仍 25 列，无 migration、无契约变更）：该字段唯一用途是标注 identity key epoch，而 allowlist 的价值就在于加字段是一次被评审的事件；代价是 epoch 只能靠 recorded_at 加运维记录反推，若将来确定要 re-key identity，该字段必须在第一次轮换之前落地。退役 key 保留下限为 `最大 token TTL + retention_seconds + 时钟偏移`，命中时打 WARNING 并记独立低基数指标 `duplicate_retiring_key`，让「旧 key 何时可删」成为经验事实。配置沿用 OFMCP_REQUEST_STATE_KEY 的 JSON 数组范式，新增 OFMCP_GATEWAY_SECURITY_IDENTITY_KEY。另含 `ofmcp-a6-purge` 运维命令（幂等/有界/可重跑，调度留给 P4 部署形态）、修正一条从未匹配过任何东西的 filterwarnings 模块正则、以及对不存在的 `ofmcp.core.preflight` 的失效引用。未做：KMS 托管、OTel exporter、跨仓 trace、M3/M4、remote-release | of_mcp `bfa3c29` + `f0332c9`；MultiRAG docs / 本次提交 | `uv run --locked ofmcp verify` 本机 Windows **940 passed、3 skipped**（外加一条既有 symlink 特权失败，与改动无关）；GitHub Actions ubuntu-latest 上 `46de58d` 与 `bfa3c29` 两次 run **六步全绿、909 passed、2 skipped**，test 步含真实 PostgreSQL 容器仅 19.91 秒，确证 Docker 供给路径在 Linux CI 可用且那条 symlink 失败是本机 OS 特权问题；`ofmcp contract diff` 零漂移 | Claude |
| 2026-08-26 | EIM-A6 durable backend slice | of_mcp 新增 `packages/ofmcp-security-store`，以 PostgreSQL 实现跨实例原子 replay claim 与 append-only audit ledger。原子 claim 避开常见 `ON CONFLICT DO NOTHING` + `UNION ALL` 在 READ COMMITTED 下让竞争者拿到空结果集的漏洞（会把并发重复从 409 变成 503），改用不带 WHERE 的 `ON CONFLICT DO UPDATE` + 每次尝试新生成的 `writer_token` 判别胜负；dispatch/outcome 用 `MATERIALIZED` CTE + `FOR NO KEY UPDATE` + resolution 判别器区分不存在/已过期/非法迁移/幂等命中。判定时钟只有 DB 侧 `now_epoch()`；保留窗口锚在 `expires_at`，默认 900 秒并设 300 秒下限（内存实现的 30 秒会让行在 `record_outcome` 落库前被清理，把已成功的调用变成 503）。audit 的 25 字段 allowlist 由 schema 强制（一字段一列、无 jsonb，两侧钉住），append-only 用 `ENABLE ALWAYS` row+truncate trigger 并在启动期以 `tgenabled='A'` 校验；INSERT 不带 RETURNING，配列级 `GRANT SELECT (event_id)` 后 runtime 角色能追加却读不到台账正文。migration head `0001_a6_security_ledger` 严格 additive、`downgrade()` 一律 raise、启动期绝不自动迁移。两道独立门禁：`Profile` validator 禁止 enforce profile 选 memory 后端；`production_ready` 仍只由实现属性成立（类常量、不在 `__slots__`、要求只能由启动断言产出的 `VerifiedSchema` 凭证）。新增 `build_gateway_for_deployment` 作为生产装配唯一入口，类型上就没有 `test_only_*` 参数。psycopg 异常在 store 边界被换成净化域异常并在 except 块外抛出，DSN 不进异常链。未做：KMS/rotation、OTel SDK/exporter/跨仓 trace、M3/M4 业务幂等、remote-release 演练；未改 services/、未解除 `LEAVE_WRITE_DISABLED`、未开放 remote-release，飞书/OA/`doCreateRequest` 调用数为零 | of_mcp `46de58d`（未 push 时记录，CI 待跑）；MultiRAG docs / 本次提交 | `uv lock --check` 通过；A6/auth/Gateway/PostgreSQL 定向 **412 passed**；`uv run --locked ofmcp verify` 六步中五步绿，test 步本机 Windows **907 passed、3 skipped**，另有一条既有的 `test_file_signing_provider_rejects_symlink_and_active_key_mismatch` `WinError 1314` 失败（OS 缺 `SeCreateSymbolicLinkPrivilege`，`ofmcp-auth/src` 与该测试文件与 HEAD 逐字节相同，与本次改动无关；改动前基线同样只有这一条失败）；`ofmcp contract diff` 零漂移；`git diff --check` 通过。49 条 `postgres` marker 测试落在普通 `pytest -q` 内，夹具拿不到数据库时**硬失败而非 skip** | Claude |
| 2026-08-25 | EIM-O1 operator-tooling slice | 增加 Windows PowerShell 与 macOS/Linux POSIX P3 file-key bootstrap：显式生成未加密 PKCS#8 ES256/P-256 keypair，以 `kid` 隔离文件，拒绝相对路径、symlink/reparse point、非法 `kid` 和默认覆盖；落盘前验证 private/public PEM 与 DER 公钥摘要匹配，收紧 POSIX mode/Windows ACL，只输出 public fingerprint 与配置片段。新增跨平台配置、JWKS/of_mcp 接线、owner/服务账号、prepublish→switch→retain/remove、备份/泄露处置 runbook；默认 issuer 继续关闭。本项不交付 KMS、生产 DNS/TLS、网络策略、多副本 rotation barrier 或 rollout，O1 保持 `🔵` | MultiRAG / 本次提交（未部署） | POSIX 真实 OpenSSL 生成 + production `FileSigningKeyProvider` 定向 **9 passed**；Windows 安全契约静态门禁（当前 Mac 无 PowerShell，待 Windows 现场执行态复验）；`make verify` 8 import contracts、mypy 122 files、unit **2853 passed** | Codex |
| 2026-08-25 | EIM-U16 / CHN-U19 | 完成 U14 native-form resume 的 Provider 身份重建：只从 active ExternalIdentity、当前 revision presentation、generation-matched enabled binding、healthy exact Provider Account 与当前 Channel link 恢复 P4 `VerifiedProviderIdentity`，再按当前 grant/tool policy 重授权并签发新 bearer；缺失、歧义、停用和 tenant/provider/account 漂移全部 fail closed，不读取卡片字段、旧 token/claim 或模型参数，不扩大 side-effect。首次 live 的 `INTERACTION_REAUTHORIZATION_DENIED` 已转为同一真实飞书场景完整成功 | MultiRAG / 本次提交；本机临时 live | 定向 **61 passed**；真实 DB authority query 唯一解析；`make verify` **2850 passed**；强制 integration **227 passed**；live callback `claimed` attempt 1、resume `succeeded` attempt 1、interaction `completed`、terminal presentation `delivered`，safe error 全空，结果已持久化且仍为 preview/prepare | Codex |
| 2026-08-25 | EIM-L4 / CHN-X24 | 增加显式 `ofmcp-ecology-mock` contract simulator：验证真实形状的 RSA secret/userid，覆盖六个 auth/read/preview Ecology endpoint、OA-owned 工时和有界余额，第七个 `doCreateRequest` 永远 403；从不自动选中且不冒充 authority。accepted preview 改产严格六键 v2 terminal，当前用户/假种/起止/OA 时长/余额/执行边界进入有界 label/value；MR Host 保留 v1 只读兼容并对任意畸形结果 generic，飞书用无控件绿色 Card JSON 2.0 整卡替换。未放宽严格 P3/Provider/grant、未启用写工具或生产配置；2026-08-25 已通过本机真实飞书 form → simulator preview → v2 terminal CardKit live | of_mcp + MultiRAG / 本次双仓提交；本机临时 live | of_mcp `ofmcp verify` **607 passed / 2 skipped**、contract snapshot exact；MR focused **109 passed**、`make verify` **2846 passed**、MCP compatibility **22/22**；live 结果为模拟 OA 时长 4.0、余额 40.0，明确未创建草稿或发起审批 | Codex |
| 2026-08-25 | EIM-F10 | 两仓从 FastMCP `4.0.0b2` 精确升级到 `4.0.0b3`，MCP SDK 与 `mcp-types` 保持 `2.0.0`，lock 引入 b3 的 `uncalled-for` `0.4.0`。按 b3 正式依赖绑定复核 `Depends`/`CallArgument`，并重验 auth、mount/proxy、MRTR、structured output 与 legacy/modern 双向协议；未改变身份、policy、配置 schema、工具契约或 rollout | of_mcp `6fac5e6`；MultiRAG / 本次提交（未部署） | of_mcp `uv run --locked ofmcp verify` 六步全绿、**584 passed / 2 skipped**、contract 无漂移；MultiRAG `make verify` 全绿、**2817 passed**；`make mcp-compat` **22/22 PASS**；两仓 `uv lock --check` 与 `git diff --check` 全绿 | Codex |
| 2026-08-24 | EIM-I8 / CHN-X22 | CHN-X22 default-disabled durable reconciliation slice 本地完成，并以 `4a266c46` 收口恢复与节流；EIM-I8 保持 `🔵`。只扫描本地 account alias + active identity/User/UserTenant + 近期活跃主体，per-account checkpoint/keyset/target proof 与 DB-time lease/fence 跨进程续跑；共享同一 provider runtime，uncached probe 在事务外。前台 credential 只接受 HEALTHY，reconciliation 专用 seam 只允许 HEALTHY/DEGRADED；claim 在 Provider I/O 前写入 DB-clock per-account probe reservation（默认 1s、范围 0.1～60s），跨副本同样受限。NOT_FOUND 二次确认、NOT_IN_SCOPE 零 canonical 收紧、UNAVAILABLE 退避、clean full-cycle health recovery 与每周期收紧 circuit breaker 均 fail closed；不刷新 `last_seen_at`。admin snapshot 的 repr-hidden stable opaque `account_ref` 是 domain-separated SHA-256 对 tenant ID + 随机 provider account ID 取 128-bit 截断的诊断引用，不是 authority，且不回显 raw checkpoint/account ID、provider tenant/natural key/employee ID。无全员枚举、public admin route、配置启用、真库 migration 执行、重启或 rollout；风险感知 local fast path deferred | MultiRAG `d02261a6` + `4a266c46`（未部署） | 洁净树 `make verify` **2817 passed**；现有服务 integration **226 passed / 1 个既有 MinIO `SignatureDoesNotMatch`**，隔离匹配凭据 MinIO 全量 **227 passed**；MCP compatibility **22/22**；I8 初始安全 diff scan 覆盖 **15/15** production/migration surfaces、**0 findings**，恢复节流 follow-up 独立终审无 P0/P1；`uv lock --check`、diff-check 全绿 | Codex |
| 2026-08-24 | EIM-L2 / CHN-X20 modern correction | of_mcp `preview_leave_form` 对 modern `2026-07-28` 的 `end<=start` 不再 terminal：首次无效从 initial request id/state 切换到独立 correction id/state；连续无效可重复返回同一 correction form，Host 每个持久化 revision 使用 fresh one-time response nonce；只有合法窗口才调用一次 OA preview。legacy 协议保持 terminal error，所有无效轮次 OA/create/submit 零调用；未改 MultiRAG private wire、依赖、H5/URL、敏感写、authority 或 rollout | of_mcp `f9bda8d` | `uv run --locked ofmcp verify` **584 passed / 2 skipped**；security review **0 findings** | Codex |
| 2026-08-24 | EIM-I7 / CHN-X21 | `✅`：完成 managed-only Contact directory event consumer。只有 current generation-scoped preflight 广告 `identity_event_receipt=true` 才订阅四事件；旧响应缺字段、404/超时与非法响应均关闭 producer。事件经过 bounded/repr-safe normalization 与 private API，locked DB authority 复核后使用 PostgreSQL atomic receipt claim、per-identity stale floor、identity/account CAS 与 durable terminal state；合法 NO_LINK 零写，unknown created/updated 只 bump negative-cache fence、不 JIT，inactive/revoked 只单向收紧，scope 不枚举。durable semantic poison 保存 safe code 并 ACK/no redo，未提交 transient 才重试；account revision 是跨 API 进程 correctness fence，post-commit provider invalidate 仅加速。未改配置/依赖、未替管理员订阅飞书后台、未重启/部署/staging/live；I8 reconciliation 与 freshness fast path 后置 | MultiRAG / 本次提交（未部署） | 定向 unit **177 passed**；repository unit + integration **24 passed**、强制真 PostgreSQL **15 passed**；洁净树 `make verify`：8 条 import contracts、mypy **116 source files**、unit **2753 passed**；现有服务 integration **195 passed / 1 个既有 MinIO 凭据错误**，一次性匹配凭据 testcontainer 全量 **196 passed**；最终安全 diff scan 覆盖 **11/11** 生产面、**0 findings**；lock/diff check 全绿 | Codex |
| 2026-08-24 | EIM-L2 / CHN-X20 | `✅`：完成 p2p-only 低敏请假原生表单初始阶段。`preview_leave_form` 无外层业务参数，form 只含事假/年假/星光假/阳光假与起止日期/小时/半小时共 7 字段；绑定 `leave:read`、prepare/reusable、server-owned `leave_applicant`。接受后只做当前主体 OA preview，`doCreateRequest` 调用数为 0；写工具继续无条件禁用。终态仅允许 direct 或 FastMCP wrapper 的严格四键 envelope，message 必须单行/trimmed/printable/≤240，否则 generic。secure interaction 要求稳定 key ring，TTL 900s 大于 MR 600s；默认关闭、真实 authority 未配置、未 rollout。reason/身份/PM/CC/remark、群聊、H5/URL 与敏感写 deferred；初始实现的跨字段时间窗无效为 terminal failed，已由同日 of_mcp `f9bda8d` modern correction 行取代 | MultiRAG + of_mcp / 本次双仓提交（未部署） | of_mcp focused **114 passed**、完整 verify **580 passed / 2 skipped**、contract diff **breaking 0 / behavioral 0 / additive 1**；MultiRAG focused **89 passed**、`make verify` **2762 passed**、强制 integration **182 passed**、MCP compatibility **22/22**；安全 diff scan **0 findings** | Codex |
| 2026-08-24 | EIM-L1 | 完成独立 Leave 只读业务身份轨：三个读/预览工具消费 exact、server-owned `leave_applicant`，所有模式始终忽略 `oa_user_id`；service 固定 `subject_type=ecology_userid`，secure 只覆盖 issuer/tenant，type 漂移启动 fail-fast，dependency 再独立拒绝非 `ecology_userid` 主体。`verify_leave_request` 用同一响应执行 owner/workflow/form fence，输出最小化；两个写工具无条件 `LEAVE_WRITE_DISABLED` 且 OA 零调用。明确 Feishu `employee_no@feishu_contact` 不等于 Ecology userid/workcode；仍默认关闭，未配置真实 OA/HR authority，未实现 L2/U7/I7/I8 或 rollout，M1 继续 medic-only | of_mcp code + 双仓账本文档 / 本次工作树 | focused core + gateway + proxy + leave **146 passed、2 skipped**；`uv run --locked ofmcp verify` 六步全绿，test **556 passed、2 skipped**；contract diff **breaking 0 / behavioral 7 / additive 0**（service + gateway），已审查 snapshot 与当前生成结果一致 | Codex |
| 2026-08-24 | EIM-I5 / CHN-X19 | 完成 default-disabled enterprise-subject resolver/service/repository 与 Channel 可选组合：五态闭合，`RESOLVED` 只从数据库回读生成 evidence，同槽换值/跨 user 占用进入 conflict，negative 单向收紧，`UNAVAILABLE`/fatal 零写；Feishu 内建 authority 只证明逐字 `employee_no@feishu_contact`，不推断 OA workcode。沿用 I2 表、无 migration；未启用配置、未重启/部署/发真实流量，未实现 I7/I8 freshness、真实 OA/HR 或 leave 业务 | MultiRAG / 本次提交 | 定向 unit **87 passed**、真 PostgreSQL **10 passed**；`make verify` **2663 passed**；强制 integration **181 passed**；`make mcp-compat` **22/22 PASS**；final P0/P1 audit **no blockers** | Codex |
| 2026-08-24 | EIM-U15 / CHN-X15 live | 经用户批准完成单机临时真实飞书 native-form E2E：使用 loopback TLS、严格 P3 verifier 与 tenant/user/agent/revision/resource/scope 精确 grant；CardKit form submit 先 durable receipt，再由 API background worker 重新验证并驱动 U14 resume 与第二次 MCP 调用，最终整卡替换原消息。失败优先修复飞书 300302 `update_multi`、`date_picker` 的 `YYYY-MM-DD ±HHMM` 规范化，以及 RESPONSE_INVALID 保留 interaction/fresh-nonce 重投；坏密文/映射继续 terminal fail closed。未升级依赖、未改 RAGFlow 主循环或 `of_mcp` 生产行为；H5/URL、敏感写与生产 rollout deferred | MultiRAG `41675183` 后续工作树修复；本机临时 rollout | `demo-004` live：callback receipt `claimed` attempt 1、resume job `succeeded` attempt 1、interaction `completed`、同一 message terminal `delivered`/ACK，safe error 全空；定向 **43 passed**；`make verify` **2620 passed**；`REQUIRE_SERVICES=1 make integration` **172 passed** | Codex |
| 2026-08-23 | EIM-U15 / CHN-X15 | 完成默认关闭的飞书 CardKit native form 本地实现：U14 pause 经 generation-scoped delivery claim/ACK 投递安全 form/terminal，app-bound WebSocket callback 在 encrypted durable receipt 提交后快速 ACK，API 后台重新解析 verified Principal、claim 当前 revision 并由 U14 重授权/恢复；P0 lease/tool-gate/identity-TTL 与未知结果继续 fail closed。H5/URL 和敏感写 deferred；未升级依赖、未改 `of_mcp` 或 RAGFlow 主循环。未执行真实 migration/config、API/worker 重启、producer 启用、部署或飞书 live | MultiRAG / 本提交 | `make verify` **2610 passed**；`REQUIRE_SERVICES=1 make integration` **172 passed**；`make mcp-compat` **22/22 PASS**；`make smoke` **PASS**，仅证明现有运行服务健康，不是 U15 rollout 证据；`uv lock --check` 通过；Alembic single head `d8f0a2b4c6e8`；final P0/P1 audit **no blockers** | Codex |
| 2026-08-22 | EIM-U14 | 完成默认关闭的双仓持久交互 Host：MultiRAG 将 modern MRTR 与显式 legacy ask-before-effect guard 归一为不进入模型的 transport-neutral pause，以 AES-256-GCM key ring 加密原参数、输入请求/响应、requestState、outputSchema 与结果；PostgreSQL revision/CAS、response idempotency、DB-time `SKIP LOCKED` lease、重启恢复和只读/prepare replay fail closed。每轮恢复活查 identity/membership/server/grant/policy 并换发 bearer；结果按暂停时 outputSchema 再校验。of_mcp 在 root 注入稳定可轮换 `RequestStateSecurity`，提供 modern/legacy guard helper 与真实 HTTP 兼容工具。RAGFlow 同步区只保留 connector/composition seam，并新增逐上游 commit 退出判据。未启用真实 key/config、未迁移真实数据库、未重启/部署/发送真实流量；U15 renderer、side effect Confirmation/业务幂等仍在围栏外 | MultiRAG / 本次提交；of_mcp / 本次提交 | 定向 MultiRAG interaction unit **24 passed**、真 PostgreSQL **4 passed**；`make verify`：Ruff、8 条 import contracts、async DB gate、mypy **108 source files**、unit **2510 passed**；`REQUIRE_SERVICES=1 make integration` **167 passed**；`make mcp-compat` **22/22 PASS**；只读 `make smoke` 对未重启的旧运行实例六组件全绿，不是 U14 rollout。of_mcp `ofmcp verify` 六步全绿：Ruff、format、ty、3 条 import contracts、**514 passed、2 existing skipped**、contract snapshot 无漂移 | Codex |
| 2026-08-22 | EIM-F9 | 按 MCP SDK 2 官方 registry 把 legacy 从单日期修正为 handshake era：MultiRAG 用 typed wire oracle 双方向覆盖 `2024-11-05`、`2025-03-26`、`2025-06-18`、`2025-11-25` 与 modern `2026-07-28`，未知 revision 结构化拒绝；of_mcp A5 proxy factory 只把已知 handshake revision 映射为官方 `legacy`、只精确镜像 modern，未知/空值在创建 backend client 前 fail closed。新增 SDK registry review ratchet，未升级 FastMCP b2、未改配置 schema/公共 API、未重启/部署/发送真实流量 | MultiRAG / 本次提交；of_mcp / 本次提交 | 失败优先：of_mcp 新分类测试先 **4 failed、6 passed**，修复后定向 **20 passed**；两仓跨模块定向分别 **38 passed** / **285 passed**。`make mcp-compat` **22/22 PASS**；MultiRAG `make verify`：8 条 import contracts、mypy 100 files、unit **2477 passed**；of_mcp `ofmcp verify` 六步全绿、**499 passed、2 existing skipped**、3 条 import contracts、contract snapshot 无漂移；两仓 `git diff --check` 通过 | Codex |
| 2026-08-22 | EIM-A5 | 完成 mount/proxy 内部委托：独立 internal actor issuer/keyset/service audience，scope/TTL attenuation，逐逻辑操作新 bearer 与 `ProxyClient`，禁止透明转发外部 Authorization；FastMCP 4 异步 request-scoped factory 精确镜像 modern `2026-07-28`/legacy era，内建 cache 只保存 raw catalog、用户可见性逐请求应用，远端 direct call 再授权。新增独立 proxy Resource Server/PRM、mixed mount/proxy registry 与 audit schema v2 `parent_jti_hash`；未改依赖版本，未配置真实 key/TLS、重启、部署或发送真实流量 | of_mcp `5b4162a`；MultiRAG docs / 本次提交 | 失败优先覆盖缺模块、默认 auto era、raw catalog mode 与 service resource drift；定向 **256 passed**。`uv run --locked ofmcp verify` 六步全绿：Ruff、format **128 files unchanged**、ty、3 条 import contracts（134 files/530 dependencies）、**484 passed、2 skipped**、contract snapshot 无漂移；`git diff --check` 通过 | Codex |
| 2026-08-13 | EIM-P3 | 完成默认关闭的 request-scoped MCP delegation：严格消费 A4 secure format-2 policy 与 MR format-1 grant snapshot，复算 revision 并拒绝可写/歧义 authority；精确绑定 Principal、tenant、published Canvas agent/revision、server/resource/audience、canonical tool、scope、policy/grant revision 与 generation。模型 alias 与 wire authority 分离，未授权 tool 不暴露；有界 cache 只保存 grant/scope decision，ACR/AMR/enterprise subject 每次重验。SDK 2 operation-scoped `httpx2.Auth` 每次逻辑调用新签 token/JTI，同次 initialize/call/retry 复用，完成即关 client；legacy 未登记 server 不回归。未新增 DB/public token API，未改 of_mcp、生产配置或真实数据；未配置 key/secure snapshot/grant，未重启/部署/发真实飞书或 MCP 消息 | MultiRAG / 本次提交 | 失败优先：新增模块先收集 `ModuleNotFoundError`；定向 **109 passed**，扩大 Agent/MCP/A2 **178 passed**，Channel execution **88 passed**；`make mcp-compat` **13/13 PASS**；`make fix` 全绿。`make verify`：Ruff、8 条 import contracts（853 files/2695 dependencies）、async DB gate、mypy **100 source files**、unit **2470 passed in 38.86s**。只读 `make smoke` 六组件全绿，但运行实例未重启，不是 P3 rollout。未跑 integration（无 DB/存储/检索变更） | Codex |
| 2026-08-13 | EIM-A2 | 完成默认关闭的进程内 Authorization issuer、A1 production issuance policy、vendor-neutral signing operation、严格 P-256 file provider 与 public root JWKS。启用配置固定 issuer/client/resource/audience/scope/enterprise authority；Principal 是唯一主体来源，token 固定 ES256/`at+jwt`/`mcp_access`、至多 300 秒/4096 bytes，条件 claims 只投影真实证据且不猜 `amr`。private PEM path/异常/repr/log 脱敏并要求 absolute/non-symlink/regular/当前进程 owner 0400/0600；active private/public 匹配，provider snapshot 有界；轮换机器守住 prepublish→switch→旧 key 至少 630 秒。唯一公共面为 `GET /.well-known/jwks.json`，没有公开 token endpoint。P3 bearer 注入、A5/A7/A8、真实 key/KMS/DNS/TLS/多副本轮换/重启/部署均未执行 | MultiRAG / 本次提交 | 失败优先：新增实现前定向收集 **2 errors**；安全边界新增用例先 **4 failed** 后转绿。A1+A2 定向 **130 passed**；定向 mypy **8 source files**；临时 P-256 动态 token/JWKS 被 of_mcp production `StrictMcpAccessVerifier` 接受且未输出 token/key。`make fix` **1275 files unchanged**；`make verify`：Ruff、**8** 条 import contracts（848 files/2679 dependencies）、async DB gate、mypy **95 source files**、unit **2450 passed** 全绿。只读 `make smoke` 对仍运行旧代码的 API：ping/healthz HTTP 200、六组件 `ok`；不是 A2 rollout。未跑 integration（无 DB/存储/检索变更） | Codex |
| 2026-08-13 | EIM-P2 / CHN-X18 rollout | 本机 API 重启加载 `4165d439`（包含 P2 `549cc9c6` 与后续 I4 asyncio 兼容修复）；supervisor 与两个飞书 worker 未重启，旧 consumer 继续兼容。真实飞书分别完成 Canvas、Dialog 各一条新对话；本次只验证 private execution/owner/context 装配，不宣称完整 Channel UX smoke、真实 Memory 写入或 MCP 工具调用 | MultiRAG / `549cc9c6` + runtime `4165d439` | `make smoke` ping/healthz 六组件全绿；近 30 分钟 Redis event `completed=2`、owned session `2`、legacy raw `0`；数据库 Canvas/Dialog 各 1 条且空 owner 均为 `0`、缺失 session `0`；两个 runtime connected、runtime/API error `0`。Canvas DSL 含 Agent、Retrieval、Message 与 MCP 配置，但无 `memory_ids`；真实 Memory 隔离继续由当前 `msgStoreConn` backend integration 证明 | Codex |
| 2026-08-13 | EIM-P2 / CHN-X18 | 完成 private execution Principal 全链传播：新增 frozen/slots、repr-safe 的 `RunContext`；Channel target executor/driver 把 C3 同一 Principal 显式送入 Dialog/Canvas，在 `Graph.load()` 前进入 Agent/RAG/Memory/Canvas component workflow，并给 MCP session 注入 instance-local opaque call context。LINKED 的 session/Memory user key 只取可信 `Principal.platform_user_id`，Memory ID 精确校验 tenant，DSL `user_id` 不能覆盖；NO_LINK 与非 Channel 调用保留 legacy。未改 wire/schema/迁移/启动/路由，未签 token、未取 credential、未发 bearer；未重启、部署或发送真实飞书消息。另按当前代码同步 of_mcp README 的 A4/A6 状态 | MultiRAG / 本次提交；of_mcp docs / 单独提交 | 失败优先：新增模块前定向收集 **4 errors**；修复后定向 **92 passed**。`make fix` 全绿；`make verify`：Ruff format/check、**8** 条 import contracts（842 files/2663 dependencies）、async DB gate、mypy **90 source files**、unit **2415 passed in 31.09s**。`REQUIRE_SERVICES=1 make integration` **163 passed in 23.63s**；其中当前 `msgStoreConn` backend 同租户双用户隔离 **1 passed**。未改启动/路由，故未跑 smoke；of_mcp `uv run ofmcp verify` 六步全绿，**453 passed、2 skipped**，contract 无漂移 | Codex |
| 2026-08-13 | EIM-P2 / CHN-X18 交接准备 | 为零上下文实施冻结 P2 边界并保持任务 `⬜`：C3 full Principal 从 `TrustedChannelContext` 显式传播到 Dialog/Canvas Graph、Agent/RAG/Memory/Canvas workflow 与 MCP call context seam；LINKED 禁止 `principal_id or ""` 静默匿名和 DSL 覆盖，NO_LINK 保留显式 legacy；Memory 至少按 tenant + platform user 隔离；MCP 只接进程内 context，不签 token、不取 credential、不发 bearer。补齐 Channel 映射、双账本维护义务、当前代码断点、backend-aware 测试矩阵和独立 workflow/run-platform 非目标；同时修正 C1/C2 历史快照、I7/I8 目标快速路径、低风险 card action operator、I4.1 live、O9/完整 UX smoke 与飞书 reaction scope 等陈旧表述。本条只改文档，未启动 P2 运行时实现或部署 | MultiRAG / 本次提交 | 14 份文档、**161** 个相对链接存在、code fences 平衡、陈旧/credential-like 样式扫描与 `git diff --check` 通过；`make verify` 全绿：Ruff format **1262 files**、Ruff check、**8** 条 import contracts（841 files/2656 dependencies）、async DB gate、mypy **89 source files**、unit **2405 passed in 33.35s** | Codex |
| 2026-08-13 | EIM-C3 / CHN-X7 | verified consume 完成并标记 `✅`：成功 claim 后按 authority→initial I3→I4→I6→final I3→P1 提升 Principal；linked assertion/authority/proof 损坏 fail closed，NO_LINK 保留 legacy anonymous；Redis session 使用 tenant/principal owner envelope，legacy raw 仅 NO_LINK 可续用，Dialog/Canvas 既有行再做 owner 纵深校验；claim 一开始即占满 dedupe window，所有 post-claim 失败/取消写 full-window tombstone。当前仅完成 Principal promotion 与 `principal_id` target/session ownership，未做 P2 全链 Principal 传播或 A2/P3 MCP token | MultiRAG / `0ded51ff` + live `2b0482c7` | C3 定向 **203 passed**；`make verify` **2403 passed**；`REQUIRE_SERVICES=1 make integration` **162 passed**。12:42 API 重启到 `v0.9.9-579-g2b0482c7`，`make smoke` 六组件全绿。真实飞书 live 覆盖 **2/2** account；四条 alias 收敛到一个 active ExternalIdentity 和一个 canonical User，只有一条 valid NORMAL membership 与一条 BindingEvent；Canvas、Dialog 各一条本次 Principal owner 记录且空 owner 为 **0**；Redis completed/replied 存在、processing/failed 为 **0**。证据不含完整 app/tenant/account/user 标识或 Secret | Codex |
| 2026-08-13 | EIM-I6.1 / CHN-X17 | 新增受控企业连接 onboarding：只从现有 Channel 解密凭据，默认 dry-run 在数据库事务外调用官方 Auth V3 + Tenant V2，并生成有时效、进程内一次性、不可篡改的脱敏计划；显式 apply 在 fresh transaction 中锁定并复核 Channel/Secret generation 与 tenant/provider ownership，幂等创建或复用 Provider Tenant/Account、`jit` policy 和 Channel link，拒绝跨租户 rebind、策略漂移和重复消费。Identity HMAC 使用独立至少 32-byte keyring，不复用 Channel 加密 key；真实 key 仅注入 API 进程的 mode `0600` secrets env，不进仓库、supervisor/worker 参数或日志。未新增公开 HTTP/UI，也未接 C3/X7 | MultiRAG / 本次提交 | 一处真实飞书应用最初因缺 Tenant V2 企业信息只读权限而 fail closed；管理员补齐最小权限并重新发布后，两个 Channel 的 Auth V3/Tenant V2 dry-run 均通过且 tenant 相同。atomic apply 最终计数 Provider Tenant/Account/Policy/Link = **1/2/1/2**；两 account 均 `healthy`、revision 1，policy 为 `jit`、TTL 300、revision 1；两个 Channel 各重放一次均 **0 action** 且计数不变。六张用户身份 sidecar 均为 0，`User/UserTenant` 计数不变。`make verify` **2316 passed in 36.68s**；`REQUIRE_SERVICES=1 make integration` **159 passed in 17.36s**；`make smoke` 六组件全绿；安全终审 **NO BLOCKER** | Codex |
| 2026-08-13 | EIM-C2 / CHN-X6 | 飞书 worker 完成 structured identity emit：transport DTO 有界且 repr 脱敏，事件 header tenant 与 open ID 必填，存在的 user/union ID 全保留；可选 sender tenant/app 分别与 header tenant/本地配置账户核对，app 不进入 assertion。Bridge、regenerate、runtime client 透传 identity，同时 legacy subject/conversation 与无 identity 请求保持兼容。execution resolver 仍不 consume，Principal 仍为空 | MultiRAG / `896c582d` | C2 定向 **104 passed in 2.03s**；独立兼容矩阵 **153 passed**；安全扫描 **0 findings**；`make verify` 全绿（8 imports、mypy 86、unit **2265 passed in 37.20s**）；`make smoke` ping/healthz 六组件全绿。10:08 重启 supervisor 后两个飞书 worker（generation 2/11）connected；约 10:10 真实消息记录 identity/tenant present、三种 identifier kind、count 3 的脱敏结构，private execution HTTP 200 并完成。Canvas 为 `user_id=""`、`exp_user_id=null`、errors 为空；10 张 EIM sidecar 零行。不宣称 Contact/I3 consume、数据库映射或 Principal | Codex |
| 2026-08-13 | EIM-I2.2 / CHN-O15 | C1 切换暴露存量库 bootstrap 顺序缺陷：model-first 在 Alembic 安装 I2.1 父复合唯一键前尝试创建 Link，API 在 serving 前 fail closed。`bd3df59d` 统一 fresh create→stamp / stored migrate→model-first 两条路径，迁移失败不继续建表，独立 init-data 入口复用同一编排。恢复前确认误建的 9 张 identity sidecar 全部零行且无外部依赖；用户理解风险并明确豁免备份后，以白名单、无 `CASCADE` 的事务删除，再由正式 Alembic 升至 `b4c6d8e0f2a4 (head)` | MultiRAG / `bd3df59d` | bootstrap unit **8 passed**；隔离真 PostgreSQL old-schema→head **2 passed**；identity/bootstrap schema **49 passed**；隔离完整 `make verify` 全绿、unit **2226 passed in 69.49s**；完整 integration 的 identity/迁移路径通过，套件 **128 passed / 1 个既有 MinIO `SignatureDoesNotMatch` 环境失败**；I2.1/I6 表、复合 FK、唯一约束、partial index、原业务数据计数与新 API 六组件 smoke 均验证 | Codex |
| 2026-08-13 | EIM-C1 / CHN-X5 | private execution consumer 完成 optional structured assertion tolerate：legacy 三字段与旧 request bytes 不变，nested extra-forbid 拒绝 authority 夹带，resolver 不 consume；公开 `channel-api/v1` 不变。CHN-O15 恢复后，C1 前 producer 等价的 legacy-shape 飞书请求被新 API 接受并完整执行。恢复后 worker 是新进程，不宣称旧 PID 跨版本存活；C1 对生产 emitter 文件零 diff | MultiRAG / `536a1ea5` | 隔离等价 `make verify` 全绿：unit **2223 passed in 32.28s**，全部静态门禁绿；C1 三文件 **74 passed in 12.94s**；新 API smoke 全绿，活体形成 completed execution claim、session 与终态会话记录。请求无 structured identity、resolver `principal_id` 为空、identity sidecar 零写入；不宣称 emit/consume/Principal | Codex |
| 2026-08-07 | EIM-F0 | 建立企业身份与 MCP 授权权威文档集；核验飞书/MCP 最新官方文档、PyPI 版本和参考仓 HEAD | MultiRAG docs / 本次提交 | 文档互链与本地路径检查；版本来源见 VERSION_BASELINE | Codex |
| 2026-08-09 | EIM-F0 | 按当前 Channel 代码和官方/主流飞书项目重构体验路线：新增 ReplySession/渐进式回复基线，拆开 SDK、普通 UX 与敏感确认依赖，登记 U0/U4-U7 和 CHN 映射 | MultiRAG docs / 本次提交 | PyPI/官方仓 HEAD 复核；任务 ID 双向检查；相对链接和 `git diff --check` | Codex |
| 2026-08-09 | EIM-U0 / CHN-X9 | 完成 worker 侧类型化 `message_delta/message_completed/execution_failed` 流；`stream()` 统一 command/header/HTTP/SSE/超时/完整性/session/安全错误与跨 delta reasoning 过滤，`ask()` 仅聚合同一流；BindingBridge 改为 `stream() -> ReplySession`，普通 Channel 默认 buffer，成功只发送一次，部分结果失败时丢弃并发送安全提示。未改服务端 SSE wire，未实现 CardKit/U1；`ask()` 只为迁移/回滚保留，新代码禁用，待生产调用归零且 U1 稳定后单独删除 | MultiRAG / `feat(channel): stream execution replies (EIM-U0, CHN-X9)` | 定向 `test_channel_runtime_client.py test_reply_session.py test_binding_bridge.py`: **50 passed in 0.26s**，覆盖有序 delta、DONE/非法/中断/超时/未知事件、安全码、跨片 reasoning、跨片截断、ask 单路径、ReplySession 全状态机/发送失败、Bridge 去重/reset/顺序/异常与 tombstone；`make fix`: Ruff 全绿、1175 files unchanged；`make verify`: format/Ruff、6 import contracts、async DB gate、mypy 62 files 全绿，unit **1641 passed, 1 warning in 25.60s**；`git diff --check` 通过 | Codex |
| 2026-08-09 | EIM-U1 / CHN-U8 | 飞书 `begin_reply()` 落地 Typing、CardKit JSON 2.0 单卡流式更新、250ms/4 QPS 节流、严格 sequence、确定性 stage UUID、final flush/finish；独立 Markdown/post/text renderer 拒绝非 HTTPS 链接、外部图片、原始 mention 与 `@all`，表格/未闭合代码块安全降级。Typing 与首卡并发启动，慢 reaction 不阻塞卡片且终态迟到会自动清理；create/reply/patch 失败继续消费同一次 execution stream，最终 post→text fallback，不重跑 Agent；finish 单独失败不重复交付。已读回执注册安全空处理器，`lark-oapi` 下界提升到仓库验证过的 1.7.1，manifest 声明 streaming cards | MultiRAG / `feat(channel): stream Feishu CardKit replies (EIM-U1, CHN-U8)` | 定向四文件 **66 passed in 2.48s**，覆盖 SDK request builder、Typing/慢 reaction 首卡不阻塞、节流/sequence/final、renderer、terminal state、reaction/card/post/text 全降级、同 UUID fallback、CardKit 故障 execution 只调用一次与 `message_read_v1` processor；`make fix` Ruff 全绿；`make verify` format/Ruff、6 import contracts、async DB gate、mypy 62 files全绿，unit **1658 passed, 1 warning in 26.53s**；`uv lock --check` 与 `git diff --check` 通过 | Codex |
| 2026-08-09 | EIM-U8 / CHN-U11 | `FeishuReplyTransport` 声明为运行时可检查 Protocol，恢复 beartype 对渐进式 reply session 构造入口的 transport 参数校验；同步订正 UX 基线中的 U1 实现状态 | MultiRAG / `fix(channel): restore Feishu reply runtime checks (EIM-U8, CHN-U11)` | `test_feishu_reply.py` **15 passed in 0.22s**，覆盖运行时结构检查、无关实现拒绝和告警升级为 error 的全新进程 import；现场复现命令修复前 exit 1、修复后零输出 exit 0；`make verify` format/Ruff、6 import contracts、async DB gate、mypy 62 files 全绿，unit **1661 passed, 1 unrelated warning in 25.46s**；`git diff --check` 通过 | Codex |
| 2026-08-09 | EIM-U9 / CHN-U12 | 飞书流式卡片改为自适应增量合并：首个正文快速显示，后续默认合并 16 个新字符或在持续输出 1s 后更新；下一轮窗口从 CardKit patch 返回后计时，避免同步 RTT 造成背靠背四字刷新；final flush 语义不变 | MultiRAG / `fix(channel): coalesce short Feishu card deltas (EIM-U9, CHN-U12)` | 定向两文件 **34 passed in 0.33s**，覆盖四字中文 delta 合并、1s 上限、2s 模拟 RTT 与既有 final flush/sequence/fallback；`make verify` format/Ruff、6 import contracts、async DB gate、mypy 62 files 全绿，unit **1664 passed, 1 unrelated warning in 25.23s**；`git diff --check` 通过 | Codex |
| 2026-08-09 | EIM-U10 / CHN-U13 | `append()` 改为非阻塞后台刷新：250ms 定时器、单 patch 在途、latest-value 待发合并，终态 drain 后强制 final patch/finish；保留 strict sequence、delivery UUID 与 card→post→text 降级。CardKit 显式配置 70ms/1 字/`fast` 客户端打印节奏；设计对照官方流式卡片文档、Channel SDK、OpenClaw、LangBot 和 shareAI-lab 快照源码 | MultiRAG / `perf(channel): decouple Feishu card flushing (EIM-U10, CHN-U13)` | 六个飞书/Bridge 定向文件 **95 passed in 2.84s**；覆盖 append 不等待慢 patch、1 running + latest pending、独立定时 flush、terminal drain/final、客户端配置与后台失败 fallback；`make fix` 1177 files unchanged；`make verify` format/Ruff、6 import contracts、async DB gate、mypy 62 files全绿，unit **1665 passed, 1 unrelated warning in 23.41s** | Codex |
| 2026-08-10 | EIM-U11～U13 / CHN-X13、U14、U15 | 定案 MultiRAG Channel 执行架构：Provider 与目标正交，Dialog 是主目标并迁移到 detached CAS，Canvas 是扩展目标并保留独立 candidate CAS；能力取 Provider/Target/RunPolicy 交集，worker 继续无数据库；候选 GC 移出请求热路径。EIM-O4/CHN-O14 durable run ledger 挂起到真实恢复需求成立 | MultiRAG docs / 本次变更 | 核对当前 `TargetExecutorRegistry`、`runtime_client`、`ChannelSessionManager`、Dialog/Canvas completion；刷新 RAGFlow、DeerFlow、Open WebUI、LangBot HEAD 与官方执行/持久化资料；相对链接、ID 双向 grep、`make verify` | Codex |
| 2026-08-10 | EIM-U11 / CHN-X13 | 删除目标命名的通用 session manager，落地 Dialog/Canvas 私有 driver/history transaction；新增 Provider × Target × RunPolicy 纯能力交集、每次 worker 启动一次的脱敏 preflight、Bridge 最小 action 注册和服务端 regenerate/retry 二次授权。Canvas replay 对未知、已淘汰或副作用图 fail closed，纯文本 Message 保持可用；不修改 `RuntimeBindingConfig`、execution SSE 或 MultiRAG completion 同步区 | MultiRAG / `refactor(channel): add target drivers and capability negotiation (EIM-U11, CHN-X13)` | 定向 **160 passed**；真实历史事务 **4 passed**；worker 导入图无 SQLAlchemy/`api.db`；`make verify` 6 import contracts、mypy 63 files、unit **1744 passed** 全绿；完整 `make integration` **20 passed**；`git diff --check` 通过 | Codex |
| 2026-08-10 | EIM-U11 / CHN-X13 | 将失败/取消卡的用户操作完整收口为 retry：卡片文案改为“重试”，保留独立 `reply_retry`/opaque action/Bridge kind，toast 和后台 task 名同步区分；retry 仍映射普通 `operation=message`，FINAL 的 regenerate 语义不变 | MultiRAG / `fix(channel): distinguish retry interaction copy (EIM-U11, CHN-X13)` | Feishu Reply + Bridge **49 passed**；覆盖 ERROR/CANCELLED、scheduler unavailable、旧失败卡和任务名；`make verify` unit **1748 passed** 且全部静态门禁绿；`git diff --check` 通过 | Codex |
| 2026-08-10 | EIM-U11 / CHN-X13 | 订正 retry 的 execution 映射：普通失败继承 `message`，失败/取消的 regenerate 继承 `regenerate`，FINAL 卡仍强制 regenerate；不新增 `retry` wire operation | MultiRAG / `fix(channel): preserve operation when retrying (EIM-U11, CHN-X13)` | 三条映射钉板 **3 passed**；相关四文件 **97 passed**；`make verify` unit **1758 passed** 且静态门禁全绿；`git diff --check` 通过 | Codex |
| 2026-08-10 | EIM-U12 / CHN-U14 | 完成权威终态快照 consumer/tolerate：typed completed 可选正文，runtime 严格校验/reasoning 过滤，`ask()` 权威替换；ReplySession 新增纯内存 `replace()`，Bridge 在取消屏障后 replace→complete，Buffered/Feishu 保持 Provider-neutral。producer 与 wire 本提交不变，等待 worker 部署后才 emit | MultiRAG / `feat(channel): tolerate authoritative reply snapshots (EIM-U12, CHN-U14)` | 四个 consumer/Bridge 文件 **97 passed**；覆盖新旧 wire、非法/空/推理快照、聚合替换、失败终态和 CardKit 高 sequence 覆盖；`make verify` unit **1758 passed** 且静态门禁全绿；producer/route 零 diff、`git diff --check` 通过 | Codex |
| 2026-08-10 | EIM-U12 / CHN-U14 | generation 8 worker 先完成 consumer 部署后启用 producer：Dialog 以 transient 配置 + detached transcript 直接调用既有 `async_chat()`，终态 existing CAS UPDATE / new INSERT，提交成功后在 `message_completed.content` emit 权威正文；公开 executor 关闭会立即传递到 driver/模型流。Canvas candidate CAS 不变；terminal commit barrier 后的跨存储不确定性留 EIM-O4 | MultiRAG / `feat(channel): emit detached Dialog snapshots (EIM-U12, CHN-U14)` | producer/consumer 与真库定向 **144 passed**；`make verify` unit **1764 passed**、全部静态门禁绿；完整 `make integration` **26 passed**；MultiRAG `conversation_service.py` / `dialog_service.py` 零 diff；`git diff --check` 通过 | Codex |
| 2026-08-10 | EIM-U13 / CHN-U15 | Canvas 使用 MultiRAG 自有 sidecar 显式管理候选 owner/target/public session/expiry；新会话与元数据同事务创建，候选在发布前移出普通目标会话命名空间，终态按固定锁序恢复公开身份或清理。API 侧启动及周期运行有界 `SKIP LOCKED` GC，兼容回收遗留 Canvas/Dialog marker；请求热路径不再 prune，worker 继续无数据库。迁移兼容 model-first 启动并严格拒绝不兼容既有表，MultiRAG Canvas/Dialog 同步区零 diff | MultiRAG / `refactor(channel): isolate Canvas candidate lifecycle (EIM-U13, CHN-U15)` | 定向单元 **97 passed**、真 PostgreSQL **23 passed**；`make verify` unit **1781 passed** 且全部静态门禁绿；完整 `make integration` **35 passed**；单 Alembic head `e4f6a8b0c2d4`；`git diff --check` 通过 | Codex |
| 2026-08-10 | EIM-F5 / CHN-X14 | 定案 RAGFlow upstream-first 的 Canvas/Channel 长期收敛策略：现代项目提供 terminal publish、CAS、run/history 分离、幂等和副作用门禁等不变量，不替换上游 Canvas 内核。登记逐 commit 只读审计入口并明确保持挂起：CHN-U15 迁移/API 重启已确认，先补真实 smoke，再完成 CHN-U16、CHN-O9 和稳定浸泡；待用户恢复从约 2026-04-24 本地同步点逐 commit 跟进后再启动。历史来源、滚动兼容与单次移植三层版本语义不变，EIM-O4 继续挂起 | MultiRAG docs / 本次变更 | CHN-ADR-08、执行架构与两份账本双向 ID/链接检查；`make verify` | Codex |
| 2026-08-12 | EIM-F0/F2/F6～F8/A7/A8/U14/U15 | 按 MCP 2026 与两仓实锁重排 MCP Foundation：F2 扩为双方向、双解释器矩阵；依赖边界、outbound Client、inbound modern Server 与 inbound Resource Server auth 分任务；另登记 EMA/MultiAuth/Horizon 可选闸门及 MRTR 到飞书表单闭环，明确 Tasks/Apps 不作为首期依赖 | MultiRAG docs / 本次变更 | 文档 ID/版本/相对链接检查；`git diff --check` | Codex |
| 2026-08-12 | EIM-F2 | 首次完成升级前双方向、双解释器 MCP 兼容实验室与 12 格基线；该行记录的是**迁移前 characterization**，后续 F3/F8 已将生产协商结果升级为 modern，legacy fixture 继续作为回退 oracle | MultiRAG `956bff4e`；of_mcp `9fa3a33` | 当时 `make mcp-compat` 12/12、MultiRAG `make verify` 1796 passed；of_mcp verify 116 passed、2 skipped；两份隔离锁与无残留进程检查通过 | Codex |
| 2026-08-12 | EIM-F4 | of_mcp 从 FastMCP 4.0.0b1 精确升级到 b2；只刷新 b2 自动派生的 tool title 契约，名称、schema、annotations、授权面和业务语义不变 | of_mcp `23dd1fd` | `uv lock --check`；定向 24 passed；`uv run --locked ofmcp verify` 六步全绿，116 passed、2 skipped；`git diff --check` | Codex |
| 2026-08-12 | EIM-F3/F6/F7/F8 | 用户确认无生产 FastMCP 3 运行负担后选择单根环境原子升级：exact FastMCP 4.0.0b2/MCP SDK 2.0.0；outbound 改为官方 Client auto/legacy、HTTP response-hook 保留 401/403、MRTR 表面化、并发无旧队列；inbound 真实进入 2026-07-28 modern era，同时以隔离 FastMCP 3 保留 legacy 回退门禁。身份、scope、EMA、持久 InteractionSession 均未实现 | MultiRAG / 本次提交 | SDK2 client + inbound 定向 **33 passed**（其中 lifecycle 在 asyncio debug + ResourceWarning-as-error 下 19 passed）；升级后 `make mcp-compat` **13/13 PASS**；`uv lock --check`、独立 FastMCP3/MCP2 script locks、无残留进程；`make verify` 全部门禁绿、unit **1808 passed** | Codex |
| 2026-08-12 | EIM-A1 | 完成 91-file、RFC 9068-shaped `mcp_access`/`mcp_internal_actor` 契约；PyJWT/joserfc 独立 oracle 共同覆盖 79 token、7 issuance policy、5 delegation cases；增加同一合法 internal actor 在 proxy 通过、Gateway cross-profile 拒绝的向量，固定 401/403/issuance/delegation 分层与跨 resource 安全边界 | of_mcp `3e1d5ac`；MultiRAG 本次变更；corpus `59f82684aa06365f45623ce9bfad336d487f2c9351879266a6b2ab21bf8fe208` | MultiRAG 定向 **96 passed**；`make verify` Ruff format/check、6 条 import contracts、async DB gate、mypy 65 files 全绿，unit **1904 passed in 25.76s**；of_mcp 定向 **100 passed**、`uv run --locked ofmcp verify` **216 passed、2 existing skipped**；两仓 91-file corpus 字节一致、摘要一致，A1 cases 无 skip/xfail | Codex |
| 2026-08-12 | EIM-A3 | of_mcp 新增独立 strict `mcp_access` verifier、固定 HTTPS JWKS/LKG/轮换/single-flight/cache 防放大、RFC 9728 PRM 与稳定 401/503；secure profile 缺配置 fail-fast、mount-only/hello disabled，production endpoint scopes 保持空并把真实工具 403 留给 A4；A3 交接时 local/secure 均机器限制 loopback，Host/Origin protection 开启 | of_mcp `e4ab560`；MultiRAG docs / 本次变更 | production verifier 全跑 68 个 A1 Gateway cases；定向 **126 passed**；`uv run --locked ofmcp verify` 六步全绿、**342 passed、2 existing skipped**；contract no drift；MultiRAG `make verify` 全绿、**1904 passed**；scope/profile constants 与 A1 manifest 锁定，NaN/Infinity、随机 unknown kid、慢失败 backoff 和非 loopback 负向均覆盖 | Codex |
| 2026-08-12 | EIM-A4 | of_mcp 将 A3 verified claims 投影为 framework-independent immutable Principal；在 post-assembly canonical tool catalog 上建立完整逐工具 policy registry，生成确定性 snapshot/revision；outer ASGI 返回真实 HTTP 403，inner FastMCP 对 `tools/list` 过滤并在 `tools/call` 执行前重验；default SSE response guard 保持二次拒绝的 403/500；scope/tenant/assurance 分层，external business resolver 与 `auth_time` freshness 明确保留为 future seam；local/secure 继续 loopback | of_mcp `74117a0`；policy revision `6f79e7ddf8f630993a054f284ebd5213424ffe39b252c661d16a2967ed6fdd67`；MultiRAG docs / 本次变更 | of_mcp 定向 **201 passed**；`uv run --locked ofmcp verify` 六步全绿、**417 passed、2 existing skipped**；contract snapshot no drift；MultiRAG `make verify` 全绿、**1904 passed**；本行不宣称 A2/P3、飞书 Principal、M1/M2、A5/A6 已完成 | Codex |
| 2026-08-12 | EIM-I1 | `User` 支持 nullable email 与 `local/external/hybrid` 账户类型；数据库与 service 双层禁止 external-only 本地密码，登录/找回密码只接受 password-capable 账户；公共 user projection、Admin 创建用户响应与注册失败响应不暴露密码哈希、存量 access token 或 SQL 参数；邀请人姓名在 nickname/email 都缺失时使用稳定非 PII fallback。迁移按存量 `login_channel/password` 可逆分类 local/external/hybrid，fresh DB、upgrade → downgrade → upgrade 与不可重建状态均有真 PostgreSQL 守门；Web OAuth 强制一次性 state 且在 I6 建立 provider-subject binding 前不执行 email 登录、注册或合并 | MultiRAG `7041f92a` | `make verify`：format/Ruff、6 import contracts、async DB gate、mypy 65 files 全绿，unit **1915 passed in 24.79s**；`REQUIRE_SERVICES=1 make integration`：**41 passed in 6.50s**；Alembic 单 head `7c8d9e0f1a2b`；安全复核无剩余 blocker | Codex |
| 2026-08-12 | EIM-I2 | 新增 provider tenant/account ownership、canonical identity、tenant-scoped alias、enterprise subject 与 body-free event receipt 六表；首期由数据库 ownership/复合外键强制一个飞书企业、安装实例和 Channel 固定单 Tenant，所有身份历史外键 RESTRICT；attributes 关闭白名单，默认 projection 脱敏；model-first 逐项核对 CHECK SQL/server default，错误 default 与六表部分存在的半迁移 schema 均 fail closed；downgrade 先锁六表并在有数据或并发写竞争时 fail closed。该任务未引入 repository、Channel Principal、动态 MCP token 或 FastMCP domain 依赖；下一项 EIM-I3 | MultiRAG / 本次提交 | Alembic 单 head `8f2c4d6e7a9b`；I2 unit **10 passed**；identity integration **11 passed**，含错误 default/partial schema 负向、并发 alias 单 winner、空表 down/up、有历史拒绝与 `ACCESS EXCLUSIVE` 锁竞争 SQLSTATE `55P03`；`make verify` 静态门禁全绿、unit **1925 passed**；`REQUIRE_SERVICES=1 make integration` **52 passed**；`git diff --check` 通过 | Codex |
| 2026-08-12 | EIM-I2.1 | Provider Account 去除 Channel 所有权并可独立存在；新增 tenant/provider-safe 首期一对一 `IdentityProviderChannelLink`，旧 `account.channel_id` 无损 backfill 后删除；link 双唯一、两端复合 FK 与 RESTRICT 机器拒绝跨 Tenant/Provider、一端多绑和级联删除；Channel 控制面保护改为沿 link 查询。飞书凭据仍归 `ChannelSecret`，Customer Organization 仅进入首期 1:1 Tenant 的目标术语；未引入通用 Provider credential vault、Principal、动态 MCP token 或 FastMCP domain 依赖；下一项 EIM-I3 | MultiRAG / 本次提交 | Alembic 单 head `9a3b5c7d8e0f`；I2.1 identity integration **23 passed**；相关 I2.1 unit **14 passed**；identity schema + Channel control persistence **25 passed**；相关 identity + Channel control unit **67 passed**；`make verify` 全绿、unit **1929 passed**；`REQUIRE_SERVICES=1 make integration` **65 passed**；`git diff --check` 通过 | Codex |
| 2026-08-12 | EIM-I3 | 新增框架无关 `ProviderContext`/identity contracts、三态 provisioning plan、只读 `IdentityService`、共享输入 validation 与纯异步 SQLAlchemy repository；单 SQL 区分无效 account context 与有效 alias miss，重查 live User/UserTenant，并用 account revision + scope marker/alias proof 判 freshness。ordinary mutation 仅 pending insert/单向收紧 CAS；verified identity mutation 独占 alias refresh/activation；provider control 独占 health CAS；ownership 独立。旧 proof 拒绝/不降级，health 时间 preserve/monotonic，Core 写显式审计时间，输入和 SQLAlchemy 异常稳定脱敏；conflict/revoked 终态均先于 freshness 分类且不可复活。本任务不交付飞书 Provider、开户、Principal、Channel 接线、动态 MCP token 或 FastMCP 运行时变更 | MultiRAG / 本次提交 | I3 定向 **57 passed**（unit 40 + 真 PG 17）；repository + identity schema 连续真库 **40 passed**；`make verify` 全绿：Ruff format/check、7 import contracts、async gate、mypy 71 files、unit **1969 passed in 28.85s**；`REQUIRE_SERVICES=1 make integration` **82 passed in 12.48s**；`git diff --check` 通过 | Codex |
| 2026-08-12 | EIM-P1 | 建立 `api.identity.principal` 唯一 canonical Principal/AuthenticationContext，封闭 direct constructor，用 legacy actor 与 I3 RESOLVED 两个进程内 evidence builder 绑定 user/tenant/provider/proof；Principal 不携 email/role/groups/scopes/token，兼容 `.id/.nickname` 与 `api_utils` re-export 只保留到存量 route import 迁完。新增独立 legacy owner adapter，每请求活查 active User + 唯一 personal OWNER Tenant，valid JWT 身份失效不降级为 API token，意外 verifier 错误不吞。本轮不交付 C3/P2、A2/P3、A7，不宣称 sync ORM auth 入口已迁移 | MultiRAG / 本次提交 | P1 定向 unit **49 passed**；真 PostgreSQL P1 **1 passed**；`make verify` 全绿：7 import contracts、async gate、mypy 73 files、unit **2005 passed**；`REQUIRE_SERVICES=1 make integration` **83 passed**；安全复核无 blocker；`git diff --check` 通过 | Codex |
| 2026-08-12 | EIM-F1 | 将官方 `lark-oapi` 从 1.7.1 升到 1.7.2；新增固定 Contact V3 success fixture，钉住 `user_id_type=open_id` request 与 `GetUserResponse/User/UserStatus` typed response；隔离证明平台 control/provider/verification/identity import 不加载 SDK/不安装 loop，并把 SDK 顶层 import 的模块级 idle loop 明确固定为无 task/无新增 thread 的已知边界。源码审计确认 `TokenManager` 有 cache 但 cache miss 无 single-flight，项目级并发刷新留给 I4。本任务不实现 Provider、身份写入、Principal 或 Channel transport 迁移 | MultiRAG / 本次提交 | 新 contract **7 passed**；广义 Feishu/Channel 定向 **101 passed**；`uv lock --check` 通过；`make verify` 全绿：Ruff 1222 files、7 import contracts、async DB gate、mypy 73 source files、unit **2012 passed in 30.95s**；`git diff --check` 通过 | Codex |
| 2026-08-13 | EIM-I4.1 | 修正 `lark-oapi==1.7.2` generated Auth response 期待 `data`、live token/expire 位于顶层的差异；保留官方 generated async request/resource/transport 并以 strict live top-level adapter 解析真实 wire shape；Tenant V2/Contact V3 保持 generated typed nested response。错误码按 Auth/Tenant/Contact stage 分类，`10003` 不再充当 credential code，Auth credential mismatch 为 `10015/20002`；Contact 只有 code 0 可用 HTTP 403/404 fallback，未知/瞬时非零 code 不得降级 JIT。既有框架无关 Provider、过渡 Channel credential seam、有界 cache/single-flight/限流不变；本任务不写 identity/User/UserTenant，不实现 I5/I6/I7/C3/Principal/MCP token；下一项 I6 | MultiRAG / 本次提交 | 旧 stdin-collision sandbox 因空参数作废；有效直连与修正后 production adapter sandbox 均为三步 HTTP 200/code 0、tenant match、user active，adapter 另确认 token/expiry、asserted open_id、stable user id 与五项 status，且无 PII/标识/Secret/token 落盘。广义 I4+F1 **118 passed in 5.29s**；credential 真 PG **1 passed in 0.76s**；`make verify` 全绿：Ruff format 1234 files、Ruff check、7 import contracts、async gate、mypy 78 files、unit **2123 passed in 34.53s**；强制 integration **84 passed in 12.52s** | Codex |
| 2026-08-13 | EIM-I6 | 新增显式 revisioned Tenant provisioning policy 与最小权限 create/CAS admin port；I3 plan 携 policy revision，I6 只消费严格匹配且不超过 5 分钟的 I4 proof。三种 mode 在 fresh async PostgreSQL transaction 中完成 User/UserTenant/identity/alias/code/first-binding event 全成全败；所有阻塞锁后用 `clock_timestamp()` 重验 proof/code。link code 为 192-bit CSPRNG、raw 只返回一次、库内只存 domain-separated HMAC-SHA256 digest/key id；首次 event append-only 且 safe projection 隐藏 scope natural keys。active membership partial unique 与全状态 reverse identity unique 机器防并发；显式 link 不是双 User merge，姓名/邮箱/手机号/employee_no 不匹配，I5 EnterpriseSubject 未实现。本轮不接 HTTP/UI、Channel/Principal、I7 或 FastMCP/of_mcp | MultiRAG / 本次提交 | Alembic 单 head `b4c6d8e0f2a4`；domain/model unit **143 passed in 5.49s**；identity/provisioning schema + I3/I6 repository 真 PostgreSQL **84 passed in 7.80s**；`make verify` 全绿：Ruff format **1241 files**、Ruff check、**7** 条 import contracts（832 files/2611 dependencies）、async DB gate、mypy **81 source files**、unit **2188 passed**；`REQUIRE_SERVICES=1 make integration` **128 passed in 16.40s**；旧 P1 duplicate-membership seed 已改为断言新数据库唯一约束并聚焦 **1 passed**；`git diff --check` 通过；current-tree 安全终审无 blocker | Codex |
| 2026-08-12 | EIM-A6 phase 1 | of_mcp 为所有实际工具增加 effect/replay policy 并把它纳入 canonical snapshot/revision；新增冻结脱敏 audit schema、单 capability JTI replay claim/state machine、HMAC request fingerprint、框架无关 security coordinator 与 OTel API adapter；Gateway 在 A4 最终 allow 后、业务执行前 prepare，重复/冲突/依赖故障分别稳定映射 409/403/503，业务结果未知不释放 claim。仅完成安全中间态：生产 durable backend、HMAC/KMS 轮换、OTel SDK/exporter/跨仓 trace、A5 parent JTI、P3 动态 token、业务幂等和远程发布仍未完成，A6 保持 `🔵` | of_mcp `0d1224d`；MultiRAG docs / 本次提交；policy revision `7bf9e09082ca4f1d529e51bf3fe8e6dd5c4334c62deaf9a5b6be204af9fca446` | A6/Gateway 定向 **65 passed**；`uv run --locked ofmcp verify` 六步全绿、**453 passed、2 existing skipped**；MultiRAG `make verify` 静态门禁全绿、**1915 passed**；当前 secure 无生产 coordinator 后端时 fail-fast，remote gate 未开放 | Codex |

## EIM-O5 / CHN-O16 双仓切片台账（2026-08-30）

- 当前切片：S0-S5 已完成，EIM-O5/CHN-O16 于 2026-08-30 标记 `✅`；真实飞书 p2p 七字段表单、等待输入时重启和同一交互 strict terminal v2 预览卡均已通过。
- 已完成：两仓文档与安全基线、标准化密钥/目录、独立本地 CA 与 TLS、JWKS publisher、显式 trust、外部 overlay、policy/grant、A6 独立迁移、Stage A/B 编排、严格进程所有权、自动 doctor/probe/evidence verify 与 write-zero/trace/audit 门禁；飞书 proof refresh 的 volatile identity revision 已与稳定授权坐标分离；Channel terminal outbox 在受控 API 切换遇到瞬时 HTTP 503 后会有界退避并继续领取。live 证据确认 callback、resume、terminal delivery 各一次、无 `safe_error`，当前 verified applicant、policy/grant、跨仓 trace 与 A6 stage pair 全部对账，leave 写工具和 simulator `doCreateRequest` 全零。
- 验证与证据：`/Users/xldu/.local/share/multirag/secure-leave-e2e/evidence/eim-o5-20260830T060041Z-1847e961`；独立 `evidence verify` 返回 `status=verified`、5 个文件、16/16 checks。of_mcp `ofmcp verify` 为 **1010 passed / 2 skipped** 且 contract 零漂移；MultiRAG `make fix`、`make verify` **2998 passed**、强制 integration **227 passed**、smoke PASS、MCP compatibility **22/22**。
- 下一步：把首次 durable accepted 的回调同步替换为无控件“已提交，正在生成预览”卡，避免结果卡到达前旧表单可再次点击；当前后端已在行锁内消费 nonce/state，重复不会创建第二个 resume/OA preview，此 UX 收口须另立 Channel 切片并处理 processing/terminal 更新排序。长期运维继续推进独立数据库角色与 purge timer、Collector、KMS/企业 PKI 和 remote-release gate。
- 硬边界：Ecology 仅显式 simulator；`create_leave_draft`、`submit_leave`、`doCreateRequest` 必须为零；不包含 medic M1/M2、A7、真实 OA 写入、KMS、完整 Collector、remote-release 或 Windows；不得修改 MultiRAG `configs/service_conf.yaml`。
- 双方实现 SHA：MultiRAG `a546441368ba08862441119cdb7fd5be3fe620ac`；of_mcp `d81c209431ed1054817bf605239481a36fbd44cb`。
