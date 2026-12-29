# 批次工具和交接格式

在 MultiRAG 根目录用项目 Python 运行 [ragflow_batch](../../../../scripts/ragflow_batch.py)。只读本地 Git 对象，默认上游为 `RAGFLOW_REPO` 或兄弟目录 `../ragflow`，Web 为 `../web`。全局参数 `--upstream`、`--web` 放在子命令前。默认只输出 JSON，不 fetch、不切分支、不派发。

## 只读分析

```sh
uv run --no-sync python -B -m scripts.ragflow_batch plan --after "$LAST_DISPATCHED" --upper "$FROZEN" --count 20 --brief
uv run --no-sync python -B -m scripts.ragflow_batch history "$SHA"
uv run --no-sync python -B -m scripts.ragflow_batch replay "$OLD_BATCH"
```

- `plan` 排除起点，确认起点在上限第一父链上。逐项列 SHA、父提交、标题、含重命名的路径、完整 diff 哈希、涉及栈、共享路径、历史和后修候选。上游路径要映射到本地后再派工。`reviewSplit` 在变动达 30 条、跨至少 4 个目录或涉及多端时提示拆分，实际按能力判断。`reviewPythonFromGo` 提醒检查 Go 或共用配置对生产端的影响，不能代替读 diff。
- `parentReviewItems` 提醒检查修改、删除或改名的既有非 Markdown 路径。`--brief` 也保留第一父 `parent`。按[父提交核对步骤](../SKILL.md#核对父提交的原有能力)判断实际依赖，新增文件也可能调用已有能力。
- `retirementReview` 在完整和简版计划中均提示逐能力[同步清理过时实现](dual-stack.md#同步清理过时实现)。`oldPaths` 按 SHA 列出上游删除、改名的旧路径。纯新增、文件内替换和本地独有的旧实现也须核对，不能用空提示判定无候选。
- `--brief` 只精简屏幕输出。去掉该参数可查完整路径和后修。`sharedCalls` 在变动行搜集形如 `s.docEngine.UpdateChunks(...)` 的共同调用，提示不同文件可能依赖同一服务。检查实际类型、调用方向与测试替身，不能仅按名称排序或串行。
- `history` 动态索引移植账本和历史判例中 7 至 40 位 SHA 引用，返回行号及摘要。命中时查原文、实际代码与回归，尤其提前采用、延期、已知缺陷和兼容退出。未命中时继续按接口、PR 和符号搜索。
- `mappingIndex` 给出[长期映射表](../../../../docs/enterprise-identity-mcp/RAGFLOW_PORTING_MAP.md)路径和按 SHA 命中的行号。按变更文件、改名前后名称和目录前缀查表内反引号路径，支持一组花括号缩写。行号只供定位，表中未登记的别名、跨目录消费者与语义变化还要按[持续同步规则](dual-stack.md#持续同步与映射)追查。
- `later` 在冻结范围内保留显式 SHA 引用，同路径修复候选和其他变动分别按标题词和路径重叠列前三项。需要完整时间顺序时给 plan 加 `--all-later`。跟进撤销、重做及调用方后修时查实际 diff，结合 `git log -S` 和文件演进补查。标题、摘要和计数只供定位。
- `versions` 展示本地后端和 Web 的 HEAD、脏状态与消费者 pin。Web 缺失单列。开发 HEAD 与受验版本分开记录。
- `webReviewItems` 提醒复核包含 Go、Python、Web 或构建配置的提交。按[用户任务](web.md)判断哪些需要改 Web。协议或其他路径也可能改变用户行为，按实际影响补查。
- `replay` 可接多个已有 `scope.json` 和 `delivery-complete.json` 的旧批目录，兼容部分历史字段变体。核对第一父顺序、逐路径状态和游标范围，不重判原业务验收。缺少必要字段时回查原始记录，不能从计划末项推断已派或已验范围。

## 磁盘和缓存

`plan` 和 `--brief` 在输出的 `disk` 中报告目标路径、可用字节、最低 GiB 和 `low`。有 `--init` 时检查目标卷，否则检查后端仓库卷。缺失目录按最近已存在的父目录计。读数不写入冻结的 scope，也不阻止只读规划或保存模板。

每批派工前、并行加开重型验证前及收尾后执行 `space`，列出实际批次目录、工作树和另用的临时卷。默认预留 20 GiB 供一轮构建和验证周转，可按冷缓存和并发峰值给 plan 与 space 传同一 `--min-free-gib` 正整数。同卷余量不能重复分配。退出 1 表示有卷不足，2 表示参数或探测失败。先暂停新增重型工作，保留在途任务，回收已结束任务的自有临时资源或调整并发和目标卷，再复查。只读请求不做清理。

所有批次 Go 构建、测试、race 和跨平台命令通过[登记入口](../../../../docs/development.md#事前登记验证命令)运行，包括间接调用 Go 的脚本。下面用已登记、已创建的本任务证据目录和一个 Go 包示例，按实际范围补齐输入和参数。

```sh
python3 -B -m scripts.ragflow_batch space "$BATCH" "$EVIDENCE" "$PWD" &&
  python3 -B scripts/run_registered.py --evidence-root "$EVIDENCE" --label go-test \
    --input go.mod --input go.sum --input "$SOURCE_FILE" \
    -- "$(command -v go)" test "$GO_PACKAGE"
```

同一验证组可由一个登记脚本顺序执行并复用组内缓存。子命令继承独占的 `GOCACHE` 和 `GOTMPDIR`，不能改回全局路径。将需要保留的报告、二进制和交接证据写在临时目录外。成功、失败或取消后核对 journal 末条 `finished` 的 `process_group_absent`、`owned_absent` 均为真且 `cleanup_errors` 为空，分别保留原始退出码和清理结果。异常退出若无收尾记录，按登记路径、进程和借用关系复核，不能按名称批量删除。

集成人汇总清理前后读数。回收前确认已结束、归本批独占、没有其他引用，工作树还要核对交付提交、未提交改动和忽略文件。保留原始失败、证据和在用资源。不得常规执行全局 `go clean -cache`、清模块缓存或批量清 Docker。共享缓存异常增长时报告实际路径、大小和使用者，按单独授权处理。

## 执行与交接

用户要求执行或保存时，给 plan 增加 `--init "$BATCH"`，只向新的项目外目录写入 schema 3 模板。各执行线共用同一冻结结果。旧批次沿用原格式读取、交接和检查，schema 1 按整笔 `reviews`，schema 2 按子能力评审。保留原证据、批次及游标，不自动升级、补填或追认新规则。各文件版本必须一致。按需使用[事前登记验证命令](../../../../docs/development.md#事前登记验证命令)。

| 文件 | 维护者与填写方式 |
|---|---|
| `scope.json` | 规划生成后保留原始输入。所有文件按 `n` 和完整 `sha` 关联 |
| `dispatch.json` | 协调者在各项 `work` 列子能力 `capability`、上游路径 `sourcePaths`、汇总负责人 `owner`、本地路径 `writes`（带仓库前缀）、接续条件 `requires` 和[退役核查](#退役核查)。同编号的能力名唯一，跨项同路径单写者。实际派发后才把 `dispatchedLast` 从起点更新到已派末项 |
| `handoffs/<owner>.json` | 用下方 handoff 命令生成初始内容。每项填 `backend` 和 `web` 的完整候选提交数组、`evidence` 和 `state`。已验证且交付的子项写 `ready`，部分交付写 `partial`，缺口写明原因。已有覆盖可无新提交。补验保留原始记录 |
| `acceptance.json` | 集成人逐项填写 `note`、`state`（pending、partial、blocked、accepted）、`testedBackend`、受影响的 `testedWeb`、`evidence` 和按子能力名索引的 `capabilities`。复用较早组合时在 `reuse` 说明输入、差异和适用范围。`remoteCi` 单列，默认 unverified |

```sh
uv run --no-sync python -B -m scripts.ragflow_batch handoff "$BATCH" "$OWNER"
uv run --no-sync python -B -m scripts.ragflow_batch check "$BATCH"
```

- 初始 `main` 包含全部路径。拆分时同步复制并改名 `work` 项和 `capabilities.main`，如拆成 `execute` 和 `redelivery`。每项分配相关 `sourcePaths`，可以共享，同笔并集必须覆盖第一父差异的全部路径（含改名前后），不得混入其他文件。没有路径差异时允许空数组。按最终派工生成交接。
- 每个 `capabilities.<名称>` 填 `upstream`（来源符号和可验收行为）及 `reviews`。Go 或构建配置变更另填 `syncCost`，写明下次上游修改影响的落点、必要差异和验证范围。每个子能力独立保留模板提示的所有端，按实际消费者增补。单项也要完成对应记录。
- 每个 `reviews.<端>` 填 `state`、`reason`（具体调用链、差异或排除依据）和 `evidence`。新增或修改用 implemented，已有覆盖用 verified-existing，无影响用 not-applicable，用户明确限定范围用 out-of-scope，上游确为占位用 upstream-placeholder。有效能力与占位分别记录。未核实、尚未接通或缺少适用验证时保留 pending、partial 或 blocked 的整笔状态，不能用排除项代替。
- Go、Python、Web 的 implemented 与 verified-existing 另填 `targets`（对应仓库相对文件路径数组，不带仓库前缀）和 `regression`（入口、样例与预期结果）。前者要求同一子能力交接的候选提交至少改动一个对应落点，删除可列旧路径。后者在受验提交树核实列出的文件，不要求产生新提交。共享配置需证明两端实际生效。不得用另一种语言、其他子项或只有测试的提交代替实现。
- 补接前置时在 `work[].requires` 列引入 SHA 和所需行为，交接证据逐项对应本地入口、缺失依赖、修复和分环节验证。在对应栈的 `reviews.<端>.reason` 摘要说明并用 `evidence` 定位。旧批次可沿用现有字段，检查工具无法判定运行可达性。
- 后端提交即使未改上游 Web，也填写 `reviews.web`。本地有 Web 候选提交时用 implemented。改动或验证已有体验时，填 `testedWeb`，证据指向用户任务、适用的设计取舍、浏览器结果和联调读回。无用户影响时说明原因，可引用同一份源码核对记录，无需运行浏览器。
- `evidence` 为批次目录内非空文件的相对路径数组。报告可索引外部 CI、确切运行输入、命令、退出码、原始失败、端点业务结果和读回。多项复用时标明对应段落。凭据不入报告。
- `check` 只读重算 Git 来源，按当前 checkout 的 HEAD 核验受验提交和候选可达性、适用 Web pin、交接和证据文件。新批次还核对已派路径及 accepted 项的子能力集合、分端评审和落点。输出连续游标、缺口、后续已验项和范围限制。新批次 `limits` 按能力列出范围限定、上游占位，以及 Go 或构建配置改动判定 Python 无影响的理由。
- 退出 0 表示记录完整且该批授权范围内无缺口，1 表示有缺口，2 表示输入或证据链不一致（如缺少 Python 评审仍标 accepted）。未派项保留 pending。人工仍需对照完整 diff 确认能力拆分，复核实际接线、语义、测试、授权与部署边界。

## 退役核查

schema 3 的每项子能力都要独立填写。退役对象是本地旧实现，与测试临时资源清理分别验收。

1. 派发前在 `work[].retirement.scope` 写核查范围，`candidates` 按候选名列 `stack`、仓库相对文件 `path`。同一能力的不同端、不同落点分别列名。整文件退出省略 `entry`，共享文件填可唯一定位旧注册或旧分支的精确源码片段，避免泛用词、历史展示名和凭据。端名对应 `reviews`，`web` 查独立 Web 仓，其余查后端仓。
2. `handoff` 为各候选生成 `retirement.<候选名>`，初始值 `pending`。负责人完成后填写下表的处置值，交接证据覆盖每项。执行中发现漏项，在同一子能力补齐派工与交接，保留已有证据。
3. 集成人独立填写 `capabilities.<名称>.retirement` 的 `reason`、`evidence` 和 `items`。每个 `items.<候选名>` 填 `state`、`regression`、`evidence` 及下表字段。三处候选名完全对应，结论与交接一致。无候选时三处映射均为 `{}`，仍需核查范围、无候选依据和证据。

| 处置值 | 必要证据及检查 |
|---|---|
| `removed` | `migration` 说明引用迁移或无引用依据。对应端为 implemented，`targets` 包含旧路径。同能力候选提交相对第一父实际移除旧文件或片段，受验树中已消失 |
| `verified-absent` | `migration` 说明此前已退出或本地从未引入的依据和引用检查。受验树中不存在，不得用它掩盖本项实际删除 |
| `retained` | 按[现行后端合同](../SKILL.md#确定现行后端合同)核实例外。范围内旧调用待迁移时不能选此项。填 `consumer` 说明保留依据，`exitWhen` 说明退出或重评触发条件。受验树仍有该项，报告 `limits` 列出例外。缺证据或迁移未完成时维持整笔缺口 |

例如从共享目录删除一条注册，派工的 `retirement` 可填

```json
{"scope":"核对旧供应商目录、默认值、手动注册和存量引用","candidates":{"legacy-model":{"stack":"python","path":"configs/llm_factories.json","entry":"\"llm_name\": \"legacy-model\""}}}
```

对应交接的 `retirement` 为 `{"legacy-model":"removed"}`，集成人的 `retirement` 可填

```json
{
  "reason": "官方已停服，核对该渠道并保留独立自部署入口",
  "evidence": ["catalog-review.md"],
  "items": {
    "legacy-model": {
      "state": "removed",
      "migration": "默认值已切换，读回无活动绑定，历史记录仍可查看",
      "regression": "发现和手动注册均不能启用旧型号，旧请求不外发，替代型号调用成功",
      "evidence": ["registration.log"]
    }
  }
}
```

工具按受验 Git 对象检查，后端复用较早组合时也查当前 HEAD，Web 以受验 pin 为准。文件和片段检查无法识别换名、格式改写、动态回退或存量引用。人工必须核对官方依据、真实入口和副作用，不能仅凭文字消失或脚本通过判定退役完成。

## 回归评测

工具行为用[隔离 Git 测试](../../../../tests/unit/test_ragflow_batch.py)验证。改动派工或验收规则后，选择相关历史题目盲测，先给原始 SHA 和任务，再对照账本检查漏项。

- `52f985f43` 将 `use_raptor` 改为 `do_raptor`。沿第一父的 `run_document_post_chunking_if_last` 追到 `62f94cd59` 引入的最后分片计数与文档 RAPTOR 分支。本地 `209a95ff7` 已有独立 RAPTOR 任务，却漏接最后分片触发。回归应从分片任务验证开启时仅最后分片触发一次、关闭及取消时不触发，并读回摘要和检索结果。
- `4e0db3053`、`a4f325be2`、`5046626c1` 分别涉及前置接续、已退役兼容入口和提前实现后仍存在的结构差异。
- [59aedad5 后一批](../../../../docs/ragflow-porting/batch-after-59aedad5.md)的 #4、#7、#9 检查撤销与后修判断。[6beae949 后一批](../../../../docs/ragflow-porting/batch-after-6beae949.md)的 #15 检查占位与有效能力拆分、补验前后两个游标。
- 用新一批对照实际 diff 检查 Python 漏评、共写冲突、重复实现及未验证的成功结论。真实执行时再记录派发至交付的耗时、重复门禁和返工，区分工具回放与实际交付改善。
