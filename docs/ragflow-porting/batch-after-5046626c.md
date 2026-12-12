# 5046626c 后二十项本地集成

本批排除 `5046626c1796ae832b391a2cfd09d716d349b040`，按第一父链核验 20 项、224 条路径变动。按 `519e7d98a5651564d4e35d6648f006cba4baaf4f` 冻结后修范围。32 条子项均已交付。已派末项与连续本地验收均到 `e9cdd09b67b0707735c92a84d60056c4483b9879`。下一项 `e615e4faab8a03a8744f9370bd1596b36375376a` 未派。

受验后端 `baff19296cf7415ab0166ad0650ce3aefc40ee54`，Web 与消费者 pin `a91ec44d863c716866e5ecef1846a219b45d4986`。两仓保留 33 个后端、12 个 Web 候选的原始祖先。Web 同时保留外部提交 `dfbc8407`、`8be99e01` 和语言切换日期修正 `4c981113`。受验后仅追加本账本与 [PROGRESS](PROGRESS.md)。远程 `ci-required` 待运行。

## 逐项范围

各行均为本地定向验收。运行列给出批次外部证据中可查的命令 ID 前缀，完整索引在 `20261212-batch-after-5046626c/evidence/I/matrix.json` 与同目录 `verify-acceptance-5008ec8184/runs.json`。

