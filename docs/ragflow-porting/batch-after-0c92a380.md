# 0c92a380 后二十项本地验收

2026-12-01 依冻结 Git 对象的第一父差异处理 `(0c92a380, 59aedad5]`，覆盖 20 个提交和 48 条逐提交路径。
冻结参考上限为 `519e7d98a5651564d4e35d6648f006cba4baaf4f`。后端基线为 `ca7ee3af84f3447ba130adba5a3dda2d20b86810`，Web 基线为
`ec8a15caf868c9965e6a9a29c90547fbf7ff9de9`。验收代码组合为后端 `a80c1fd4e5eea341d4ba3faa9779cfa8f162c2cd` 和 Web `ab027347eabf8e4b4cdd1724ed4ada43d388f329`，与消费者 pin 一致。

## 逐项结果

| 项 | 冻结上游提交 | Owner | 本地主干可达位置 | 处置 |
| --- | --- | --- | --- | --- |
| 1 | `4a33455a20a30d7be234b7743eb4b763d55079ca` | M | `13d04fd9` | Go 共用目录扩为 3,869 个规范模型。冻结中间目录有 565 个跨行冲突键，规范名优先，其余冲突取第 7 项的归属。保留当步规范项及能力、限额与维度。 |
| 2 | `3d55a0334aa7c75cb0dad4d7b36a3b4f6bde92cf` | W | `0e19a879` | 登录的记住我整行支持点击、悬停和键盘切换。实际浏览器检查表单值和加密登录请求。 |
| 3 | `b4a161b50e1eb68750c4e3ccc78824f7c01a4ab8` | P | `a95f15a3` | 当前 SQL 每个实例模型用一行位掩码记录能力。实例清单屏蔽已移除能力，发现目录保留供应商声明。增加独立 SQL 及 Web 读写回归。 |
| 4 | `5751a224443709e7987176b67670a2f0f033bcc7` | F | `25af3394` | Extractor 为目录块输出 Unicode JSON 的 `toc`。索引继续使用既有 `content_with_weight` 字段，真实 worker、Milvus 和独立 SQL 验证目录块及 chunk ID。 |
| 5 | `fad82fd1c05d3f2f4b4572582e5c0e4a9502a0ac` | G、R | `f767f978`、`2dc89c15`、`a80c1fd4` | 注册同事务写入 OCR 和 TTS 默认模型，读取未配置值和历史 NULL。原生 analyzer、`--cpp-test`、NATS 2.14.2、JetStream 失败重投与 nightly 标签以实际入口验证。 |
| 6 | `911bb20209cb8c37e3ade4b8b4251d8e47789f04` | R | `d78cdc5f` | 发布工作流和两套安装脚本生成六平台约定的资产名与摘要，验证下载、显式版本、latest 及摘要异常。 |
| 7 | `8047857de04feea472cc2887d9b586a9fe1252fa` | M | `ff8f7d97` | 合并 132 个规范项，最终 3,737 条目录逐项匹配。起点查找键全部可用，326 个原有别名改归规范模型，另有 616 个仅改变返回规范名的大小写。 |
| 8 | `70792de899eb6c8f53d078e6be01027d763b9bdb` | P | `27c5473b` | 既有 Langfuse 会话归属和模型元数据合同继续生效。新增受控 SDK span 回归，覆盖同步、异步、带会话和无会话、观测失败及上下文还原。 |
| 9 | `5bd0ed0517b825fbd4920e3cda77ae4ac3c7b3bb` | R | `76e704f6`、`33b1bc61` | 发布 CLI 静态链接 office_oxide。核对真 DOCX、运行时链接和发布脚本，按平台记录实际运行与远程检查边界。 |
| 10 | `509e5b0fed733ddf6d20534bfb6c6f51b90fea1f` | G | `283e8331` | 迁移补齐用户邮箱唯一索引。MySQL 和 PostgreSQL 分别验证重复、旧索引、已有重复数据和意外错误，注册失败独立读回零写入。 |
| 11 | `ba8796b8da905015f3003aa6c6404f5699a97c6a` | W | `ab027347` | 既有模型编辑器分别提交视觉理解与 OCR。超过三项的能力显示可聚焦的本地化提示，实际 Web 客户端提交并读回。 |
| 12 | `a15e667b3cb22cb2ec02f54fdb1660ebbf2c0af4` | C | `748be0e1` | 保留 Channel 按部署 manifest 展示的六个已注册 provider。实际数据流结果页展示并下载合法的 `0`、`false`、`[]`，判空只针对缺值与空字符串。 |
| 13 | `ff2e76e77c426873f6f6e3a8d35606f21d72b97e` | W | 现有实现 | 现有个人资料已用统一设置行，没有上游空占位。真实浏览器验证校验消息对齐、焦点恢复及零提交。 |
| 14 | `1feb1c4785d5e1d560c0e5af3aa8f42c1aeae0d4` | R | 现有实现 | 本地 CI 是独立的 hosted-runner 工作流，使用 Docker 健康检查、HTTP 和 Python 端口探针。运行了本地就绪、占用及关闭用例。 |
| 15 | `cac87d7f77b4266f681020d3ebbc8da5f2a32c2d` | W | 现有实现 | 文档筛选使用真实按钮。Chrome 验证键盘与指针开合、焦点恢复，以及筛选查询中的 `suffix=pdf`。 |
| 16 | `abca7671033411824fcfca658c56fdc2509829f1` | R | `66f031d7` | 版本说明以当前功能和本地证据记录模型编辑、Channel、Langfuse、翻译、Embedding 与 legacy SSE，状态为待发布。 |
| 17 | `6bfaa3f21e7d241e7a1106e89c1f5ab71b3e773b` | F | `6a05d36e` | Markdown 远程图片逐跳校验并固定 DNS，限制重定向次数并释放响应。使用离线 HTTP 替身验证拒绝与合法读取。 |
| 18 | `15f50e5cb283f1079310c9cde6510462ab3bf71a` | C | 现有实现 | 本地 Alembic 引入表时已使用 `chat_id`。Web 用 `binding.target_id` 写入；实际迁移、绑定、解绑、租户拒绝与独立 PostgreSQL 读回通过。 |
| 19 | `8067e97f0d2622d933d6e7b106fbe9199ba8f565` | C | 现有实现 | 后端和 Web 已走 `/api/v1/chat-channels`，实际 CRUD 和 Web 发包、旧路由 HTTP 404 及 OpenAPI 回归通过。 |
| 20 | `59aedad5e10a27b990c0b68e07d59107c491a54e` | P | 现有实现 | 保留当前锁定的 FastAPI 0.165.0、Starlette 1.10.0 及相关修订。锁文件、反向依赖、鉴权、启动和 multipart 入口在隔离环境验证。 |

