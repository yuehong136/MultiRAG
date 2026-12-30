# Infinity 0.7.2 与当前兼容范围

Python SDK、锁文件、服务配置和 CI 使用 0.7.2。Compose 默认拉取
`infiniflow/infinity:v0.7.2-x64-v3`，指定 `linux/amd64`。SDK 仍以客户端版本
36 连接 Thrift，保留表与索引命名、元数据 JSON 和[竞争重试](infinity-metadata-retries.md)。

2026-12-27 在 ARM64 Mac 的 OrbStack 上模拟 amd64，使用独立新实例和私有端口。
服务端报告 `v0.7.2-0-de2298b`。Python 3.12.8 通过 238 项相关单测和 50 项
Infinity 集成测试，覆盖全文、向量、LIKE、并发、元数据筛选、写入和删除。
Go Infinity 包通过 35 项顶层测试，包含实际记忆消息和标签改名。
另建 SDK 连接读回，确认只剩空的 `default_db`。未验证已有卷迁移、原生 x86
主机或本版本在 Python 3.13 的运行结果。

原版 `v0.7.2-arm64` 镜像的程序需要 glibc 2.38，镜像内 Ubuntu 22.04
只提供 2.35，实测在监听端口前退出。缺少 x86-64-v3 支持的机器不能沿用本次运行结果。

## 历史验收 · 0.7.0

当时 Python SDK 与 Compose 使用 `0.7.0`。该版本对齐上游 `9d94527b1d98f18b8c09a32e24f0721c9a2cc5b1`，保留现有存储接口、
表和索引命名、元数据 JSON、严格失败语义及[有限竞争重试](infinity-metadata-retries.md)。
[dev7](infinity-dev7.md) 和 [dev6](infinity-dev6.md) 页面只保存各自历史验收。

稳定版仍使用 Thrift 协议 36。SDK 相对 dev7 的实际执行差异包含 SQL 表达式的
`LIKE` / `NOT LIKE` 与显式 `ESCAPE` 解析；新增 7 项真实服务回归，覆盖匹配、
取反、转义和非法表达式，不以导入或字符串版本比较代替存储操作。

2026-12-30 起项目只支持 Python 3.13，NumPy 只固定 `2.1.3`；以下两版本记录是当时的验证。

当时 Python 支持 `>=3.12,<3.14`。移除未使用的 Linux TensorFlow 测试依赖；
NumPy 在 3.12 固定 `1.26.4`，在 3.13 固定 `2.1.3`，避免 3.13 无可用 1.26 wheel
而退到不兼容的源码构建。其他包版本保持；3.13 的实际数值运行覆盖 Leiden、Numba JIT、
scikit-learn、Torch、OpenCV、XGBoost 及 ONNX OCR 推理，不能仅凭锁文件声称兼容。

2026-10-24 在独占 Linux arm64 Infinity 实例完成 Python 3.12.9 / 3.13.14
两版本专项，各 **31 passed，零失败和 skip**；各版本相关单测 **278 passed**。
集成线在最终稳定锁文件上另跑 3.12 专项，仍为 31 passed。覆盖真实 SDK 的标量、
全文、向量、混合检索、分页、身份、更新删除、JSON、连接归还和元数据竞争，
各运行的竞争次数以原始 JUnit 为准，不累加重跑结果。

实际镜像 ID 为 `sha256:992c87a68612ca13e5279b874ca3efc1170c9af42f995047a699cc8c77b7430b`，
server build 为 `v0.7.0-0-544d5b876`。实例只绑定本机端口 55614，使用自有卷，
私有验收配置将 buffer 限为 512MB、memindex 限为 128MB；未改共享服务配置。
创建的 scratch 数据库逐项登记，清理后独立 SDK 连接确认仅剩空 `default_db`；
自有实例、卷和运行配置随后移除，读回见本批交付证据。

本机原始记录在
`/Users/xldu/.local/state/multirag/validation/20261024-batch-after-41072ed4/line-I/`，
包含 SDK 差异、锁文件语义比较、双版本环境/包清单、命令退出码、JUnit、容器身份和资源账本。
集成复核见同根目录 `integration/infinity-final-312/` 与
`integration/infinity-cleanup-readback.json`；批次完整边界见[本批交付](../ragflow-porting/batch-after-41072ed4.md)。

首次严格 5 秒预检在冷启动并行导入时超时，原 exit=1 保留；独立 SDK 读取成功后，
同一预检及 31 项重跑通过，没有调整门禁。上述证据只覆盖 macOS arm64 客户端和新建 Linux
arm64 服务；生产持久卷升级/降级、Linux amd64、Windows、多副本及生产切换未验证。
完整组合和远程 CI 的状态另见批次记录，不能用本专项结果替代。
