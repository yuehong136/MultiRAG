# H0 交接用能力索引

本表为 [V4.3 R1 计划](HARNESS-PLAN.md) 的历史定位附件。[已合入范围与核验](HARNESS-HANDOFF.md)另列。
按原 A01–A19、B01–B55 保留上游对象标识、
第一父校验前缀与本项目的核查对象。一个判断只针对该行的 Harness 子能力。**74 项中有 31 项免迁、
5 项覆盖、21 项部分覆盖、10 项框架能力、5 项待核、2 项 Go 差异**。不能把 74 项当成 Python 欠账或验收数量。

- A 组的起点为 `e7c068747` 和 `956357b99`。原常规游标在核查时为 `844e3ea64`。
  B 组为之后的专项样本，含已提前吸收的能力。查阅上游的历史截点为 `7767ec4e3bedffd0844e3c2c8e99865fed222f02`。
  正式状态始终以 [常规进度](../ragflow-porting/PROGRESS.md) 和 [Web 固定版本](../../.github/consumer-web.json) 为准。
- 依据中的「账」指已有移植记录，「源」指静态代码或差异，「链」指核到实际调用关系，「控」指历史受控验证。
  P0–P3 表示专项复核顺序。覆盖只适用于原对象与条件。框架能力先核本地消费者。免迁仅表示该子项无需独立的 Python 实现。
- 在上游仓库中用 `git rev-list --parents -n 1 <SHA>` 定位真实第一父，对照表中前缀，再比较第一父和目标整树。
  另查引入、后续撤销、目录外消费者与实际默认入口。若对象不全或第一父不符，标明待核。
  后续按 [仓库约定](../../AGENTS.md) 和 [项目映射](../enterprise-identity-mcp/RAGFLOW_PORTING_MAP.md) 拆分 Go、生产 Python、Web 与退役证据。
  不从这张表推进历史游标，不把候选或已删除的路径算作生产行为。

## 05.1 的跟进入口

