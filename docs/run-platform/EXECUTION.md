# H0-05.2 S3 · 领取、租约、接管、结束与投递

2026-12-24 · [RUN-ADR-16](DECISIONS.md#run-adr-16--由-postgresql-租约决定谁能执行) 的合同。依据、实测和当时的验收标准见[方案](HARNESS-05.2-S3.md)，
进度的存法见[进度合同](PROGRESS.md)。

**默认关闭。** 主应用不注册入口，也不启动本页的进程，生产仍走 v1。命令、许可、发送与审批见[命令合同](COMMANDS.md)。
可执行的图见[受理前图预检](PROGRESS.md#受理前图预检)和[放行的 Agent](COMMANDS.md#放行的-agent)。

## 状态

`t_ai_run_leases` 每个 Run 一行，受理时同事务写入。

| 字段 | 含义 |
|---|---|
| `principal` | 发起人的来源和用户编号，供后台重新验权。不含凭证，擦除历史时清空 |
| `engine` | 受理它的调度版本，开始执行时换成执行者的版本。空表示由不写版本的旧代码受理，还没有开始 |
| `owner`、`until` | 当前执行者的名字和到期时间，同时有值或同时为空。`owner` 只用于排查。取消后是正在[提问](COMMANDS.md#查询)的收尾者 |
| `takeovers` | 连续多少次接管后没有存下新步骤。开始执行、每存一步都归零 |

`fence` 为奇数表示正在执行，偶数表示空闲。

| 动作 | 条件 | `fence` | 公开事件 |
|---|---|---|---|
| 领取 | `queued`，闸门 `open`，版本未变 | +1 | `run.started` |
| 接管 | `running`，租约为空或已过期 | +2 | 无 |
| 续租 | 本代次的租约仍有效，重新验权通过 | 不变 | 无 |
| 让出 | 本代次的租约仍有效 | 不变，租约清空 | 无 |
| 等待表单 | 同上，与进度同事务 | +1 | `interaction.required` |
| 等待[审批](COMMANDS.md#审批) | 同上，步骤号不变 | +1 | `interaction.required` |
| 结束 | 同上 | +1 | 见[结束](#结束) |
| 取消运行中 | 本人取消，或治理原因 | +1 | `run.cancel_requested`、`run.cancelled`。有不明的许可时先只有前一个，见[收尾](COMMANDS.md#取消与收尾) |
| 取得查询资格 | `cancel_requested`，没有人正在提问，截止未到 | +2 | 无 |

- **每次写入都核对** `running`、`fence`、没有取消标记，并在拿到 Run 行锁之后读数据库时钟，确认还没到期。
  恰好到期算过期。过期的租约不会恢复，即使没人接管。
- 加锁顺序固定：issuer、历史范围、来源与授权、Run、等待、进度、事件。先锁 Run 会与取消互相死锁。
- 等锁和事务空闲都限 5 秒。冻住的进程由服务端断开，不会一直占着锁。
- 闸门为 `drain` 时不开始新的执行，已在执行的仍可续租、接管和结束。

## worker

```powershell
python -m api.run_platform worker --generation <世代> --slots 4
```

一个控制循环负责领取、续租和看门狗，不执行图。每个 Run 用自己的线程、事件循环和数据库连接，节点阻塞不会耽误续租。

| 时限 | 默认 | 到期后 |
|---|---|---|
| 租约 | 30 秒 | 其他 worker 可以接管 |
| 续租 | 每 10 秒 | 失败后每秒再试 |
| 未能确认续租 | 20 秒 | 按本机时钟主动停下，早于数据库拒绝 |
| 扫描 | 5 秒，随机错开两成 | 叫醒全丢时的最长等待 |
| 没有新步骤 | 600 秒 | 停止这个 Run |
| 停止后线程仍不退出 | 60 秒 | 进程以退出码 3 结束，由服务管理器重启 |
| 有序停机 | 60 秒 | 先在下一个保存点让出，超时的立即停下 |

**停止原因**

| 原因 | 处理 |
|---|---|
| 租约丢失、已取消或已结束 | 停止，不再写任何内容 |
| 撤权、停用或来源变化 | 停止，并把 Run 取消，有不明的许可时停在 `cancel_requested`。默认时限下 15 秒内生效 |
| 有序停机 | 让出，下一个 worker 不必等租约到期 |

停止后被截断的节点输出不会存成结果。SIGTERM 和 Ctrl+C 触发有序停机。Windows 没有 SIGTERM，服务管理器只能强行结束，等同于崩溃。

**反复让进程崩溃的图。** 连续 3 次接管都没有新步骤，下一次直接写成 `interrupted`，原因 `no_progress`。
进程崩溃会连累同一进程里的其他 Run，所以接管过一次仍没有新步骤的 Run 算作**可疑**，一个进程同时最多执行一个，存下新步骤后解除。
没有这条规则时，实测健康的 Run 会跟着有问题的图一起被中断。

## 结束

一个事务写完答案、终态、事件、历史版本和租约。

| 结果 | 事件 | 历史版本 |
|---|---|---|
| 图走完 | `message.snapshot`、`run.completed` | +1 |
| 节点出错且图没有处理 | `run.failed`，`workflow_failed` | 不变 |
| 值无法保存 | `run.failed`，`value_not_supported` | 不变 |
| 模型接口看不到原始的工具参数 | `run.failed`，`model_not_supported` | 不变 |
| 受理后宿主不再声明某个工具 | `run.failed`，`tool_not_declared` | 不变 |
| 进度损坏、缺失或版本不认识 | `run.interrupted`，`progress_unreadable` | 不变 |
| 反复接管没有进展 | `run.interrupted`，`no_progress` | 不变 |
| 有许可的动作查不清结果，或回执互相矛盾 | `run.interrupted`，`outcome_unknown`。优先于其他任何结束原因 | 不变 |
| 旧版本到期仍没走完 | 正在执行的 `run.interrupted`，其余取消。原因都是 `engine_retired` | 不变 |
| 撤权、停用 | `run.cancelled`，`revoked` | 不变 |
| 来源或历史变化 | `run.cancelled`，`source_changed` | 不变 |

- **答案来自已提交的进度**，不取内存里的文字。它按事件顺序拼接每个 Message 的输出，与 v1 保存的答案一致。
  PostgreSQL 不能存的空字符和残缺的代理字符换成 U+FFFD。
- 数据库、网络、内存等原因不说明图有问题，不写终态。Run 留在 `running`，等租约到期后接着跑。
- 提交丢了回应时不猜测。终态已写入则旧代次的重试被拒绝，没写入则由下一个执行者重新结束。
- 没有不明的许可时，取消运行中的 Run 立即完成。有的话停在 `cancel_requested`，终态由收尾者写，见[取消与收尾](COMMANDS.md#取消与收尾)。

## 后台授权

开始、加载、续租和结束都重新核对：发起人与所在租户有效、应用仍可见、发布版本仍有效、图与历史未变。
**不核对登录会话**，所以退出登录不影响已受理的 Run。

已有历史的对话在受理前拒绝，返回 422 `RUN_OPERATION_UNSUPPORTED`，`details.reason` 为 `history_not_supported`。
原因是执行只从冻结图开始，会丢掉之前的消息。

## 投递

```powershell
python -m api.run_platform dispatcher --generation <世代>
```

1. 用 `SKIP LOCKED` 取最多 100 条到期的 outbox，把下次时间推后 30 秒并提交。
2. 发到 Valkey。连接和读写各限 1 秒，不自动重试。
3. 成功后写 `published_at`。失败时，等待时间等于事件已经等了多久，最短 1 秒，最长 60 秒。

- 每个世代两条流：`run:v2:<世代>:ready` 叫醒 worker，`run:v2:<世代>:events` 通知读者。各保留约 1 万条。
  世代退役后可以直接删除。
- 消息只有事件编号、Run 编号和序号。至少一次，允许重复和乱序，不设死信。
- `ready` 用消费组分散叫醒，不使用待确认列表。流或消费组丢失时重建，漏掉的由扫描补上。
- **读事件只查 PostgreSQL**，用 [`read_events`](../../api/run_platform/ledger.py) 按序号分页，每次重新验权。还没有 HTTP 路由。

## 调度版本

[`ENGINE`](../../agent/journal.py) 同时是进度载荷的版本。**批次划分、汇合、循环、可恢复组件或工具循环重放的结果变了，就加 1。**
跟进 RAGFlow 时尤其要查这一条，待跟进的 [`9f7bc613b`](https://github.com/infiniflow/ragflow/commit/9f7bc613b) 就会改变批次划分。

- **不靠人记。** [样本](../../tests/fixtures/agent_progress/)是写到一半的真实进度，单测要求当前代码接着跑出同样的结果。
  结果变了就加版本，再录一份新的，旧样本不改也不覆盖：

  ```powershell
  uv run --no-sync python -m tests.support.run_progress_samples
  ```

- **受理时就写下版本**，所以旧 worker 不会领走它不认识的新运行。worker 只领取自己版本的 Run，另加旧版本受理但还没有人开始的，因为它们没有存过进度。
- 升级时先升级 worker，再升级 API。版本号变了才需要用 `--drain` 重启旧 worker，让它只收尾。版本号没变的新旧 worker 可以混跑。
- 旧 worker 保留 1 天。到期后停掉，再结束剩下的 Run：

  ```powershell
  python -m api.run_platform retire --generation <世代> --engine <旧版本>
  ```

- worker 每分钟检查一次，有其他版本没走完的 Run 就记 `other_engine_left`。

**首次开放必须换新的[世代](ADMISSION.md)。** S3 的 API 取消时不看许可，会把可能已经生效的动作写成 `cancelled`，新代码拦不住它。
换世代后，旧代码的 API、worker 和投递进程一律被拒绝。S4 的进程规则相同，可以与现在的混跑，它自己不会收尾。

## 日志与回退

日志只有编号、原因和异常类型，不含正文。需要告警的事件：`executor_stuck`、`other_engine_left`、`outbox_backlog`、`engine_retired`、`receipt_conflict`。

回退时先把闸门改为 `drain`，等执行中的 Run 结束，或用新版本的 `retire` 处理，再停进程。v1 不受影响。租约表有数据时迁移拒绝降级。

## 验证

| 证据 | 覆盖 |
|---|---|
| [test_run_execution.py](../../tests/integration/test_run_execution.py) | 领取、续租、接管、取消与结束先后各 20 次。旧代次逐项被拒，等锁时到期，逐表拒绝结束，撤权与退出登录，版本与世代 |
| [test_run_processes.py](../../tests/integration/test_run_processes.py) | 真实进程。六个位置强杀、冻结后恢复、阻塞的节点、反复崩溃的图、有序停机、Valkey 停机与不回应、流丢失、命令行 |
| [test_run_delivery.py](../../tests/integration/test_run_delivery.py) | 回滚零消息、多个 dispatcher、发送后崩溃、逐次退避、慢读不漏 |
| [test_run_together.py](../../tests/integration/test_run_together.py) | 各两个 API、worker、dispatcher 与收尾者，负载中随机强杀和冻结。无外部动作和有外部动作各一轮 |
| [test_run_upkeep.py](../../tests/integration/test_run_upkeep.py) | 过期等待、换日、封存与回收，以及它们与回答、受理的竞争 |
| [test_run_crossings.py](../../tests/integration/test_run_crossings.py) | 回复丢失与取消、换日、撤权、换会话交叉。两个运行争同一单据时各种离开方式 |
| [test_run_lease_migration.py](../../tests/integration/test_run_lease_migration.py) | 与空库初始化结构一致，旧库先建新表再迁移，非空时拒绝降级 |
| [test_run_progress.py](../../tests/unit/test_run_progress.py) | 答案与 v1 逐字相同，停止与让出，旧进度样本 |

没有验证：多台机器、数据库主从切换、Valkey 因内存淘汰流、Kvrocks、长时间压力，以及流式模型和真实供应商。
