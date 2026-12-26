# Run Platform 决策记录

> 本文件记录目标架构决策，不表示代码已经实现。
> 改变 API major、四终态、真相源、执行所有权、取消授权或部署顺序前，必须先修订/新增 ADR。

## 索引

| ADR | 决策 | 状态 |
|---|---|---|
| [RUN-ADR-01](#run-adr-01--run-platform-独占远程运行契约) | Run Platform 独占远程运行契约 | 采纳，目标态 |
| [RUN-ADR-02](#run-adr-02--保留-v1新增-v2而不是原地改线) | 保留 v1，新增 v2，不原地改线 | 采纳，目标态 |
| [RUN-ADR-03](#run-adr-03--postgresql-是真相源valkey-streams-只做投递) | PostgreSQL 真相源，Valkey Streams 只做投递 | 采纳，目标态 |
| [RUN-ADR-04](#run-adr-04--事件与-outbox-同事务再异步发布) | 事件与 outbox 同事务，再异步发布 | 采纳，目标态 |
| [RUN-ADR-05](#run-adr-05--每次尝试就是一个-run不引入二级尝试资源) | 每次尝试就是一个 Run，不引入二级尝试资源 | 采纳，目标态 |
| [RUN-ADR-06](#run-adr-06--终态精确为四种且不可逆) | 终态精确为四种且不可逆 | 采纳，目标态 |
| [RUN-ADR-07](#run-adr-07--取消是受权的持久意图) | 取消是受权的持久意图 | 采纳，目标态 |
| [RUN-ADR-08](#run-adr-08--同一请求只有一个执行所有者) | 同一请求只有一个执行所有者 | 采纳，目标态 |
| [RUN-ADR-09](#run-adr-09--协议由服务端-schema-生成客户端) | 服务端 Schema 生成客户端 | 采纳，目标态 |
| [RUN-ADR-10](#run-adr-10--依赖版本使用受支持稳定通道) | 依赖版本使用受支持稳定通道 | 采纳，目标态 |
| [RUN-ADR-11](#run-adr-11--多-run-websocket-为首选企业代理阻断时回退-sse) | 多 Run WebSocket 首选，代理阻断时回退 SSE | 采纳，目标态 |
| [RUN-ADR-12](#run-adr-12--公共消息事件使用-message-命名) | 公共消息事件使用 `message.*` 命名 | 采纳，目标态 |
| [RUN-ADR-13](#run-adr-13--run-platform-只消费身份上下文不构造身份语义) | Run Platform 只消费身份上下文，不构造身份语义 | 采纳，RUN-F1 起生效 |
| [RUN-ADR-14](#run-adr-14--无发送受理试点) | 原票查回、等待消费和无主取消 | 采纳，仅 H0-05.1 隔离验证 |
| [RUN-ADR-15](#run-adr-15--保留-canvas按批次保存进度) | 保留 Canvas 执行图，按批次保存进度 | 采纳，仅 H0-05.2 的 S0 到 S2 |
| [RUN-ADR-16](#run-adr-16--由-postgresql-租约决定谁能执行) | 由 PostgreSQL 租约决定谁能执行 | 采纳，仅 H0-05.2 的 S3 |
| [RUN-ADR-17](#run-adr-17--先存模型回复一条命令最多一个许可) | 先存模型回复，一条命令最多一个许可 | 采纳，仅 H0-05.2 的 S4 |

## RUN-ADR-01 · Run Platform 独占远程运行契约

**日期**：2026-08-13
**状态**：采纳，目标态；F0 仅文档

**背景**：Channel 文档已有 Provider/target、历史事务和 CHN-O14 背景，EIM 文档已有 Principal/MCP
授权；若在这些项目分别定义 Run API/事件/状态，会出现多个真相源。

**决策**：`docs/run-platform/` 独占远程 Run API、事件 Schema、PostgreSQL 状态机、outbox → Valkey、
取消授权依赖和 v1/v2 部署。Channel/EIM 只链接本目录，并继续独占各自领域。

**后果**：Run 变更只在一个地方评审；相邻项目不复制表格。代价是跨项目任务必须显式链接依赖。

**失效条件**：Run Platform 被拆成独立服务/仓库时，权威契约随服务迁移，本目录改为版本化指针。

---

## RUN-ADR-02 · 保留 v1，新增 v2，而不是原地改线

**日期**：2026-08-13
**状态**：采纳，目标态

**背景**：当前 `POST /api/v1/internal/channel-bindings/.../executions` 是 request-bound SSE，DTO
`extra="forbid"`，worker 是长驻进程。直接加 durable 字段或改终止语义会让新旧 API/worker 互相拒绝，
并把一次基础设施升级变成 Channel 全量切换。

**决策**：新增 `/api/v2/runs` 资源和事件协议。v1 wire 保持不变；后期服务端 adapter 可以让选中
v1 请求由 v2 独占执行并投影回旧三事件/`[DONE]`。

**否决**：

- 在 v1 SSE 中直接加入 Run 状态并要求旧 worker 理解；
- 首次 v2 上线时同时删除 v1；
- 前端先切 v2、后端随后补路由。

**后果**：迁移时间更长，但可以 additive-first、逐 tenant/binding 回滚。v1 删除必须独立立项。

---

## RUN-ADR-03 · PostgreSQL 是真相源，Valkey Streams 只做投递

**日期**：2026-08-13
**状态**：采纳，目标态

**背景**：Valkey Streams 提供低延迟消费与 consumer group，但 trim、flush、重启、重复投递和
consumer ownership 都不适合作为企业 Run 的最终状态证明。

**决策**：Run 状态、事件、dedup、lease/fence 和 outbox 以 PostgreSQL 为唯一权威。Valkey Streams
承载 ready/event 通知；worker/gateway 被唤醒后仍按 PostgreSQL 状态/watermark 行动。

**否决**：

- 只在 Valkey hash/stream 保存 Run；
- 以 pending entries list 判断 Run 是否 running；
- Valkey 消息被 ack 就认为业务 terminal；
- 每个 SSE 连接轮询整张 PostgreSQL 表。

**后果**：多一次持久化写和 dispatcher 组件；换来可审计、可恢复、与缓存生命周期解耦的状态。

**失效条件**：未来采用具备同等事务、回放、约束和灾备保证的专用 durable log；迁移需独立 ADR。

---

## RUN-ADR-04 · 事件与 outbox 同事务，再异步发布

**日期**：2026-08-13
**状态**：采纳，目标态

**背景**：先改数据库后 `XADD` 会在进程崩溃时丢通知；先 `XADD` 后提交数据库会让消费者看到从未
成立的状态。跨 PostgreSQL/Valkey 不存在本项目可用的分布式事务。

**决策**：状态迁移、不可变 RunEvent、RunOutbox 同一个 PostgreSQL 事务。Dispatcher 以
at-least-once 发布稳定 `event_id`；下游幂等，PG watermark 负责补洞。

**后果**：允许重复，不允许丢失已提交意图。需要 outbox backlog、重试和对账运维。
2026-12-24 起不设 dead-letter：消息只有编号，没有会反复失败的内容，未发出的记录一直重试并按最老积压告警，见 ADR-16。

**失效条件**：只有统一存储能同时提供约束事务和低延迟订阅，并通过故障测试，才评估去除 outbox。

---

## RUN-ADR-05 · 每次尝试就是一个 Run，不引入二级尝试资源

**日期**：2026-08-13
**状态**：采纳，目标态

**背景**：两层公共执行生命周期会让客户端、事件 cursor、取消和 retry 产生双重状态；
用户真正关心的是“这一次尝试”。

**决策**：每次 message/regenerate/retry 都有唯一新 `run_id`。关系用 `retry_of_run_id`、
`supersedes_run_id` 表达。worker lease/fence 是内部执行所有权，不进入公共资源或事件 envelope。

同一 Run 只有在 target 提供安全 checkpoint/resume 时才能跨 worker 继续；否则崩溃/未知结果收口为
`interrupted`，用户重试创建新 Run。

**否决**：

- terminal Run 改回 running；
- 在同一 `run_id` 下静默从头执行第二遍；
- 让客户端选择内部 lease generation。

**后果**：协议和 UX 简单，审计清晰；相同业务意图的多次尝试需要通过关系字段聚合。

---

## RUN-ADR-06 · 终态精确为四种且不可逆

**日期**：2026-08-13
**状态**：采纳，目标态

**决策**：公共 Run 终态集合精确为：

- `completed`：权威输出/产物和 terminal barrier 已确认；
- `failed`：执行确认失败，安全错误已记录；
- `cancelled`：取消赢得 CAS，且没有需要伪装为 completed 的已提交结果；
- `interrupted`：崩溃、断点无法安全恢复、提交/副作用结果未知或被平台中断，需要恢复/对账/新 Run。

任何终态不可回到非终态；对应 terminal event 精确为 `run.completed`、`run.failed`、`run.cancelled`、
`run.interrupted`，且每 Run 只有一个。

**否决**：使用其他完成/错误同义状态；增加第五种“未知结果”公开终态；把 SSE 断开直接记
cancelled。

**后果**：跨客户端 reducer 与分析口径稳定；`interrupted` 需要明确 UX 和运营对账，不能等同 failed。

---

## RUN-ADR-07 · 取消是受权的持久意图

**日期**：2026-08-13
**状态**：采纳，目标态

**背景**：取消可能来自 Web、Desktop、Channel workload 或管理员；HTTP 断开不是身份和授权证据，
进程内 task cancellation 也无法跨实例恢复。

**决策**：cancel 固定为 authenticate → authorize current Run → 持久化 cancel intent/event/outbox →
worker 协作终止 → terminal CAS。服务端从 Run 解析 tenant/owner/target，重验当前 membership/policy。

**否决**：

- 信任请求体 `tenant_id/principal_id/is_admin`；
- 把 Channel `actor.subject` 直接当 Principal；
- SSE disconnect 自动取消；
- 已 completed 后仍向用户显示 cancelled；
- cancel 承诺回滚已发生的外部副作用。

**后果**：取消可能先返回 `cancel_requested`，最终状态稍后确定；客户端必须展示 pending/actual winner。

---

## RUN-ADR-08 · 同一请求只有一个执行所有者

**日期**：2026-08-13
**状态**：采纳，目标态

**背景**：为了灰度而 v1/v2 双跑会重复模型成本、历史写入、MCP/OA 副作用；v2 已 commit 后因响应
超时 fallback v1 同样会双执行。

**决策**：服务端在接受前为新请求选择 `v1|v2_canary|v2` 中一个执行所有者。v2 已持久化后，所有
重试都使用原 idempotency key/run_id；回滚只影响新请求，已有 v2 Run 由 v2 收口。

**允许的 shadow**：离线脱敏 fixture、schema/reducer 比较、不调用 target 的控制面演练。

**后果**：不能在线比较两份真实答案；换来副作用和成本安全。灰度质量用 canary cohort 比较。

---

## RUN-ADR-09 · 协议由服务端 Schema 生成客户端

**日期**：2026-08-13
**状态**：采纳，目标态

**背景**：MultiRAG 与 Web 是独立仓库，手工维护 Python/TypeScript event union 会漂移；长期还会有
Desktop、Channel 和 SDK 消费者。

**决策**：MultiRAG 拥有 canonical OpenAPI 和 event JSON Schema，提交/发布生成物或版本化 client。
消费者使用生成类型并在自己的 adapter/reducer 内归一；CI 检查生成物无漂移和 N/N-1 compatibility。

**版本规则**：v2 公共 envelope 必需字段固定为
`v:2,event_id,run_id,thread_id,turn_id,seq,type,created_at,data`。内部 commit/trace/lease 字段不得替换
这些公共字段；不兼容变更另开 major。先部署 tolerant consumer，再 emit 新 additive event。

**后果**：需要 codegen/release lane；换来跨仓可审计契约。UI-specific view model 不反向进入后端 schema。

---

## RUN-ADR-10 · 依赖版本使用受支持稳定通道

**日期**：2026-08-13
**状态**：采纳，目标态

**背景**：Python、PostgreSQL、Valkey、FastAPI、Pydantic、驱动和观测栈的 patch 版本会持续更新；在
多份架构文档复制具体版本会快速漂移，并把架构决策与维护清单混为一谈。

**决策**：Run Platform 设计只要求仓库批准的、仍受支持的稳定通道和锁文件可复现。精确升级基线由
专门版本核验/依赖任务维护；任何升级必须跑真实 PostgreSQL、Valkey、SSE、driver 和滚动兼容测试。

**否决**：

- 在本目录维护第二份精确 patch 版本表；
- 为追新版本绕过 lock/CI；
- 未验证就把 preview/beta runtime 作为 Run Platform 生产基础。

**后果**：架构文档低漂移；实施任务必须在开工时重新核验版本与官方支持状态，不能照抄 F0 日期。

---

## RUN-ADR-11 · 多 Run WebSocket 为首选，企业代理阻断时回退 SSE

**日期**：2026-08-13
**状态**：采纳，目标态

**背景**：Web/Desktop 需要同时观察多个 Run，逐 Run 长连接会放大连接和网关成本；但企业代理、
VPN 或安全网关可能拒绝 WebSocket upgrade。传输差异不能改变事件语义或迫使客户端重建 Run。

**决策**：

- `WS /api/v2/runs/stream` 是多 Run 实时订阅首选，每个 Run 携带自己的 `after` cursor；
- `GET /api/v2/runs/{run_id}/events?after={seq}` 是权威分页回放；单 Run SSE 使用同一 `after` cursor；
- 企业代理阻断 WS 时，客户端自动切到每个活跃 Run 的 SSE catch-up/tail；
- PostgreSQL 始终负责 gap fill，Valkey 只唤醒，无论 WS/SSE 都发送同一 v2 event envelope；
- 发送缓冲有界；慢消费者收到 `slow_consumer + cursor` control 后释放旧连接并主动重连，
  WS 仍不可用时以该 cursor 转 SSE；control 不进入 Run event seq。

**否决**：

- WS 失败后重新 `POST /runs`；
- WS 与 SSE 使用不同事件 shape/cursor；
- 为慢客户端无限扩展内存队列；
- `slow_consumer` 冒充 RunEvent 或改变 Run 状态；
- 企业代理环境改用高频状态轮询且放弃事件回放。

**后果**：需要两种 transport 和共享 contract/golden fixtures；换来多 Run 性能、企业网络兼容和一致
恢复语义。WS/SSE 可分别开关，但事件查询端点始终是恢复底座。

---

## RUN-ADR-12 · 公共消息事件使用 message 命名

**日期**：2026-08-13
**状态**：采纳，目标态

**背景**：批准的 v2 envelope 示例使用 `message.delta`。若后端再公开 `output.delta`，生成客户端和迁移 fixture 会从 F0 起产生两套名称。

**决策**：首期公共文本事件固定为 `message.delta` 和权威 `message.snapshot`。Runner 内部可以使用 output/chunk 等实现术语，但不得进入公共 Schema。只有可替代的 delta/progress 可以合并；终态、tool-call 和 approval/interaction 生命周期事件不得合并、采样或丢弃。

**后果**：公共协议与批准示例一致；v1 adapter 显式将 `message.delta` / `message.snapshot + run.completed` 投影为旧 `message_delta` / `message_completed`。

---

## RUN-ADR-13 · Run Platform 只消费身份上下文，不构造身份语义

**日期**：2026-08-13
**状态**：采纳，RUN-F1 起生效

**背景**：Run 会被 Web、OIDC、SDK、Channel workload 和内部服务调用，但这些入口的认证保证、active
tenant、service identity、外部 actor 绑定和团队角色属于 EIM/Channel/目标领域。若 Run/客户端工程先行
发明 `sdk-tenant:*`、target-derived workload Principal 或 owner/admin/member 规则，会与并行身份工程形成
第二真相源。

**决策**：Run Platform 的 wire 永不接受可信 tenant/principal/policy 字段；service 层未来只消费由 EIM
稳定 port 产出的 authenticated execution context 和授权结果。Run 只拥有自身的 immutable owner reference、
状态机和授权调用点，不拥有 Principal 构造、credential 映射、membership 语义或 Channel candidate capability。
EIM port 未冻结时，通用对外 API 和 cancel policy 保持关闭。仅 [ADR-14](#run-adr-14--无发送受理试点)
允许在独立宿主验证特定调用者的受理与取消，不据此推断通用 EIM 授权已具备。

**否决**：

- 从 API Key、邮箱、Channel actor、target id 或客户端 `user_id` 派生 Principal；
- 用字符串命名约定模拟 service/workload identity；
- 在 Run 模块复制团队角色和资源授权规则；
- 为赶进度把 Channel candidate token 固化为公共 Run 协议。

**后果**：RUN-F5 必须等待 EIM 的 canonical context/authorization port；纯领域与 schema 工作可独立推进。
跨入口是否共享 execution ownership 由身份契约决定，不由客户端或 Run 项目猜测。

## RUN-ADR-14 · 无发送受理试点

2026-12-23。已在 RUN-F1b/F2 内实施[受理协议](ADMISSION.md)。显式装配独立应用和专用 PostgreSQL，
禁止主站自动注册。沿用 ADR-13 的隔离，调用方提供受信身份与目标授权适配。缺失证据就拒绝。
不引入新的角色系统、公开历史写者或审批服务。既有 v1 不读试点历史，试点不派发业务。

空预留先提交，首用、主动放弃和清扫按同一行裁决。把预约票与业务键分开以支持两跳丢包。
按 PostgreSQL 已提交事实区分未用与不可判定。仅靠 TTL、通知、随机客户端键或先查再插都不能裁决在途写入。
取消以发出方的身份消费自己的键。意图与范围释放在可证无风险时一起提交。版本、事件号和等待实例分开计。
过首用截止但未见封存提交时只允许原票核对。首次新取消如带版本，超前或落后均不消费键。
封存记录如果绑定了旧 Run，清理同时服从旧 Run 和结果 Run 的保护时间。缺任一可判定依据时保留。
有外部风险的执行所有权、投递、动作许可、未知效果对账和恢复归属留给 05.2，客户端及 v1 切换留给 05.3。
未能证明独占范围、授权连续性或恢复世代时停止新写。多写者、后台执行或放宽数据隔离须另审。

## RUN-ADR-15 · 保留 Canvas，按批次保存进度

2026-12-24。[评审](HARNESS-05.2-REVIEW.md)后批准 S0 到 S2，字段、唯一键和规则见[进度合同](PROGRESS.md)。

**决策**：

1. 图执行器保留现有 Canvas 与 `MultiBranch`，不引入 LangGraph。同一次执行只有一份可写进度和一套就绪队列。
2. Switch 没选中的依赖不自动补跑，受理前拒绝。这是与 Go 的有意差异。
3. 一批工具调用整批校验、整批开始，v1 与 v2 用同一实现。
4. 批次边界存进度，批内每个节点另存结果。等待只引用进度编号。进度由 Run Platform 写入 PostgreSQL，Canvas 不直接写库。
5. 命令、许可、发送尝试和回执先定唯一键，由原业务域持有，图不获得发送权。

与 ADR-03 至 08 一致：不增加终态、真相源或二级尝试资源，`fence` 沿用 05.1 的奇偶含义，v1 协议不变。

**否决**：换用 LangGraph 后仍自己计算动态汇合。只存批次边界，会让已成功的节点再执行一次。
把进度存成 JSONB 或普通 JSON，会改变字段顺序、数值类型和变量之间的共享关系。自动补选未授权的节点。

**重评 LangGraph**：上游公开支持只等仍可能到达的前驱，产品需要把同一 Run 的并行节点分到多台机器，
S2 的失败判据触发，或图调度类修复达到[计划估算](HARNESS-PLAN.md#一次投入与持续维护分账)的 10–18 次。任一成立即启动对照。

**后果**：新组件进入可恢复清单前要证明没有外部效果，或已接入 S4 的命令与许可。
S2 走完的图停在已保存的进度，Run 仍是 `running`，要等 S3 才能正常收尾，因此只能在隔离库使用。

## RUN-ADR-16 · 由 PostgreSQL 租约决定谁能执行

2026-12-24。按 [S3 方案](HARNESS-05.2-S3.md)批准 S3a 到 S3e，字段、条件和时限见[执行合同](EXECUTION.md)。

**决策**：

1. 执行权由 PostgreSQL 的租约加 `fence` 决定，每次写入都核对两者。Valkey 只负责叫醒，通知全丢也能靠扫描恢复。
2. 运行的结束放在同一片。完成时答案快照、终态、事件和历史版本同事务提交。只有完成才增加历史版本，
   失败、取消和中断不写历史，也不占用版本。
3. 退出登录不中断已受理的运行。停用账号、撤销权限或来源变化才停止。运行只保存发起人的来源和用户编号，不保存凭证。
4. 已有历史的对话先在受理前拒绝，多轮单独立项。
5. 调度语义变化时执行器版本加 1，不同版本不互相接手。旧 worker 保留 1 天，到期仍没走完的运行被终止并告警。
6. 没有外部动作时，取消运行中的 Run 可以立即完成。S4 有了许可后，存在未了结许可的运行不能走这条路。
7. outbox 不设死信，一直重试。

**与方案的差异**：

- 租约字段放在 `t_ai_run_leases`，一个 Run 一行，不加在 `t_ai_runs` 上。启动时先按最新模型建缺失的表，再跑历史迁移，
  而 `1adf052be406` 会逐列核对 `t_ai_runs`，直接加列会让还没升到该版本的库无法升级。
  独立的窄表还让续租不必反复重写带输入正文的 Run 行。核对规则不变，仍由 Run 行锁保护。
- outbox 不加 `attempts` 列。退避按事件已经等待的时间计算，效果同样是逐次翻倍、最长 60 秒。
- 增加**可疑运行**规则：接管过一次仍没有新步骤的 Run，同一进程同时最多执行一个。实测发现，会让进程崩溃的图
  反复接管时，同进程里健康的 Run 会一起用完接管次数而被中断。
- Valkey 的流按世代分开命名，恢复出的副本与原库共用一个 Valkey 时不会互相叫醒，退役后可以直接删除。

**否决**：引入队列框架，任务表会成为第二份状态。按运行时长判断失联，长任务会被误判。
过期后允许原执行者续回租约，S4 核发许可时会多出一条规则。

## RUN-ADR-17 · 先存模型回复，一条命令最多一个许可

2026-12-25。按 [S4 方案](HARNESS-05.2-S4.md)批准 S4a 到 S4e，字段、条件和时限见[命令合同](COMMANDS.md)。

**决策**：

1. 逐轮保存模型回复和每个工具调用的结果。接管后原样重放，只有没存下的那次回复会重新问模型。
2. 一条命令最多核发一个许可。许可和第一次发送记录同事务提交，确认提交后才能发送。接管者看到已核发的许可只核对。
3. 结果不明就停。限时核对后仍不清楚，运行以 `interrupted`、原因 `outcome_unknown` 结束，不让模型接着往下说。
4. 跨 Run 去重只看工具声明的业务单据号，不按参数是否相同来猜。
5. 审批只定接口，用按 EIM 确认合同写的隔离实现验证。正式实现归 EIM-M3。
6. 首期只放行工具全部来自已声明 MCP 服务的 Agent，并且不逐字输出。

**与已冻结字段的差异**：

- 去掉单独的“关联”表。角色记在槽位上，责任方是命令的一列。
- “每条命令最多一个未了结的许可”收紧为“最多一个许可”。确认没有生效的命令直接关闭，再试是新命令，需要审批的重新审批。
- “恢复时只核对，不重发”补充一个例外：接收方保证同一个键只生效一次时，可以用原来的许可、键和参数重送，最多 2 次。

**否决**：结果不明时告诉模型并继续，模型可能说成已经办好，后续动作也建立在不确定的结果上。按参数相同去重，会误合并正常的重复业务，
也漏掉换了写法的同一单据。采用 MCP 的 `idempotentHint`，规范要求把它当作不可信。引入 DBOS 或 Temporal，会成为第二份运行状态。

**后果**：S4 合入后仍不能开放，有不明许可的取消要等 S5 收尾。工具循环的重放结果从此算进执行器版本。

## RUN-ADR-18 · 独立的收尾者只凭证据结束取消

2026-12-25。按 [S5 方案](HARNESS-05.2-S5.md)批准 S5a 到 S5c，条件、时限和字段见[取消与收尾](COMMANDS.md#取消与收尾)。

**决策**：

1. 取消时仍有不明动作的 Run，由独立的收尾进程写终态。它不加载图和模型，发不出动作。
2. 收尾者可以问接收方，只限声明过的 `lookup`，参数只有业务键。
3. 撤权、停用或来源变化后不再查询，只等回执。
4. Run 结束后才到的证据只更新那条命令的结论，Run 的终态和事件不变。
5. 到期清理由收尾进程兼做：过期的等待、UTC 换日、封存和回收凭证。
6. 截止从首次取消算起，30 秒，任何情况都不后移。

**与已冻结字段的差异**：

- 没有加表和列。查询资格复用租约表的 `owner` 和 `until`，每次让 `fence` 加 2，保持偶数，因为没有人在执行图。
- RUN-ADR-17 的“失去执行权的进程只追加回执，不改命令”改为：命令已是 `unknown` 时，按证据改成真实结论。
- `run.cancelled` 的 `data.stage` 多一个值 `settled`，并带各结论的动作数。原来付款成功后取消也写 `no_dispatch`，说法不对。

**否决**：让 worker 兼做收尾，会让它被有问题的图一起带崩，也做不到加载不到图和模型。取消时直接写 `cancelled`，会把不明说成没有发生。
查不到就当作没有生效，动作可能还在路上。结束时撤销或补偿已生效的动作，那是业务决定，平台没有依据。

**后果**：多一种要部署的进程。它停机时，有不明动作的取消会停在 `cancel_requested`，恢复后接着收尾。

## RUN-ADR-19 · v1 入口照常，只锁动作工具

2026-12-25。按 [05.3 方案](HARNESS-05.3.md)批准 05.3a 到 05.3d，配置、锁和接口见[试点合同](PILOT.md)。上线另批。

**决策**：

1. v1 的入口不逐个改。宿主声明为动作的工具，只有可靠运行能调用，锁加在 MCP 调用的唯一出口。
2. 外部动作等 EIM-M3 的确认服务再开放。首期只有只读工具和表单。
3. 首期只给已登录用户运行已发布的 Agent，每次是独立的运行。草稿和多轮对话不做。
4. 界面是独立的页面，探索页只加一个入口。
5. 有未结束的运行，或有结果不明、互相矛盾的动作时，拒绝删除 Agent。其余先提示，再允许。
6. Web 从后端导出的 JSON Schema 生成类型，不手写第二份。

**与已冻结字段的差异**：

- 工具声明多了服务地址，并计入声明版本。编号或地址任一相同就受锁约束。
- 受理原来拒绝所有带 `Origin` 的请求，改为放行同源页面。跨站、`null` 和 Cookie 仍拒绝。
- 进程命令去掉 `--generation`，世代和工具声明都读配置。新增 `gate` 命令。

**否决**：给每个 v1 入口加 Agent 级拒绝，提示更早，但要改六个常随上游变动的函数，已有的分享和集成也会停用。
把试点名单建成表，它不承担安全责任，多一份要迁移的数据。05.3 自己做本人确认，以后会被 EIM-M3 替换。

**后果**：锁管不到绕开 MCP 直接调用业务接口的做法，只能靠凭据隔离。加了一个索引，没有加表和列。
