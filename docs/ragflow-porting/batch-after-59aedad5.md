# 59aedad5 后二十项本地验收

2026-12-01 依冻结 Git 对象核对从 `59aedad5` 之后到 `b3ac03b9` 的 20 个第一父差异。
冻结上限为 `519e7d98a5651564d4e35d6648f006cba4baaf4f`。逐提交路径共 272 条。

## 首轮交付

受验后端为 `447b2fe19f54ed7d3ae66007d12355796ed239da`，受验 Web 和消费者 pin 为 `caabdf12c15f1172f240298c99f11ae75cadbc6b`。

本地连续验收到第 16 项 `2290bb0023f45d755d5475aa9380a2116e518733`。已派末项为
`b3ac03b96cdfd13e5c8c8ff209d513661aaabd54`。第 17 项部分接收。
第 18、19、20 项已单项验收。交付限本地主干，远程 `ci-required` 待运行。

## 逐项结果

| 项 | 冻结上游提交 | Owner | 本地主干可达位置 | 处置 |
| --- | --- | --- | --- | --- |
| 1 | `3d8bc76e2760c02e87fb4396dfe9f12b6f283890` | G | `2d03cfc4`, `26e3b55a` | Go 共用密码与私钥入口。注册、管理端和恢复采用 Python 可读的 bcrypt，保留严格密文校验。隔离 SQL 和实际 Go 登录、注册、改密及恢复通过。 |
| 2 | `1235da7093122e6ac1fe493541385e6dd55eafa5` | O | `1781af9a`, `23c11b83`, `2971f002`, Web `6590c546` | 云端切到异步 Job。实测配置优先级、multipart、轮询间隔和状态、JSONL 下载及取消。完整自托管同步地址沿用原合同。 |
| 3 | `62698725ca09e0ca5cc3995e8b17112c2761dbb1` | O | `1781af9a`, `2971f002` | 图片字节和文件复用云端 Job。受控 HTTP 回归覆盖图片类型、空结果、失败与过期。提前纳入 017adf841 的 PP-OCRv6 与图片结构修复，以及 b53b5bf12 的目录补充。 |
| 4 | `d2a18d5c46bc2918070bf25e1eee0b7d662585d3` | P | 证据记录 | 初版改变整文解析语义，随后被 #7 逐字节撤回。保留冻结差异和父对象证据。 |
| 5 | `b73263654645377c0de53646ad23d52bfece4b38` | D | `cf5a6a00` | aiohttp 声明下限提高到 3.14.1。uv 只更新根包的声明元数据，锁仍解析到 3.14.4。 |
| 6 | `1e4796da9d01ffb672824b7bd4f9a39a6de7f005` | D | `26948347` | 统一 Chat Completions 文档补上受验 curl、现代增量 SSE 和 legacy 累积 SSE。逐帧核对了思考标记、终帧与持久化。 |
| 7 | `17e3aad7aea27673afcd57976c201f09e9261190` | P | 证据记录 | 任务服务的 Git blob 与 #4 第一父完全一致，主线直接接收 #9 的最终分页条件。 |
| 8 | `6865039a227eb8c823cb4a269412e0211dac1596` | G | `5a9254cd`, `635d00d7`, `a728d15c` | 四个独立入口构建。实际测试参数优先级、显式超管、API 与 ingestor 心跳、SIGTERM 回收及私有配置传递。 |
| 9 | `fe46244d30c569ef16ac7a0f913571b97f4a97a3` | P | `12224bcd`, `2b1ae414` | 保留 one、知识图谱与 TOC 的整文行为。真实 worker 将 5 页拆成 3 个任务，原页码、预览与索引独立读回。解析进度到达阶段上限后仍可写入。采用必要的 MinerU 页段修补。 |
| 10 | `5de00bdf500bdc32918e7a938bfa95852ef18e65` | W | Web `111d7508` | 现役 MCP 批量导入双击只发一次。请求拒绝保留草稿，回车可重试。明暗主题浏览器均通过。 |
| 11 | `b48f03d0f5475633a88a50ef00ee8a6b0c33fe06` | G | `d4360e36` | Go Channel DAO 对接 Python 实际表。隔离 PostgreSQL 读回覆盖租户、默认停用、顺序、JSONB 和受管凭据。后续 Go HTTP 接口 4e0db305 单独留待对应提交。 |
| 12 | `02ccd352410a42c9d4278c80ca78d266faf54dde` | D | 证据记录 | 沿用 uv 对 unclecode-litellm 的排除。验证 LiteLLM 正版 wheel 和安装文件哈希，Crawl4AI 实启 Chromium 并通过 LiteLLM 访问 loopback。 |
| 13 | `0aaba0033f708b50d130b62b5745b9e1d0a13c60` | D | `26948347` | 文档记录现役 Chat、Agent、release 参数和 SSE 默认，旧别名实测 404。 |
| 14 | `fd196f694ecceef8d527d2fa25b1797e42896f52` | G | `ff5dc3f6` | FishAudio 跳过全空记录、ID 回退和有效空列表与畸形响应分开处理。受控 provider 走真实发现 HTTP。 |
| 15 | `9bd53ce67571c42a4569a4caa13c49edc82ead4b` | P, G | 证据记录 | Go 与 Python 详情返回 DSL、document_id 和 parser_id，列表保留原投影。独立 SQL 对照了历史 null、已存脱敏、跨租户及跨数据集拒绝。实际 Web Inspector 读详情。 |
| 16 | `2290bb0023f45d755d5475aa9380a2116e518733` | P | `12224bcd`, `2b1ae414` | MinerU 表格启用时保留 HTML 及独立表格块，关闭时清洗表格正文并保留普通文本、公式和代码。 |
| 17 | `e45659868a1322b1631d9ece38dbff43021b8d3e` | A, T, W | `578ce1ba`, `879ae0f9`, `00e960d9`, `dde30371`, `447b2fe1`, Web `caabdf12` | Go Canvas DSL、条件图、Eino 中断恢复、Redis checkpoint、启动和现役 Web 编辑器已接入。对齐差异与局部机制分别保留，连续游标止于 #16。 |
| 18 | `78b4906f7af27a43336995dac4a4238cc787c176` | P | 证据记录 | Embedding 上限为 100 时，95 保持原样，96 和 101 截到 95。已有 SQL 与模型 HTTP 回归。 |
| 19 | `486b28c409963ea2d9e7f54e359b6e655132601d` | W | 证据记录 | Telegram 随部署 manifest 注册后显示，单独移除注册后不可选，Discord 与飞书保持可选。浏览器、实际清单 HTTP 和 SQL 令牌加密均验证。 |
| 20 | `b3ac03b96cdfd13e5c8c8ff209d513661aaabd54` | O | `2971f002`, Web `6590c546` | 云端默认地址由目录和后端解析明确提供，表单允许留空或显式填写，保留已存自定义 jobs URL 与 PaddleOCR_Local 身份。 |

