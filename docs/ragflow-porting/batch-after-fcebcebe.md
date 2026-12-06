# fcebcebe 后二十项本地验收

2026-12-01 按冻结对象的第一父差异处理 `(fcebcebe, 0c92a380]`，覆盖 20 个提交和 275 条逐提交路径。
参考上限为 `519e7d98a5651564d4e35d6648f006cba4baaf4f`。后端基线为 `b79ce221`，Web 基线为
`65ed0812`。实际受验代码组合为后端 `1c07a146` 和 Web `ec8a15caf868c9965e6a9a29c90547fbf7ff9de9`。
逐项 SHA 可从各自的本地主干到达。

## 逐项结果

| 项 | 上游 | Owner | 主干可达提交 | 处置和验证 |
| --- | --- | --- | --- | --- |
| 1 | `28462166` | G | `d49ac8f9`、`5deaf57b` | Markdown 进入 `utility.GetFileType` 和 `parser.GetParser`，由 `GoMarkdownParse` 输出 AST。CLI 验证了标题、粗体、表格、空输入和配置失败。 |
| 2 | `cafd8a11` | P | `d22f0de2` | 共享 Go 发现目录扩到 3,266 条，保留原有 1,914 个别名解析归属。Python 仍加载 `configs/llm_factories.json`。真实发现、CLI 和 SQL 已读回。 |
| 3 | `0480dee8` | M | `077b7e11` | 驱动返回 `[]ListModelResponse`，`ListSupportedModels` 每个模型只追加一行。服务保留请求 `context.Context`，用于已验证的远端取消、超时和 SQL 请求范围。 |
| 4 | `53d4d9b3` | R | `7a7b03fc` | SDK 附件下载走 `file_api.download_attachment`。当前租户的缺对象、空对象和他租户同名对象返回 404，存储故障返回 503，正常响应保持字节和 MIME。 |
| 5 | `e3cb86d5` | G | `d862b333`、`5deaf57b` | HTML 和 HTM 经 `GetParser` 进入 `OfficialHTMLParse`，验证实体、节点顺序及空文档。六类 Office 共用工厂并默认原生；冻结 PDF 占位明确返回不支持。 |
| 6 | `417f805b` | G | `dc47255d` | 单命令和交互入口共用 `filesystem_command.go` 分发。真实 CLI 验证 API 模式的列表、检索和文件读取，管理模式拒绝后零请求。 |
| 7 | `fa6d2960` | W | `bbf8d30c` | Explore 聊天和 Agent 历史 Markdown 的实际行高为 1.8。Box OAuth 配置标签覆盖中英文。 |
| 8 | `f6a2075a` | D | `0d1a640a` | `connector_service.py` 和 `core/svr/sync_data_source.py` 已按 KB、连接器和 external ID 约束写入、fingerprint 和删除，保留同范围旧 ID。真实 MinIO 和两个知识库验独立 PostgreSQL、对象及 Milvus 读回。 |
| 9 | `ba93ac3b` | W | `905fc856`、`ec8a15ca` | Explore 和 Studio 的高级配置采用折叠区域，保留保存与重开回显。Agent、Begin 和检索节点用真实键盘交互检查，Explore 补齐知识库翻译域。 |
| 10 | `47495c1f` | P | `9e78ea7a` | 实例级 `PUT .../models` 在一个事务中替换能力，保留模型 ID、状态与元数据。默认模型和推理按新能力生效，失败不写入。相同凭证可用于不同实例。 |
| 11 | `7d94b081` | W | `8dba4c67` | 模型编辑发送选中连接的模型名称与完整能力集合。真实浏览器携带签名凭据发出 PUT，独立 SQL 证实本行变更及同名其他实例不变，并回读默认模型。 |
| 12 | `e7c06874` | H | `d15958a5` | 引入 Graph、Pregel、通道、checkpoint、interrupt 和预建节点。真实 JetStream 验证租户键、保存、历史、恢复和释放。 |
| 13 | `efdd58df` | M | `339a1596` | Go 注册模型按名称或 ID 读取同一份维度与元数据，写入和推理验证实参。隔离 SQL 证实实际请求维度及已有模型 ID。 |
| 14 | `8e235b7b` | R | `d248d701`、`a70eefb8` | 显式 legacy 返回累计 SSE 和思考标签。默认 SSE 保留增量与权威终帧修订，避免重复正文。实际 Web reducer、管理 CLI 和独立 SQL 验证可见输出与历史。 |
| 15 | `ee1c5034` | R | `2abae10c` | 沙箱连接检测运行受控 Python `main()` 的算术、JSON 和数学检查，并验证失败情况下释放实例。 |
| 16 | `956357b9` | H | `225402ec`、`b88a1819` | 接入 Agent 核心、工具与 workflow，更新 checkpoint 并移除两份旧图可视化文件。Harness 入口验 Pregel 暂停和恢复。组合修复保证并行 join 返回已接受的取消，完成后的取消报告已结束。 |
| 17 | `a6f71e0e` | D | `5831a7ce` | 统一 `docker/launch_backend_service.sh` 开发入口，现有独立 admin 与 data-sync 脚本在冻结终态已退役。实起 API、worker、admin、sync 并检查服务选择、重试及退出回收。 |
| 18 | `5a817762` | D | `60c56757` | CHN-X25 收窄配置写入，顶层 status 由启停端点控制。保留需配置就绪才能启用的整数默认 0，迁移兼容、活动筛选、权限和失败读回通过。 |
| 19 | `3d7b45bb` | M | `f3397d00` | Go 默认模型允许传注册 ID，使用 model→instance→provider 及租户归属、可用性与能力校验。按实际 Go PostgreSQL schema 独立读回成功和拒绝路径。 |
| 20 | `0c92a380` | M | `fb0a80c1` | CLI `user_parser.go` 解析多模型 embedding 维度，逐模型复位且移除重复 ADD 定义。真实 CLI 请求与 SQL 写入已核对。 |