## Go 验证

内部包 build、vet、四个独立命令构建，以及原生 analyzer 与 Office 样本通过。定向 race 有
26 条通过事件。Go 入口连接隔离 PostgreSQL 和 NATS 2.14.2 验证注册、邮箱约束、目录发现、
真实 CLI、SQL 读回及 JetStream 重投。MySQL 邮箱迁移专项通过；全表启动仍受基线 FileCommit 类型约束。
Go ingestor 的队列、状态和确认路径经验证，文档执行在冻结目标仍是占位，本地写入明确失败和 checkpoint。

## Python 验证

锁文件、改动文件 Ruff 和异步 DB 检查通过。定向单测 254 项，后端核心回归
49 项。Extractor 的真实 Dataflow worker 用例共 1 项，复用前置工作树报告，
其 Python 实现、索引路径、模型配置、用例和依赖锁与验收组合一致。Markdown 图片用离线替身验证。

## Web 和跨仓验证

固定 Web build、352 项 API 测试及 148 项定向 Vitest 通过。
实际 Chrome 验证登录、模型提示、个人资料、文档筛选及数据流结果。模型和 Channel HTTP/SQL
配对专项 3 项，固定 Web 消费者 8 项。
Web 文件体积门禁在起点已报告 `src/types/api.ts` 超限一行，组合保持同一已知失败。

## 发布验证与游标

发布 YAML 静态检查、标签元数据、摘要和安装负向用例通过，本地 CLI 解析真实原生 Office 样本。
平台细分见外部交付收据。GitHub runner 矩阵及远程 `ci-required` 待执行。

本地连续验收和派发末项均为 `59aedad5e10a27b990c0b68e07d59107c491a54e`。证据、首败、运行输入与清理读回位于
`~/.local/state/multirag/validation/20261201-batch-after-0c92a380/`。交付限本地主干。
