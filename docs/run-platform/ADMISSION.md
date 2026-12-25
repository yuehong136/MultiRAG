# H0-05.1 · 受理、等待与取消

2026-12-23 · [RUN-ADR-14](DECISIONS.md#run-adr-14--无发送受理试点) 在[通用契约](CONTRACT.md)上的隔离子集。
本页冻结[验收设计](HARNESS-ACCEPTANCE.md)中的首用截止与取消裁决。已测范围和可重复命令见[交接记录](HARNESS-HANDOFF.md)。
只允许受信宿主显式装配在独立库。没有 v1 回退、公开历史写入、模型、工具或审批。
用原生 UserFillUp 稳定位置验证等待契约。worker 与 dispatcher 见[执行合同](EXECUTION.md)，有发送风险的取消另审。

## 代码与启用条件

- [独立应用工厂](../../api/run_platform/http.py) `create_admission_app(keyring, authenticate)` 仅供宿主显式装配。
  [Web 会话授权](../../api/db/services/canvas_run_access.py)使用已有认证链，锁内重读用户、租户、成员与 Canvas 权限。
  管理员还需受信的逐资源取消授权，受托服务须单独验受众与委托。测试宿主的授权列和 workload 身份仅为受控夹具。
- [迁移](../../configs/alembic/versions/1adf052be406_run_admission.py)创建七张空表，不提供签发密钥，也不插入 `RunIssuer`。
  由隔离宿主提供可信世代、每日 UTC 屏障、当前写版本、旧读版本、分开的加密及摘要密钥。禁止回退到应用 JWT 密钥。
  无法核实世代或权威主库、世代隔离、缺少必要读密钥都应停写。不得在生产库手工初始化本试点。
- [消息与交互](../../api/run_platform/admission.py)经[当前来源](../../api/run_platform/canvas.py)校验后落库。
  [图位置](../../api/run_platform/forms.py)只认普通 Begin 直连一组静态标量 UserFillUp。每个组件 ID 仅有一份回答，
  支持 line、paragraph、number、boolean，拒绝动态模板、文件和含糊边。后续位置由宿主提供，不能由客户端指定。
  [状态机适配](../../api/run_platform/ledger.py)的 `open_wait` 把已验证的上一组答案与下一稳定点一次提交。
  它不负责决定通用图的下一步。由图执行到达的等待见[进度合同](PROGRESS.md#进度与继续)。原图用摘要绑定，来源版本变化会阻止推进。
- [机器契约](../../api/run_platform/commands.py)和[请求样本](../../tests/fixtures/run_platform/v2/admission.json)
  与 [HTTP 回归](../../tests/unit/test_run_admission_http.py)共同检查输入。运行时仍需校验分支条件、权限和数据库事实。
  默认应用未挂载这十条路由，旧 SDK、bot、共享页和 Channel 均没有被接入或取得 v2 执行权。

## 调用边界

根路径 `/api/v2/runs`。拒绝跨源、重定向、混合凭据、重复或合并的控制头、查询串和歧义 JSON。
只接受受信身份适配器验证的 Bearer。每次针对当前主体、租户、来源、授权用途及委托链验权。
创建、回答、取消、查回和读输出分开。客户端不得送角色、执行者、策略或已解析版本。
POST 业务体为 UTF-8 JSON，限制 64 KiB，禁止重复字段、非有限数、未知字段、类型猜测和修复。
无正文接口不接受载荷。响应 `Cache-Control: no-store`。原票、业务键、输入、凭据和 URI 不进诊断、追踪或证据。
在隔离宿主限制流量并禁用访问日志。网关、客户端与生产密钥托管未验证前不向主应用注册。

| 方法与相对路径 | 请求 | 成功语义 |
|---|---|---|
| POST /reservation-tickets | 仅认证，无正文 | 200 返回 `reservation` 不透明原票。未登记、不落业务行，出站前固定原票和预期绑定。仅确定从未发起登记时可重新取票 |
| POST /request-keys | 原票作 `Idempotency-Key`，仅登记操作和目标 | 首建 201。同票同绑定 200。仅在有效未用窗口取回同一 `request_key`，不刷新截止 |
| GET /request-keys/receipt | 只带认证与 `Run-Reservation` 原票 | 先查原票映射，再判关批。不需要操作或目标，无副作用 |
| GET /receipt | 认证、`Run-Request-Ref` 和 `Run-Operation` | 用原引用查受理结果，无须原正文、原业务键或 Run ID |
| POST /request-keys/{ref}:abandon | 认证、`Run-Operation`，无正文 | 用公开引用定向封存。已受理只读回实际状态，不产生取消。重复放弃不改首次关闭时间 |
| POST 根路径 | 业务键作 `Idempotency-Key`，创建参数 | 202，Location 及当前 Run 快照。提交确认前不给成功 |
| POST /{run_id}/interactions | 独立业务键、等待实例、版本和完整回答 | 202，同一 Run 重新排队。重复同参只取原事实与当前可见快照 |
| POST /{run_id}:cancel | 独立取消键、原因和可选观察版本 | 见下表。取消所见只限最少状态，不继承正文读取权 |
| POST /{run_id}:retry | 独立重试键，显式新意图 | 202，关联新 Run。只允许可证无发送、未应用过回答且安全取消的原试点 Run。未知、重连和重填不得触发 |
| GET /{run_id} | 认证，独立读取授权 | 200，同一提交水位的快照与当前交互，无输入原文及凭据 |

**登记体**。四种操作用 `operation` 区分。`message` 绑定 `target` 和 `history_revision`。
目标为 `{"type":"multirag.canvas","mode":"draft","id":"canvas1"}`。发布用 `published` 和
`revision`（已观察的发布 ID），指定会话用 `session` 和 `thread_id`。草稿、发布和会话均由服务端按原始来源重验。
`interaction` 绑定 `run_id`、`interaction_id` 和 `revision`。`cancel`、`retry` 各只绑定 `run_id`。
签发不接收取消观察版本。业务摘要另含版本、操作、路由目标与全部有意义的实参，保留缺省与显式值的区别。
[可复核样本](../../tests/fixtures/run_platform/v2/admission.json)给出请求和判定表，示例 ID 不授予任何权限。

**查回字段**。`request_ref, operation, status, first_use_until, replay_until, server_time, next_action`。
已受理可带获权 Run 引用。两条 GET 不发键、不消费、不放弃、不补行、不清扫。缺行或跨主体一律隐蔽 404。
`reserved` 且首用仍开放对应 `recover_original`，仅允许同一原票同一绑定重送原登记，不能推断全局无人消费。
`accepted` 和 `closed_accepted` 对应 `observe`。只有**已提交**的 `closed_unused` 对应 `confirm_new_intent`。
服务端无法确认提交时从原票或原引用查回，禁止换键、自动转 v1 或把超时解释为从未执行。

## 两个时窗与一个不可判定响应

原票密封高熵 ID、版本、用途、可信主体和 UTC 日批次、不可复用世代。日批次约束首次登记。
先查已登记原行。关批与首建使用同一数据库屏障，锁后按实时时钟拒绝过期或未来批次。
旧票无行且批次已闭时登记返回 410 `RESERVATION_BATCH_CLOSED`，不能在新日补插。
已登记的跨日原票仍按原签发时刻 t0。操作和目标不进入预约唯一域，主体与用途分桶限额，取消容量独立。

首用 `[t0,t0+10min)`，同参重放 `[t0,t0+24h)`。预留未用、主动封存、已过重放期的写裁决分别按
首用期、封存事实、重放期拒绝。首用、放弃、到期扫描锁同一行，锁后用 PostgreSQL 的
[clock_timestamp()](https://www.postgresql.org/docs/current/functions-datetime.html) 判条件更新，再以事务提交定结果。
[隔离级别](https://www.postgresql.org/docs/current/transaction-iso.html)按读写区分。写事务用 Read Committed，GET 和取票用 Repeatable Read 只读快照。
甲在第 599.9 秒完成条件更新且尚未提交，
乙在第 600.1 秒可能仍只读到旧预留。两条 GET 唯一允许的待核对响应如下，HTTP 503。

```json
{"error":{"code":"RUN_CONTROL_PLANE_UNAVAILABLE","message":"Request outcome pending.","trace_id":"example","details":{"reason":"request_outcome_pending","next_action":"retry_lookup"}}}
```

甲提交，下一读为 accepted。甲回滚，清扫或主动放弃的封存未提交前仍待核对。丙先封存，迟到业务写入不得受理。
写入超期的 410 `REQUEST_KEY_CLOSED` 不能代替未使用证明。清扫限量、跳过锁、下轮复查，独立于 GET。
响应取回材料在首次受理或封存时清除，迟到的保留材料不能绕开时限。凭证清理不得早于签发加 7 日、
终态加 48 小时、原批次关闭、兼容和在途期限的最晚者。活跃、争议、未决、审计和恢复依赖延长保留。
删除先关闭写入并擦除正文，再保留不可执行的最小事实。清除后原键无补建权。引用与预约唯一域独立于密钥及摘要版本。
先部署双读、再切写。无法验证旧版、时钟、主库、恢复世代时 503。恢复和切主必须由库外控制面隔离旧主并重新确认可信基线。
只读旧库里的世代行无法独立识别回档。已测的是宿主更换世代后拒绝使用陈旧的 open 库。

[维护事务](../../api/run_platform/maintenance.py)由宿主显式调用并提交。换日、过期的等待、封存和回收由[收尾进程](COMMANDS.md#到期清理)定时调用，其余仍要人来调用。
`advance_day` 与首次登记互斥。未知时钟、未换日不能签发跨批新票。每主体每操作最多 64 个仍可首用的预留。
`seal_expired` 和 `collect_receipts` 默认每次 100 条、上限 512，跳过持锁行。
`oldest_unsealed` 供宿主检测积压，须再次调度扫描才会收敛。超期并不自动成为已封存。
`settle_ownerless` 在原等待 ID、revision 和 Run 版本仍吻合时到期收尾，撤权另需重新取得锁内治理事实。
`erase_closed_scope` 限排空且已无活跃 Run，擦除私有输入、回答与检查点，冻结别名范围。原资源删除由原域处理。
核验 `hold` 和全局保留门槛后才能回收。未用的交互、重试和取消键也查绑定原 Run，重试另查新 Run，
仍活跃或缺失终态证据时继续保留，Run 有不明或矛盾的动作时也保留。已删除的请求键不能补建。升级先双读，出问题时关闭新写、保留查回、
取消和封存。正常排空仅限已知可信世代，回档待定时先隔离。非空试点拒绝破坏性降级。

## 取消的唯一裁决顺序

同一事务内按首个命中条件裁决。管理员和受托服务都必须持各自签发的请求键。
主体含租户、身份来源、稳定身份及用途或委托链。同主体换其他凭据也须仍有当前权限。

| 先后 | 条件 | 结果 |
|---|---|---|
| 1 | 未认证、非本人、对当前或原目标失权 | 401 或统一隐蔽 404，不得通过冲突、过期、状态或查回探知 |
| 2 | 头或请求结构不合法、权威状态不可判定 | 分别为 400 或 503。拒绝显式 null、布尔和字符串版本 |
| 3 | 已封存或超过适用写窗口，含恰好到期 | 410 REQUEST_KEY_CLOSED |
| 4 | 原键与操作或目标不符，已消费同键改原因、版本值或有无 | 409 IDEMPOTENCY_KEY_REUSED，优先于终态 |
| 5 | 已终态 | 200 返回实际终态。新键只记无操作回执 |
| 6 | 已有在办意图 | 202 返回 cancel_requested。新键只关联原意图，原截止和 seq 不动 |
| 7 | 首次新意图 | 如给观察版本，须等于锁内版本。否则 409 RUN_STATE_CONFLICT，保留键。省略则沿用锁内 CAS |

当前 8，观察 7 或 12 都冲突。同一未用有效键刷新为 8 后可交。已消费却无终态或意图则 503。
无主 queued、waiting_input 或已消费再排队，在同一事务依次写 cancel_requested、cancelled、两条 outbox、
关闭开放交互并释放活跃范围。首个意图和原截止（加 30 秒）不可改写。禁止伪造 started。
不同主体各有回执及不可变主体记录。撤权与过期走独立治理，按原等待 ID 和 revision 复验，不能借用户键。
不能证明无在途风险时不可走快关，05.1 不引入有风险的执行路径。
S3 起，`running` 也按同一顺序立即取消，`fence` 加 1 使旧执行者失效，见[执行合同](EXECUTION.md#状态)。
S4 起，有不明许可的 Run 只写 cancel_requested 并返回 202，终态由收尾者写，见[取消与收尾](COMMANDS.md#取消与收尾)。

## 同一历史与同一组回答

一个权威 scope 只容许一个非终态 Run。草稿稳定工作区及其服务端会话引用必须指向同一范围。
发布新会话可独立，已有会话按原始来源与版本匹配。旧 v1 会话只取有来源的受控输入，在隔离库映射同一私有历史，
不得导入无来源、已有不明暂停或正在写入的现场。v1 副本、客户端 user_id、标题和最新发布版本均不能提供恢复权。
受理同事务写空壳和来源、私有输入、原版本、事件头、ownership、租约行、accepted 与 queued、outbox。
已有历史的对话在受理前拒绝，见[后台授权](EXECUTION.md#后台授权)。
消息正文仅 text。原图限定无副作用表单边界，禁止向任意插件分发。没有通用恢复引擎。

等待只经受信的原生稳定点适配。进入 running 与 waiting_input、不可变位置、等待组和事件一起提交。
回答绑定实例与 revision，按组件实例分组，空串、0、false 与缺项分别验证。缺、错、额外字段、过期、
非当前组和跨主体提交均不消费。只有真实接受才写一次待应用编号与回答、interaction.submitted 及 ready 通知，
该事件已使 Run 回到 queued。应用时校验同一原始位置，已应用标记与下一稳定点同提交，不把重放当成新答案。
业务图重入和成功历史见[执行合同](EXECUTION.md)，外部批准和发送归后片。

## 验收清单

- H1 逐项断开取票、登记及业务回包，分别覆盖提交前、提交后、同页查回和另一页先消费。核原绑定、旧键和配额。
- H2、H2a 双独立 API 与独立 SQL 读者。截止前真实持锁条件更新，过期后两 GET 只读，封存者并发。
  提交、回滚、退出、确认丢失、关批两序、扫描与显式放弃、密钥轮换、恢复隔离分别留证。
- H3、H3a 交叉上述七行，包括 7、8、12、缺省及非法类型。观察修正后提交，核键、意图、事件与原截止。
- H4、H4a 本人、管理员、服务各自新键、交换键、跨来源、跨租户、同名、撤权和 T4/过期/终态竞争。
  两序各至少 20 轮。分别杀掉提交前后进程，丢弃所有通知。独立查状态、回执、唯一终态、原始回答、可见性和范围释放。
- G01、G02 一次消费、G05、G09 身份、G11、G13–G14 范围和建库、G18、G21a、G23a–d/f 由
  [分期清单](HARNESS-ACCEPTANCE.md#阶段证据)核对。完整执行、客户端和混部不在本片。
- **由 05.2 S4 验收**，见[审批用例](../../tests/integration/test_run_approvals.py)。会触发 job 的部分尚未实施。G08 × G21 × G22 双 Run 同命令、同时缺审批。甲先获申请责任，乙仅观察。
  分开甲批准前撤回与进程死亡，迟到批准、乙恢复、交换甲乙各自再测。只允许一个有效申请，乙不继承发送权，
  撤回后不得复活。死亡仅同一有效 Run 新代可查回。会触发 job 时分别数审批交付与实际执行的授权、许可、
  网络、收件及效果。旧 MCP 同键不能证明实参一致。