## 组合验证

- **PDF 和 PaddleOCR。** 233 项定向 Python 单测、17 项 OCR HTTP/SQL、2 项真实 PDF worker 与任务调度回归通过。P/O 独立组合另有 149 项定向回归。
- **Go。** Go 1.26.2 的 build、vet、CMake 原生 analyzer、四入口构建和实际启动、Channel DAO 均通过。Canvas race 有 908 条通过事件，E2B 凭据相关用例跳过两项。OCR/FishAudio 有 179 条通过事件。实际 HTTP、Redis 和 PostgreSQL 通过 8 个顶层用例与 4 个子用例。
- **Canvas 和 Web 消费。** Python DSL 桥接与会话测试 116 项通过。固定 Web 构建、Agent 类型和定向 lint 通过。四项真实后端消费者覆盖 OCR 表单、Agent 补全、草稿恢复和鉴权历史。浏览器验证旧图导入、编辑、保存、重开、导出，以及等待表单恢复时保留 `0` 和 `false`。
- **基线诊断。** Web 文件体积检查仍报 `src/types/api.ts` 超出一行。Web `test:ci` 的 source Node 1136 项通过，Vitest 1883 项通过，韩语目录实际 54 与元数据 49 的差异使后续 lane 未运行。Python 在两种解释器上的依赖元数据诊断与各自基线一致。
- **原始退出。** 环境准备、错误的 Go 工具路径、首次 Go 集成调用漏传构建标签、Web 测试 lane 与历史用例登记路径的原始结果均保留。相关补跑已经核对实际收集与业务结果。

## 首轮第 17 项剩余差异

逐路径登记 A 146、T 66、W 19。冻结范围中 18 个删除路径有 9 个在本轮清退、9 个在基线已缺席。A 有 14 条涉及开放能力，28 条尚缺独立对齐证据。完整逐路径列表、测试和脚本对应关系见外部收据。