| # | 上游与路径数 | 线 | 能力 | Go | 生产 Python | Web | 主要运行 |
|---:|---|---|---|---|---|---|---|
| 1 | `d89e29fba` · 1 | B | RETRIEVE、SEARCH 与文件检索 | 检索说明、命令和反例对应 internal/cli 与 contextengine，核 DOC_IDS 空列表、过滤和文件模式。 | 现役 dataset_search_service 和 metadata_utils 消费这些查询条件，未改对外格式。 | 仅 CLI 语法与开发说明，Web 不执行命令行。 | `0e3eb6cc`、`c57d65df`、`d9fdb98e` |
| 2 | `49714865c` · 9 | B | 统一 CLI 和发行资产 | 二进制、安装脚本、版本和用法、CI、发布取 multirag-cli。诊断走 stderr。Linux 发现 PCRE2，发行单独选静态库。 | Python 包名和 admin 客户端是独立入口，未重命名。 | 安装包与 Workflow 由 CLI 消费，Web 无对应入口。 | `0e3eb6cc`、`c57d65df` |
| 3 | `4f02ba4cf` · 6 | G/M | 用户与管理端模型目录 | ListAllModels、ShowModel、provider 详情分路，EncodeToBase64 与 DecodeFromBase64 覆盖用户路径。2667995b2 的真实目录替代企业占位。 | api/model_catalog.py 与 static_model_catalog.py 从 all_models.json 提供鉴权目录，区分已注册模型、别名与 provider。 | 模型设置目录支持分页、别名详情、带斜线名称、键盘返回、空态及失败重试。联合验证新 CLI 到两种 HTTP 身份。 | `0e3eb6cc`、`c57d65df`、`7b0f5f56` |
| 4 | `706e0d2d0` · 146 | H/A | 工具贡献与图执行 | 146 路径核对。ToolContributor 明确绑定工具及直接返回，清除 BindToConfig。按 8db68e3ee 统一由 Pregel 处理中断、并行和循环。 | 生产 Canvas 现有工具绑定、失败、取消与续跑另核，#12 处理选择分支。Go 构造器没有新的 Python 协议。 | 无新增公开 DSL、配置或页面。表单续跑见 #12。 | `0e3eb6cc`、`54780c43`、`cb0ccfb7` |
| 5 | `b4a8a90c7` · 2 | R | RAPTOR 小样本聚类 | Go 提交任务，目标未移植 Go GMM。 | core/raptor.py 修复候选边界与小样本拟合。核 62f94cd59 收敛保护、8a19c6aa5 对角协方差、整树、检查点和 worker。 | 聚类内部选择变化，配置和层次返回格式沿用现状。 | `5b880bba`、`d9fdb98e` |
| 6 | `017adf841` · 3 | O | 混合 OCR 结果与本地回退 | readPaddleJSONL 优先非空布局，逐行文本去空。沿用本仓 OCRFile 与 OCRURL 分开的既有接口。 | Paddle Job 和同步路径合并布局、OCR 文字与坐标。采用 86c25068f 的短文本保留，延迟初始化本地 OCR。 | 现有模型与文档解析设置可消费，未引入用户可选的新算法。外部 HTTP 受控。 | `0e3eb6cc`、`7dd3017e`、`37d62f88` |
| 7 | `919f59606` · 3 | B | 入口、打包与安装 | cmd/multirag-cli.go、build.sh、安装器和所有编译调用方同时迁移。Darwin arm64 原生，其他五目标核 CGO 依赖、命名和校验夹具。 | 只改 Go 入口及构建引用，生产 Python 无同名编译入口。 | 无产品界面变动。 | `0e3eb6cc`、`c57d65df` |
| 8 | `6a8281721` · 34 | W/I | 本地化与授权列表 | 34 路径均在 Web。 | 复用成员、可见性和归属接口。Agent 指定 owner 时返回授权行，知识库逐页收集，记忆按租户查询。 | 从已授权结果按 tenant_id 精确过滤后计数、分页。覆盖语言切换、列表日期、搜索与引用、元数据、版本和韩语预览。其余 13 个语言未开放。 | `0c1bfbb3`、`8b809f55`、`820fe4be` |
| 9 | `398f488b1` · 2 | V/M | Google Cloud 区域与凭据 | 上游只改 Python 模型，本项没有 Go 供应商变更。 | GoogleChat 和 GoogleCV 处理 eu、us 多区域、单区域和默认值。实例更新按原凭据封装合并，拒绝无权限与无效载荷。 | 创建和编辑复用区域控件，验证只改区域和轮换凭据后的 SDK 实际目的地及失败零写入。云端响应受控。 | `7d3d1ee2`、`9b490827`、`621b104b` |
| 10 | `8d4f4a093` · 2 | P/F | Dataflow 调试与终态 | 目标为 Web 执行反馈，不提前接入后续 Go 调试引擎。 | 新建、预览、终帧及解析失败在生产 Agent 接口和 worker 上联验。区分空输出与真正失败。 | 沿用真实 Parser 默认，经 agents/chat/completions 发起。处理 JSON、SSE、双 data、DONE、缺终帧、取消、重试和清理。 | `677c4c41`、`2c4098aa`、`0571eb30` |
| 11 | `d5d9d19fb` · 1 | C | 渠道重绑 | 目标仅改 Python。后续 c7b1b3a4d 才引入 Go GetOrCreateForChannel。 | 现有绑定与代次隔离会话。复核同绑定重启、A→B→A、不同发送者与租户、迟到和并发事件。 | 设置页以真实权限校验目标，拒绝后重试并重开读回。外部消息与模型受控，关闭期异常另列。 | `dadaabb2`、`7d3d1ee2`、`d9fdb98e` |
| 12 | `a9eca9de8` · 1 | A | Switch 与 UserFillUp | 目标在生产 Canvas，Go Pregel 另按 #4 验证。 | 选中路径先排除失效 ID，保留有效分支顺序和待答状态。覆盖全失效、多表单、暂停与恢复。 | Explore 现有表单提交后重开，核继续执行和数据库历史。Message 空格归 a11311678。 | `cb0ccfb7`、`3a9d8778`、`671ad250` |
| 13 | `ba4021a9d` · 2 | P/F/I/D/G | 操作日志与调试边界 | ingestionLogMap 投影空值与历史定义，核列表、详情、越权和 SQL 无写入。冻结点 RerunAgent 是占位，e83c1963d 明撤中间重跑。 | 遵循后修 Go 的定义存储合同补强生产 Python。只记录定义和路径标识，授权读取 REST 与旧 KB 接口，保留在途执行，退出重跑调用及独占清理。 | 知识库查看历史定义，调试页读进度和终态。区分空定义、拒绝与错误恢复，不提供已撤回的编辑重跑。 | `0e3eb6cc`、`2c4098aa`、`677c4c41` |
| 14 | `5928b8b9a` · 1 | D | 可空任务进度 | 本项只改 Python 进度聚合。 | DocumentService._sync_progress 原有空值保护，独立核进度、空消息及终态。 | 文档进度仍用既有状态和文本，无新增字段与操作。 | `24bf22f5`、`d9fdb98e` |
| 15 | `0c19190da` · 2 | T | MCP 文档元数据分页 | Go 出站工具不是此 Python 入站协议消费者。 | 每页 30 条，短页终止，完整扫描后按凭据与知识库隔离缓存。采用 69fd509ce、041a9e3b4 的完整发布与独立 32 项上限。 | Web 走检索 REST 和流式引用，未调用该入站 MCP 工具。 | `5f2b17d5`、`7dd3017e`、`d9fdb98e` |
| 16 | `14565b289` · 2 | R | DOCX 标题级别 | Go 任务元数据不执行 Python 标题分级。 | docx_question_level 兼容无数字、连写和多位层级，真实 DOCX 和下游法规解析同步核对。 | 标题样式推断留在解析器，未改设置与展示格式。 | `5b880bba`、`d9fdb98e` |
| 17 | `39b194453` · 1 | D | 跨库元数据完整扫描 | 目标为 Python 元数据服务。 | DocMetadataService 按实际归属分组，SQL、ES、OpenSearch、Infinity 全量读回，核大页、顺序反转、拒绝、错误传播和清理。 | 真实 knowledge-metadata.ts 消费 flattened 接口，授权范围先于聚合，原合同可表达结果。 | `24bf22f5`、`d9fdb98e` |
| 18 | `1b2da645c` · 3 | R | Markdown 表格去重 | GoMarkdownParse 输出 AST，未进入这两条生产路径。 | naive 与 Flow 按原顺序处理表格，保持围栏、图片与类型，验证分块上下文和 worker。 | 表格去重不改现有文档与调试展示合同。 | `5b880bba`、`0571eb30`、`2c4098aa` |
| 19 | `6046bc6a8` · 1 | D | 目录关联知识库 | collectLinkFiles 的父链、自指、空目录、循环、异属和重复叶子在临时 PostgreSQL 用额外测试验证，未改生产文件。 | 文件接口先展开已授权文件叶子并去重，核空目录、自指、混合、越权、替换及失败副作用。 | 当前独立 Web 无普通文件关联操作，现役文件与技能上传入口未调用这项写操作。 | `38e88e96`、`7dd3017e`、`d9fdb98e` |
| 20 | `e9cdd09b6` · 2 | A/I/P | 多轮会话引用 | 上游只改生产 Python 会话读写，未改变 Go 契约。 | 保留每轮引用，映射键及列表显式 citation_id 优先，工具消息不占位。source=agent 在计数和分页前生效，详情和删除校验来源及画布。 | 使用含 AI Elements 的真实 Explore 历史入口，重开两轮相同引用号定位不同片段，复核刷新、失败重试与独立 SQL。非数字旧键透传，界面仅解析数字标记。 | `cb0ccfb7`、`3a9d8778`、`dc03350b` |