2026-12-23 07:51 UTC 核对 RAGFlow [main 5e5871130](https://github.com/infiniflow/ragflow/commit/5e5871130a3ba8ef9e99071cfde3660763a1e3cc)
与[正式版 v1.1.0](https://github.com/infiniflow/ragflow/releases/tag/v1.1.0)。
这是有限路径的源码复核，没有扩大 74 项范围或重新签收正式批次。生产默认行为要核下列真实入口。

| 上游线索与实际消费者 | MultiRAG 对应位置 | 下次同类改动先验什么 |
|---|---|---|
| A01、A06、B33。Go [启动装配](https://github.com/infiniflow/ragflow/blob/5e5871130a3ba8ef9e99071cfde3660763a1e3cc/internal/server/bootstrap/agent.go#L96-L112)有 Kvrocks 时配置 24 小时 checkpoint 和 tracker，缺失时走内存。[RunAgent](https://github.com/infiniflow/ragflow/blob/5e5871130a3ba8ef9e99071cfde3660763a1e3cc/internal/service/agent.go#L2100-L2113)查待恢复中断，再交给 [runner](https://github.com/infiniflow/ragflow/blob/5e5871130a3ba8ef9e99071cfde3660763a1e3cc/internal/service/agent.go#L2252)。[Canvas](https://github.com/infiniflow/ragflow/blob/5e5871130a3ba8ef9e99071cfde3660763a1e3cc/internal/agent/canvas/scheduler.go#L470)仍创建 Eino workflow，[UserFillUp](https://github.com/infiniflow/ragflow/blob/5e5871130a3ba8ef9e99071cfde3660763a1e3cc/internal/agent/canvas/node_body.go#L138-L150)和[恢复](https://github.com/infiniflow/ragflow/blob/5e5871130a3ba8ef9e99071cfde3660763a1e3cc/internal/agent/canvas/interrupt_resume.go#L107-L126)读取中断上下文 | [本地 Go RunAgent、CancelAgent](../../internal/service/agent_execution.go)与[中断适配](../../internal/agent/canvas/interrupt_resume.go)。Python [Canvas](../../agent/canvas.py)继续走 v1。隔离试点在 [open_wait、submit](../../api/run_platform/ledger.py)与 [forms](../../api/run_platform/forms.py) | 先比等待 ID、实例分组、原始位置和第二轮。表单变化通常看 Python 两个职责与[真实 HTTP](../../tests/integration/test_run_admission.py)。只动 Go tracker 时先核本地消费者，不能抄 TTL 给 SQL 凭证 |
| [47e831a79](https://github.com/infiniflow/ragflow/commit/47e831a790b51f952f18ed3167320594cbe0631d)。[分支选择](https://github.com/infiniflow/ragflow/blob/5e5871130a3ba8ef9e99071cfde3660763a1e3cc/internal/agent/canvas/multibranch.go#L224-L260)按同一父的显式子依赖补入生产者 | [本地 Go](../../internal/agent/canvas/multibranch.go)保留 `branchTargetDependencies`，Python 看 [MultiBranch](../../agent/multibranch.py) 与批前依赖。Web 核 `src/pages/agent/operators/serializers.ts` | 用[同一保存图](HARNESS-PLAN.md#两个能改变结论的图样本)核先后、次数、许可与异常。差异待验。05.1 未改变路由或放开副作用 |
| B49。[v1.1.0](https://github.com/infiniflow/ragflow/blob/43ee1ef65c11b15f6979c7a487fed7cc47a3da98/internal/harness/graph/pregel/engine.go#L357-L362)在恢复判断前写入，随后[无检查点分支](https://github.com/infiniflow/ragflow/blob/43ee1ef65c11b15f6979c7a487fed7cc47a3da98/internal/harness/graph/pregel/engine.go#L459-L464)再次写入。[主干](https://github.com/infiniflow/ragflow/blob/5e5871130a3ba8ef9e99071cfde3660763a1e3cc/internal/harness/graph/pregel/engine.go#L467-L476)在未载入时写入一次 | [本地 Go Pregel](../../internal/harness/graph/pregel/engine.go)非 nil 输入写入，nil 走恢复。Python 没有同构的预写和复写分支 | 首次、带查询恢复、明确新回答三组分开。05.1 只证明[同组应用一次](../../tests/integration/test_run_admission_competition.py)。另测 10、恢复携 100、合法相加 110。不能用稳定点等同完整图 |
| B47。[PushContext](https://github.com/infiniflow/ragflow/blob/5e5871130a3ba8ef9e99071cfde3660763a1e3cc/internal/harness/core/agent_loop_push.go#L36-L94)有策略时取活动轮快照，否则无策略分支直接入队。[本地 Go](../../internal/harness/core/agent_loop_push.go)空闲时仍给策略 TODO | 空闲有策略用调用方，活动有策略用轮上下文。旧 Push、nil、无策略、调用方先取消、轮先取消和 deadline 独立验。B48 另核强度与升级 | 策略看到取消并不保证入队失败。分别数观察、入队、late item、抢占与终结。Python 的 HTTP 断开、显式 Run 取消和平台治理互不替代。当前无对应 Push 默认消费者，先核行为再定移植范围 |

新提交先查入口和第一父，再查落地、撤回或被替代的后续变更。按 **SHA × 子能力 × 端** 记录
`upstream`、`syncCost`、`targets`、`regression`、`evidence` 和 `retirement`。
例如 B49 先核 Go 输入及恢复调用，再找 Python 有无同一轮写两次，Web 只查是否确实发过第二份请求。
若生产无需改动，记录零处改动及核查时间。旧入口按 removed、verified-absent 或 retained 逐条留依据，
保留项写明 consumer 与 exitWhen。这里复用既有映射与行为测试，不创建第二套账本。
Eino 与独立 Harness 后续若变更分工，先证明默认入口、旧快照与回退语义，再改同一套适配。
当前仅证实自研代码在迭代，不能推断官方已决定退役 Eino。

## 回到代码的入口

| 能力 | 本仓定位 | 相关验证 |
|---|---|---|
| 图与检查点 | [图引擎](../../internal/harness/graph/pregel/engine.go) 的 `applyInput`、[Go 业务分支](../../internal/agent/canvas/multibranch.go) 的 `branchTargetDependencies`、[Python Canvas](../../agent/canvas.py) 的 `_run_impl` | [批前依赖](../../tests/integration/test_canvas_dag_dependencies.py)、[图执行路径](../../tests/unit/test_canvas_path_reset.py)、[共享流](../../tests/unit/test_deferred_message.py)、G02–G05 和 G11 |
| 模型与工具 | [模型工具循环](../../core/llm/chat.py) 的 `_ToolRun`、[Agent 组件](../../agent/component/agent_with_tools.py) 和 [MCP 会话](../../api/identity/mcp_interactions/tool_gate.py) | [模型重试](../../tests/unit/test_llm_model_retry.py)、[诊断隐私](../../tests/unit/test_agent_observation_privacy.py)、G07–G10 |
| 事件、权限和回放 | [CanvasTrace](../../agent/harness.py)、[Run 事件](../../api/run_platform/events.py) 与 [运行状态](../../api/run_platform/domain.py) | [生命周期](../../tests/unit/test_run_platform_domain.py)、[Schema](../../tests/unit/test_run_platform_schema.py)、G11–G17 |
| B42 覆盖值 | [Go 聚合器](../../internal/harness/graph/channels/binop.go) 的 `isOverwrite` 与 `BinaryOperatorAggregate.Update` | 值、指针、带类型空指针及重复覆盖分别验证，另测引擎到通道和恢复。保留现有标量冲突保护 |
| B47 和 B48 | [推送策略](../../internal/harness/core/agent_loop_push.go)、[活动轮快照](../../internal/harness/core/agent_loop_preempt.go) 和 [取消强度](../../internal/harness/core/cancel.go) | 策略观察、入队、取消升级分开验证。与 Run 的持久取消分别判定 |
| 目录外关联样本 | [轻量化对照与分支依赖](HARNESS-PLAN.md#两个能改变结论的图样本) | `47e831a79`、`b38e69f6f` 和本地 01C、02A、03、05、06 作为额外样本，不重复计入 74 项 |

## A 组 · 历史覆盖 19 项

| ID | RAGFlow SHA | 第一父前缀 | 判断 | 依据 | 顺序 | 本项目核对对象和退出条件 |
|---|---|---|---|---|---|---|
| A01 | `e7c068747e1aa4e1dcb59f1e0f8b2f2ecd9e88b1` | `7d94b0818e` | 部分 | 链 | P0 | 01A/B/C 已合入。05.1 验证有限等待持久化，执行恢复和带外部动作的冷启仍待验。 |
| A02 | `956357b997dae94b1953cabb108436811bbdc97f` | `ee1c503471` | 部分 | 链 | P0 | 核对工具轮次、决策槽、Home 和 MCP 的实际执行者。不要给同一调用建立两份收据。 |
| A03 | `06ededb26ad3ca2919130031d75ae3dc5024a87b` | `a4fcc988e7` | 免迁 | 账 | P3 | 保留现有循环和上限。不得仅因 Go 内部整理改变 Python 的轮次。 |
| A04 | `2362210caf098c58e4eaac17797ee5122387539d` | `11e14a8353` | 部分 | 链 | P1 | 把新回执、错误投影和对账事件纳入 LOG 的脱敏与撤权回归。 |
| A05 | `706e0d2d06253e59b42b921f9081b0dcdf677ecb` | `4f02ba4cf4` | 部分 | 源 | P1 | 复用已落地工具贡献与直接返回。恢复后重验授权、撤销、子任务缩权。 |
| A06 | `5b0b86c2767f1dfce4e699e20216470d2c67542b` | `dd46ece3bc` | 部分 | 链 | P0 | 保持损坏进度拒绝路径。补持久恢复、分叉权限和过期追踪，和 B07 去重。 |
| A07 | `54fb5b0fa779db73db25f26f473ee9a838d712e2` | `d44359826d` | 免迁 | 账 | P3 | 测试调整不新增分块实现。仍要验证流重试。 |
| A08 | `63bdf5c5b1a96303d009279ce4ff7b5c319611d9` | `3c946a7e58` | 覆盖 | 链 | P1 | 保留 01B 的有界输出和关闭。新网关积压与断流另跑 G10、G12。 |
| A09 | `97a4c64cc807b2513d3e9f936edcb0f2f882f34a` | `d770217b25` | 覆盖 | 账 | P2 | 已有字符边界。Unicode、字节和模型 token 的限制各自验证。 |
| A10 | `fcf2ca869b20601902def8b1c58417975311d637` | `5ba25a5267` | 免迁 | 账 | P3 | 保留取消、资源释放的断言，无需移植测试用上下文原语。 |
| A11 | `ba552f64b97a7c77e051f651f25b465b82fe601b` | `3195d6fa89` | 免迁 | 账 | P3 | 保留截止、次数与错误分类。真实退避另核 B11、B36。 |
| A12 | `17e3e34e78cdbb5177d2d0f1044057d78790fcdf` | `d0d0339428` | 免迁 | 账 | P3 | 按 Python 任务、生成器的生命周期验退出和取消。 |
| A13 | `19fcb4a98124981e3764b18d8e10f7a9fd148daf` | `918229613a` | 覆盖 | 链 | P2 | 已有快慢分支汇合。非相邻、跨深度和动态路径另归 01A、01C。 |
| A14 | `8db68e3eecbb7c7c7aebecc54b60f4370d29ca87` | `3cba34d67f` | 部分 | 链 | P1 | 已提前吸收部分图能力。子图恢复与状态隔离仍须独验，和 A05、A06 去重。 |
| A15 | `dd20561fcafcc94dff4c0e430f9365aad0db1ebc` | `82f3735770` | 部分 | 账 | P2 | CanvasTrace 只用于受权诊断与离线比较。继续执行须走持久等待。 |
| A16 | `7a4e1b603444cbb7162e0e2805ca4e3c93c73d17` | `863b35db7f` | 免迁 | 账 | P3 | 沿用现有集合判断。空值和结构值按各组件合同验证。 |
| A17 | `7df7384b210f3304b9bdfd06bfb8b47f0407edb4` | `5236c8f659` | 覆盖 | 账 | P2 | 已有图和实例标识。回归不同租户、不同实例的隔离。 |
| A18 | `add7b9486f8eb584a5b9d7b7bdf69863383036c3` | `289ca28ce2` | 免迁 | 账 | P3 | 复用应用配置读取与密钥管理，不增加无消费者的开关。 |
| A19 | `0aa2993d55c2da8d43ccfe3fd1d968737701c541` | `106c2d0a41` | 免迁 | 源 | P3 | 格式与说明不单派。其它模块的能力另按原归属处理。 |

## B 组 · 后续复核 55 项

| ID | RAGFlow SHA | 第一父前缀 | 判断 | 依据 | 顺序 | 本项目核对对象和退出条件 |
|---|---|---|---|---|---|---|
| B01 | `bd355deaa9953f9dbd488f275787ab8f20891818` | `890a414a47` | 免迁 | 源 | P3 | 工具集为空和阈值边界沿用本地实现。 |
| B02 | `86021932ae83060919bb9cb1bef9761daf176433` | `d357eea8ef` | 框架 | 源 | P2 | 在实际存储适配上区分缺行、损坏与嵌套失败。 |
| B03 | `4d68e154ce17e6cace294a0c6ba4929b82e8da1e` | `166758cb0f` | 免迁 | 源 | P3 | 无执行路径变化。 |
| B04 | `d7661b676d42af5d17381c99a39325847cb41926` | `2409248801` | 免迁 | 源 | P3 | 示例不构成 Skill 执行证明。继续用原宿主权限。 |
| B05 | `fa5762336baa721dbbb06ec5f2b6449d3daca768` | `01d351b54a` | 免迁 | 源 | P3 | 测试上下文不产生新的排队合同。B47 单独核。 |
| B06 | `52519e2fd7e5c5332d5b79ed6d7e125deac35a88` | `ebb7bd29c6` | 免迁 | 源 | P3 | 保留现有解析行为，契约变化时再测空行和文件边界。 |
| B07 | `110ed630bdfcbde422745f9040412a8652d3af33` | `9c81d9be8b` | 部分 | 账 | P1 | 复核任务、节点、引擎与默认策略顺序。02A 模型重试不能证明图重试等价。 |
| B08 | `68f8260821c5c41a612666a90afc899e422c02ef` | `110ed630bd` | 免迁 | 源 | P3 | 子调用深度和总预算归 H6。 |
| B09 | `5a0bcf78589b5654a4a6540e9463d6f4f53abb90` | `31812e1de5` | 免迁 | 源 | P3 | 示例变化未引入生产构造路径。 |
| B10 | `9fc3e22f0f67f459db57935d0c9c3d0651b327fd` | `5a0bcf7858` | 免迁 | 源 | P3 | 文档变更不改 API。 |
| B11 | `3791f27b382fb1aa196e5475be3e9ca250f124d2` | `e3def573d4` | 待核 | 源 | P1 | 用屏障验证重试重新取得并发名额、退避释放和取消后零新调用。 |
| B12 | `de029503eef580d671aa9e6983f9ff341fcbb35c` | `c12abf3f7f` | 免迁 | 源 | P3 | 文档链接不产生业务迁移。 |
| B13 | `6c2bca893c17c74816ecb929db1d4af8787e470b` | `da4a62b027` | 免迁 | 源 | P3 | 保留故障与截止反例，测试调整不新增执行器。 |
| B14 | `ba625dc52b34a27fd88ad0e88a538c39393b24bb` | `0f08bf1d16` | 部分 | 源 | P1 | 区分模型与存储同时失败时的原因，外部仅返回安全摘要。 |
| B15 | `b7ce6a3708b25d0b417be9d437d939a0349be4fd` | `fe63e09781` | 框架 | 源 | P2 | 在业务 outbox 上验证容量、拒绝与保留。 |
| B16 | `c0cf9e9d062e165119e49ed9bd6807b306d6d414` | `c81fd41ccd` | 免迁 | 源 | P3 | 测试调整无运行期所有权变化。 |
| B17 | `fe6a6a004aa42d1304ba23b028db6aab70d79f8e` | `ebe33eaa8b` | 免迁 | 源 | P3 | 说明和许可引用更新无生产入口变化。 |
| B18 | `44b8d366baee57f7c8774bb0c4351b837acdd280` | `8f8699cb6c` | 框架 | 源 | P2 | 新建与存量投递配置均验证容量和拒绝，与 B15 分开。 |
| B19 | `72a541dd414a1bbaf5ba9bb9324bb308a4643a9e` | `921d652808` | 框架 | 源 | P2 | 核对追踪退出、共享可变状态和资源释放。无消费者不建全局实例。 |
| B20 | `c890faa9b023168ea0ad1df28ef85fed2156b923` | `d4913cc782` | 免迁 | 源 | P3 | 用可控时钟保留取消时序，不降低断言。 |
| B21 | `6ef1351190fcc628caad7d80606d812e93b47188` | `98fa2413e2` | 覆盖 | 源 | P2 | 回放越过尾部为空。核对起点含义，不能把不同游标定义混用。 |
| B22 | `7d7b784e86bd34a116fc290f7219f0559434c132` | `eed45dc110` | 部分 | 源 | P1 | 工具名、深层历史、附加字段和引用需跨轮隔离。06 仅覆盖一部分。 |
| B23 | `387fdeb3fff0a15b823b1755bead3d4053fc2d7a` | `7d7b784e86` | 部分 | 链 | P1 | 末轮已有合法回答时正确结束。按入口核轮次、直接返回与流失败。 |
| B24 | `f4931a94543fdc75d5a88514dc5cb4d6910c4e12` | `271f601ca2` | 免迁 | 源 | P3 | 保留图集成回归，测试本身不新增运行能力。 |
| B25 | `b811e5bf67342b15d17030537dc893296519ade0` | `cfd41e569f` | 待核 | 源 | P1 | 验证可重试分类、包装错误和永久错误。文本前缀不能授予派发权。 |
| B26 | `7fde2d322bc0e43164603b36ae2312c3bc774633` | `c65f0e1ffe` | 待核 | 源 | P1 | 追子工具收到的完整历史、撤权和同文新意图，避免重复拼接。 |
| B27 | `752dc02157fdb30d80ddf2c1353ac21093209871` | `99ae9ca5ad` | 部分 | 源 | P1 | 验证并发回调、移交、暂停之间的会话值隔离和复制。 |
| B28 | `7c8a7f26a1483185b8359fcf2abccad6da0dfcbc` | `aea8be4777` | 免迁 | 源 | P3 | 保留取消断言，检索行为由对应模块核对。 |
| B29 | `6ef2656a4daf6e19fd7c957d2c9c27d9e4b42965` | `1ed2737ffa` | 部分 | 链 | P1 | 验证关闭恰好一次，重复断开或重订阅不能遗留生产者。 |
| B30 | `e1511aea110a4fcbb2025576351a89c9306b8d61` | `4e730d4d0f` | 框架 | 源 | P2 | 仅在真实存储存在同锁重入时处理，并验证批量读取。 |
| B31 | `2fb37b43f7dc6e910836ddd6a0a1212144af62f3` | `69fc4c9ec6` | 免迁 | 源 | P3 | 保留删除和压力测试，无独立 Python 语法迁移。 |
| B32 | `4f511a5c7fccb4963f6c633f5ffcd847d28d1f0f` | `1214362c8f` | 部分 | 源 | P1 | 恢复后保持变量类型、有序归并、自定义合并和别名。 |
| B33 | `f37a9cf50d8eb00e42d46fa4e725eca2d7179523` | `d3ee290f56` | 部分 | 源 | P0 | 05.1 已验二次等待、已答、撤权与终态冲突。保留模型、回调和通用图中断验证。 |
| B34 | `2096707f6106f315b8c37ec26c035b98bc35b88e` | `38725dc070` | 部分 | 链 | P1 | 活动条件求值失败须传播。覆盖未选边、异常转向和取消。 |
| B35 | `5268b33a39a948931ea285a7fce8ec50461f359b` | `9a81eddfd8` | 部分 | 源 | P1 | 验证子任务私有上下文和中间值在检查点前后的深层隔离。 |
| B36 | `170d185917541d37d17fcfe3281d12275e921d59` | `13c2be2a8f` | 部分 | 源 | P1 | 工具退避可取消，SDK 不能刷新总截止或预算。 |
| B37 | `bf8d0dc8d58e31e33f0853033cd6596bbdb39970` | `8f1a07afc6` | 免迁 | 源 | P3 | 注释变化不允许删除有真实消费者的移交与订阅。 |
| B38 | `2837615a43dc0c9da34b9d9a370905e758f5effc` | `505623d4ec` | 框架 | 源 | P2 | 核实际暴露的评估与存储行为，无需复制内部辅助函数。 |
| B39 | `47ec164933f6bc4be71e2da82332ffd6d48158c5` | `baa7e23edb` | 待核 | 源 | P2 | 删除或到期后核搜索、摘要、缓存和授权读取。待确认本地消费者。 |
| B40 | `91c702e86be3dcb3cabc9f6d81e485d02241bef8` | `687a9dc87f` | 部分 | 源 | P2 | 结果裁切同时核字符、预算、日志边界，与 A09 和 B55 共用样本。 |
| B41 | `58d8fb6d5a9aafb04caa5475fc498928dfe4e154` | `33e29d8003` | 免迁 | 源 | P3 | 已排除仅格式变化，不再派上下文迁移。 |
| B42 | `9469f3d60f6fac37fe4b2736cb44e25154426fdf` | `55e2b9a7ee` | Go 差异 | 控 | P1 | Go 聚合器的值包装和带类型空指针有受控失败。引擎层另验，不给 Python 06 重复派工。 |
| B43 | `58ad5e368be09cd36571f4597486d8cda315309f` | `e6008feaa4` | 框架 | 源 | P2 | 最后任务在等待注册前后完成、超时或取消均需正确唤醒。 |
| B44 | `de7d6bcc40314720c4809576589933eaf4889d79` | `87548c8d74` | 免迁 | 源 | P3 | 本专项仅测试。其它模块的终态错误码单独归属。 |
| B45 | `b1b7205d2d59fac0acca3d8d9bd58a2ca7e3b7fb` | `ae60866ef0` | 免迁 | 源 | P3 | 辅助测试删除不改变离线分叉禁外发的约束。 |
| B46 | `3a6b915d36f18c09eab0345c83fddbc1a00b0815` | `742f5baad0` | 框架 | 源 | P2 | 核重名顺序与深浅复制。业务可变值由原组件负责。 |
| B47 | `4b0d163a4fc999678d5afa904813992c5a58c5fa` | `c2e15069d9` | 框架 | 源 | P2 | 有策略且空闲时才看调用者上下文，活动轮用本轮上下文。观察取消不保证拒绝入队。 |
| B48 | `40b6296c0ba086b6ce51abb31b84ca81ada53969` | `401e90a735` | Go 差异 | 源 | P1 | Go 取消强度存在静态差异。验证并发升级后不能降级，不能由此推断 Python 故障。 |
| B49 | `14f10edb386eee9e203d39fb1476454ea27e3942` | `f8b1958d3c` | 部分 | 源 | P0 | 检查初始输入、恢复和合法新回答三种语义。未证实生产 Python 双应用。 |
| B50 | `cbda35ed6e382541be12be856e8e17713fb78579` | `c3d3afc6a2` | 免迁 | 源 | P3 | 不稳定测试须替换为可控时钟和次数断言，跳过不算通过。 |
| B51 | `bf42533802ff7afe73f4b4b46d5caaa443c90a55` | `7f32967a35` | 框架 | 源 | P2 | 核对真实引用、旧协议和分叉消费者后再退役旧标识。 |
| B52 | `7c437291a1e1cf86ed824bac8be3345bc9b685c7` | `4fab7ca593` | 免迁 | 源 | P3 | 已判定为注释和空白变化，无独立业务改动。 |
| B53 | `e33e5bb4b149ebd2b8d4a9e8a6bbae6369d74207` | `1916677b45` | 待核 | 源 | P2 | 核对知识编译和 Agentic 入口。提示文本差异本身不能证明行为缺口。 |
| B54 | `7ffa467e7cc23bc84ceb75da60d1931a1062979a` | `90e964ccda` | 免迁 | 源 | P3 | 说明整理不产生业务迁移，构建约束独立核。 |
| B55 | `16a376fbc86da7e3312d8c3ad96af2b50b38acf0` | `95e9eaf6b0` | 部分 | 源 | P2 | 工具摘要与 A09、B40 共验，Skill 字节上限单验。 |