- 旧 Iteration DSL 可归一化。使用最小 DSL 调用活动 Go Runner，编译阶段返回业务码 501，未创建 SSE、Redis 运行记录、租约或 checkpoint。分组调度与子图语义见后修 `3f805a64`。同项仍保留嵌套控制与并发中断差异。
- Go 非原生 completion、rerun 等冻结目标中的占位入口保留缺失或明确错误的结果。Go 模型工具调用、视觉、模型参数、记忆写入、产物持久下载和部分组件未形成完整对齐证据。
- T 的实际 PostgreSQL 只读事务、本地受控检索、TTS 缓存、MCP Streamable HTTP 和沙箱回收有单独证据。Canvas 需要经配置且就绪的隔离沙箱，真实 gVisor、SSH、Aliyun、E2B 与外部供应商待验。

## 证据与清理

逐提交来源、实际命令和原始退出、仓库保护和资源读回位于
`~/.local/state/multirag/validation/20261201-batch-after-59aedad5/delivery-complete.json`。
隔离服务、登记的候选 Git 引用与工作树均经精确清理并读回，另有基线其他工作树、分支与上游 WIP 哈希对照。

## 第 17 项补修与连续验收

本轮补修按同一个编号接收。冻结目标为 `e45659868a1322b1631d9ece38dbff43021b8d3e`。
末项 `b3ac03b96cdfd13e5c8c8ff209d513661aaabd54` 现已连续验收，也是本批已派末项。
受验后端为 `9f710de171d8379d0bd7b563de2c971e98229a1a`，受验 Web 与消费者 pin 为 `39b5aa516248b5f3d1a7b45ec090f21398353033`。
上面的首轮结果和游标作为历史保留。

- `8bfdda57`、`638f75d0`、`9f710de1` 覆盖普通 DAG 分支并行与单次汇合、Agent 引用补全和组件输出、Go 新 run 别名与版本鉴权，以及 Loop 内 `UserFillUp` 的嵌套中断。两次暂停各发独立中断 ID，重建服务和 Redis 客户端后使用原 DSL 和累积状态恢复。跨用户、跨 Canvas 和已消费的中断 ID 受拒。真实 Go 二进制还验证取消清除 checkpoint 及拒绝续跑。
- `2c422172` 验证并修复 E2B、SSH 和 Aliyun。使用回环 SDK 或实际 SSH 传输覆盖实例、命令结果、产物及清理。Aliyun 已验证签名控制面，冻结目标未实现可用的认证执行数据面。
- Web `39b5aa51` 对 Canvas、版本历史、Dataflow 与 MCP 的现役导出应用共享 JSON 排序，补全 Dataflow 和 Agent 分享的 SSE 兼容。后端 `62dc0d22` 固定该 Web 提交。
- 逐条核对 231 条第一父路径（A 146、T 66、W 19），另在最终组合读回 18 条删除和 1 条改名。A 的 42 条首轮待定路径均有补修、现役覆盖或冻结边界的证据。生产 Web 继续消费 Python 的 session 合同，Go 独立 run 入口使用已绑定租户的 run 和 interrupt。

### 组合证据

- Go 1.26.2 原生 CMake、`go build`、`go vet`、变更文件 gofmt、四个独立入口和实际启动均通过。race 有 979 条通过事件，两个 E2B 真实凭据用例及四个要求固定 5432 的历史 SQL 用例跳过。隔离 PostgreSQL、Redis 和 HTTP 测试通过 9 个顶层用例和 4 个子用例。独立签名 JWT 用例验证版本选择、越权拒绝和 Redis 读回。
- Python DSL 桥接与会话 116 项通过，3 项实际 Web/后端消费者通过。Web 构建、Agent 类型、API、SSE 和导出定向检查通过。Chrome 明暗两种主题下验证导出和 legacy 流式响应。Python 和 Web 证据复用经过源文件、锁和 pin 的有效输入核对。
- Go router 首测因旧测试把合法 `version` 别名送进了无 DAO 的夹具而失败。修复后跑过合法指定版本、非法混用、重复键和租户隔离。完整 Web `test:ci` 仍因既有韩语 common 目录 54 对 49 的断言失败，文件体积门禁仍报 `src/types/api.ts` 超一行。保留各次原始退出。

### 后续提交与运行边界

- 普通 DAG 和 Loop 内恢复已有实测。按输入逐项展开的 Iteration/Parallel 子图归 `3f805a64`。
- 真正的 provider 视觉、工具协议、Canvas 记忆落地、PDF 字体注册、Agent 产物汇集与授权托管、混合检索、MCP legacy SSE 调用、Go completion/rerun 的首次可用提交均登记在机器索引。真实供应商、Linux/gVisor 和远程 `ci-required` 待验证。
- 本地受验 SHA、验收路径、原始命令、后修索引与资源清理记录见批次的 `handoffs/I-17-followup.json`。历史机读回执保存在 `delivery-partial-original.json`。本轮仅本地提交。