## 跨端合同和后修

- **#1、#2、#7 → #3**。先统一文件、命令与发行，再以 `cmd/multirag-cli.go` 构建。真实 `TestAdminIngestionCLIExecutable` 连管理员 HTTP 跑 55 条命令。原企业占位按 `2667995b257691c6e33ca2f84c06c2de19cbf18f` 补成真实静态目录。其余 22 个企业拒绝项仍按拒绝验证。保留本地 manager 的模型切片、总数和 error 三返回值，详情路径接收含斜线的名称。新 CLI 以普通用户和管理员两种身份请求生产 Python，各读回 3740 项、别名及 NVIDIA 的斜线模型。目录从 0 分页，provider 和已装实例从 1 分页。生产 HTTP 保留真实状态码及业务码。未推断模型在线可用。
- **#4、#12**。工具说明传给 `BuildModelWrapperChain` 第四参和 `NewReActGraph` 第三参，按次传递工具，移除旧注入。按 `8db68e3eecbb7c7c7aebecc54b60f4370d29ca87` 移除 inline，原 `inlineShouldInterruptAfter` 由 `GetInterruptsAfter → init_pregel → Engine.shouldInterruptAfter` 接管。验证 `TestBeforeAfterAndNextRouting` 两次恢复，`TestWrongCheckpointDoesNotRestart` 和 `TestInterruptAfterDoesNotMaskFailure` 保持节点错误、检查点写错误和取消可见。覆盖并行多次暂停、子图、循环及重复执行保护。未证明崩溃时外部副作用恰好一次。
- **#5、#6、#9**。RAPTOR 只前移 `62f94cd59b505b56df724faba4d4a2a8ce79679a` 的收敛保护与相关数值稳定措施。OCR 文件与 URL 按现有两个接口返回 OCRResponse，汇入同一 JSONL 读取。短文本参照 `86c25068fa37714683b7f28297c1eadaaf2137a3`。Google Cloud 在原连接表单复用区域输入，编辑时 V 的凭据处理先于 M 的服务更新，旧连接只改区域与换密钥后都验证 SDK 实取值。拒绝后独立读库不变。
- **#8、#20**。按真实授权集筛选后分页。韩语为预览，29 个域内 2701 个韩语键和 5955 个英文回退，保留用户内容。A 的 `76bc6dc5` 先给服务增加 source，P 的 `c480901f` 再在列表调用中限定 agent。混合来源校验总数、翻页和单条授权。实际 Explore 重开两轮编号都为 7 的引用，详情分别对应 Alpha、Beta。保留非数字历史键，Web 现有标记按数字解析。
- **#10、#13、#18**。上游 `e9cdd09b:internal/handler/agent.go:1005` 的 RerunAgent 仅做认证和参数校验。鉴权后修 `8fb692f10aff4db932124272c9dd2a99d39499ef`，后续 `3c0f8fc19`、`8546eb62b` 扩展 Go 运行和调试，`60fcf20c8` 接通中间重跑，`e83c1963dec7eb67f53b8561ec4b10b8068e67ad` 明确撤回。P 的 `e0800596` 先移除旧调用，D 的 `58525596` 后删独占清理。两条重跑地址 404，无活动调用，未引入后续 Go 写入引擎。
- **日志边界**。上述 e83c1963d 的 Go 按 `BuildDebugResultDSL` 区分持久定义和调试输出。其 Python 只删 API，仍有五处 `str(pipeline)` 与服务 `_remove_embedding_vectors`。生产 Python 仅写定义、path、task_id 并投影历史是本地补强。Go 和 Python 均核真实授权列表、详情、空值、拒绝和历史 SQL 无改写，含生产旧 KB 入口。旧库原始值未迁移。普通 END 不返回业务输出，真实调试以短期授权日志读回，任务提交先于 END。取消、运行失败、重试成功分别读回 -1、-1、1。Markdown JSON 和文本均保留顺序、单表、围栏内容和完整返回值。
- **#15、#17、#19**。采用 `69fd509cee3f266d39ccb6579cc56f23ff552bd3` 和 `041a9e3b40530479dcfb6c8d2efd022248872904` 的完整发布与独立文档缓存限制。分页按 ID 排序，不保证并发增删的跨页一致快照。SQL 的 100001 行排除一个错属行，验证多库异主与反序。目录关联按授权展开，Go 用隔离 PG 和仅新增测试的 overlay 复核五组叶子选择，Python 用真实接口、映射、对象与队列读回。