## 组合验证

- Go 通过改动文件 gofmt、锁文件校验、全部内部包 build/vet 和三个命令独立构建。通过 341 个 CLI、解析和 utility race 事件、25 个真实 CLI 用例、六种原生 Office 样本，以及 13 项模型目录、SQL、HTTP 和 CLI 检查。实际 JetStream 检查了租户隔离、历史回读、Pregel 恢复、取消和资源释放。
- Harness 并行取消在组合 race 中复现，修复后定向用例重复 100 轮通过。最终 Harness race 有 1,224 个通过事件，保留 11 项上游独立包测试中的固定跳过。实际 Harness 入口跑通一个 Pregel 暂停恢复周期，多周期、并发 checkpoint 和被跳过的 inline DAG/reducer 路径缺少完整运行证据。Go 的可复用报告按组合源码和依赖图核对。G/H 的 go.mod 和 go.sum 并入 Markdown 与 JetStream 所需版本，基线安全版本保留。
- Python 改动文件 Ruff、异步 DB 门禁和开发脚本语法检查通过。组合通过 223 项定向单测、46 项附件/聊天/沙箱集成和 5 项 Provider/连接器/Channel 真实入口回归。隔离 PostgreSQL、MinIO、Milvus 和 Valkey 的退出与清理读回留存。
- Web 精确 pin 从 `fcfae533` 移到 `ec8a15ca`，包含旧 pin 到 Web 基线的 57 笔及本批 4 笔。核对了实际 API 源码、依赖锁和后端配对，保存全提交和路径清单。通过 34 项固定 Web 消费者集成、352 项 API 单测、98 项定向 Vitest、Web build 和受影响页面的 Chrome 交互。原有 `src/types/api.ts` 体积超限 1 行及同样出现在后端基线的定向 mypy POST 类型错误已留存。

## 游标和限制

本批范围内的本地连续验收末项与派发末项均为 `0c92a38055b8256cb0bc56544c4d442fe9b8067f`。
旧 Go 专项对象 `5097f289`、`bff6b85e` 均非本批 main 的祖先，其全树验收状态另记。本批
Go SQL 针对当前 Go schema，外部模型和供应商响应使用受控或回环服务。

本地逐项记录、原始失败和退出、Web 差异、组合输入证明及资源清理存放于
`~/.local/state/multirag/validation/20261201-batch-after-fcebcebe/`。未 push、未部署，远程
`ci-required` 待运行。后续运行远程 consumer 前需先让其检出该 Web SHA。