## 受验范围与剩余问题

- Go 1.26.4 的内部 build、vet、四入口、Harness race 和真实 JetStream 通过。31 包、1099 顶层测试，含子测试 1301 条 PASS，无跳过。Darwin arm64 原生发行和 DOCX 已测。其余五目标只核 CGO 依赖、命名、校验和与受控安装，Linux 链接失败分支受控。文本夹具不可发布。没有其他平台原生运行、推送、发布或部署。
- Python lint、类型和依赖门禁通过，定向单测 2015 项。服务分组 flows 99、agent 107、identity 27、files 44、metadata 14，另有工作器、浏览器和本地 OCR 专项，MCP 兼容矩阵 22 项。使用私有 PostgreSQL、Redis、MinIO、Elasticsearch、OpenSearch 和 Infinity。Milvus 路径验证 SQL 元数据，未写共享向量库。OceanBase、SeekDB、VastBase 只核受控返回形状。模型、外部渠道、云端 OCR 和供应商响应受控。未覆盖全量 core 分片或生产。
- Web 按已提交锁离线安装，Node 24.22.3，npm 11.9.0。类型生成、i18n、体积、lint、typed 和 strict 通过。8 项文件体积既有阈值未放宽。`test:ci` 通过 1218 项源测试、2442 项 Vitest、95 项桌面测试和 50 项工具测试。联调用隔离 API 或同 SHA 的 Vite。另按 CI 默认地址构建，验证分包、CSS、预算和生产浏览器，覆盖键盘、中英明暗、390px、异常恢复。HTTP 夹具与真实后端测试分列。
- 旧 pin 组合、外层 EOF 退出 2 和早期失败日志均未计通过。复跑短路径完整七文件、区分普通与调试、补齐旧连接试具，默认构建解决浏览器夹具拒绝联调地址。按固定脚本、原始退出、JUnit 和独立清理读回判断。
- `a11311678099e20f687f01c3b2f7f2882cdf40b9` 的 Message 引用前空格修正尚未纳入。已复现模板输出 `ConfirmedA42`。另有渠道 HTTP 流关闭的 GeneratorExit、AnyIO 取消域和循环关闭异常，单线还记录 LiteLLM 析构告警。重绑和历史隔离本身验证通过，关闭异常未解决。
