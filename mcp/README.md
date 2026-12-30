# MultiRAG MCP 模块

本文件只描述 `mcp/` 模块**现在**的行为、运行方式和未实现边界。企业身份、跨仓授权、目标版本和
任务状态分别以 [`docs/enterprise-identity-mcp/`](../docs/enterprise-identity-mcp/README.md)、
[`VERSION_BASELINE`](../docs/enterprise-identity-mcp/VERSION_BASELINE.md) 和
[`ROADMAP`](../docs/enterprise-identity-mcp/ROADMAP.md) 为准。

## 两个方向不要混用

MultiRAG 同时出现在 MCP 的两个方向：

| 方向 | 生产入口 | 当前责任 |
|---|---|---|
| 出站 Host/Client | [`common/mcp_tool_call_conn.py`](../common/mcp_tool_call_conn.py) | Agent 调用外部 MCP Server；`mcp/client/` 下两个文件只是本模块入站 Server 的示例/兼容客户端 |
| 入站 Resource Server | [`mcp/server/server.py`](server/server.py) | 向外部 MCP Client 暴露 MultiRAG 数据集目录和检索工具 |

两个方向不得复用 bearer、MCP connection/session、audience、scope policy 或用户状态。架构定案见
[EIM-ADR-17](../docs/enterprise-identity-mcp/DECISIONS.md#eim-adr-17multirag-的-mcp-hostclient-与-mcp-resource-server-是独立安全和发布面)。

本目录故意不创建顶层 `mcp/__init__.py`。生产代码里的 `import mcp` 必须解析到官方 MCP Python SDK；
把本目录变成同名 Python package 会遮蔽第三方依赖，破坏 Client/Server 导入与兼容测试。示例客户端应以
脚本运行，不得通过新增 `__init__.py` 把本目录包化。

## 当前入站 Server

入口：

```bash
uv run mcp/server/server.py \
  --host=127.0.0.1 --port=9382 \
  --base-url=http://127.0.0.1:8123 \
  --mode=self-host --api-key=multirag-example
```

端点与传输：

- `/mcp`：Streamable HTTP，默认 `stateless_http=True`、JSON response；已实测通过 MCP
  `2026-07-28` 的 `server/discover`、`Mcp-Protocol-Version` / `Mcp-Method` / `Mcp-Name`
  路由头与无 `Mcp-Session-Id` 请求；
- `/sse`：只为存量消费者保留的 legacy SSE；
- `/health`：进程健康和 launch mode，不证明后端检索或授权可用；
- 默认同时开放 `/mcp` 与 `/sse`，可通过 CLI/env 独立关闭；未完成调用方审计前不要删除 legacy
  endpoint。

工具与 resource：

- `list_datasets` 默认列出当前凭据可见的全部数据集。传入 `page` 或 `page_size` 时按页返回，默认第 1 页、每页 100 条。模型名称使用 `embedding_model`。
- `list_chats` 列出当前凭据可见的聊天助手，仅返回 ID、名称和描述。默认第 1 页、每页 30 条。两项工具的页码从 1 开始，每页最多 100 条。
- `multirag_retrieval` 按首次出现的顺序去重指定的知识库 ID，每次最多查询 100 个。任一项不可见即中止检索。没有指定 ID 时才读取可见目录。
- `datasets://list`：与 `list_datasets` 同源的数据集 resource；
- 工具使用 Pydantic 返回模型，提供字段级 `outputSchema` 和 `structuredContent`；两个工具当前都标为
  read-only/idempotent hints。annotations 是客户端提示，不代替服务端授权。

检索结果中的文档元数据

- `multirag_retrieval` 先按本次凭据验证可见数据集并执行检索。随后按文档 ID 排序，每页
  30 条读取对应数据集的文档，遇到短页或空页结束。检索块的 `page_size` 与此分页相互独立。
- 文档页读取失败时，保留原检索块，丢弃该数据集本轮扫描的全部文档元数据，下次请求重新读取。
  已成功读取的数据集不受影响。成功的空列表也会缓存。
- 每个连接器按凭据摘要与数据集 ID 缓存数据集信息和文档列表，两份 LRU 缓存各限 32 项。
  每项约 5 分钟有效（随机偏移 ±30 秒），读取时清除过期项。传入 `force_refresh=true`
  可清除当前凭据下所选数据集的两类缓存并重新读取。

安全与运行时：

- 生产 FastMCP 和 MCP SDK 版本以 [pyproject.toml](../pyproject.toml) 与 [uv.lock](../uv.lock) 为准，
  [协议矩阵](../docs/enterprise-identity-mcp/MCP_COMPATIBILITY.md)核对实际安装的四个包，另用独立锁定的 modern/legacy 环境。
- FastMCP error middleware 隐藏底层异常细节；结构化日志不包含 payload；
- Streamable HTTP 保留 Host/Origin DNS-rebinding 防护；公网域名必须显式配置 allowlist；
- 当前限流是进程内桶，多 worker 之间不共享；
- self-host 模式使用一个静态 API key，并由 FastMCP verifier 校验；
- host 模式从每个请求读取 Bearer/API key，并调用 MultiRAG REST API 做实际资源访问；这里的 credential
  仍是现有 MultiRAG API credential，不是已经落地的企业 Principal/scope 委托；
- legacy `api_key`/`x-api-key` 只由 compatibility middleware 规范化到 Bearer 路径，不应成为新集成。

## 当前出站 Client

生产 Agent 不使用 `mcp/client/` 示例，而是通过 `common/mcp_tool_call_conn.py`：

- Streamable HTTP 创建官方 SDK 2 `Client(mode="auto")`，由 SDK 先尝试 modern
  `server/discover`并对 legacy server 回退；SSE 显式使用 `mode="legacy"`；业务代码不再手调
  `initialize()`；
- 普通 Streamable HTTP 和 SSE 通过 `common/safe_mcp_http.py` 创建受管 client。Streamable HTTP 保留
  MCP 30 秒 connect/write/pool、300 秒 read 默认值；response hook 保留 HTTP `401`/`403`
  分类，调用方可从错误文本和旁路 metadata 区分未认证与已认证但被拒绝；
- MCP URL、variables、server headers 和 custom headers 来自已保存的 server 配置；
- `structuredContent` 会被保留到旁路 metadata，但主要工具返回仍聚合为模型可读字符串；
- 旧的每 Server 串行队列已删除；同一 Client 上的调用可并发发送，不再因一个慢请求形成
  队列头阻塞（HOL）；
- `get_last_tool_call_meta()` 仍只是 session 级“最后完成值”，不保证并发调用逐请求关联；并发
  上层应以各自调用返回值为准，后续事件化 Host 不应依赖这个兼容旁路做 durable correlation；
- 超时会取消本地调用 task 并从 in-flight 集合清理；远端是否停止仍取决于 transport/server
  的协作式取消，超时不得被解读为远端未执行；
- `InputRequiredResult` 现在会以 `interaction_required` 结构和旁路 metadata 表面化，供后续 Host
  编排识别；当前不持久化、不自动补参重试，也不提供 resume；
- 当前仍没有 request-scoped Principal credential provider 或 `InteractionSession`。

### 远程 MCP 出站策略

管理员在 API 和执行 Agent 的进程中使用同一份 `mcp_outbound` 配置，修改后重启相关进程。
配置范围覆盖用户添加的服务器、批量导入、连接测试、工具发现和实际调用。企业身份委托的专用客户端、
入站 MCP 服务和其他连接器各自管理网络策略。例外对部署内所有使用此类 MCP 的租户生效，
只授权可向这些租户开放的服务。请求中的 headers、variables 和环境代理不能修改策略。

| `mode` | 允许的连接 |
| --- | --- |
| `direct`（默认） | 后端解析所有地址，逐个校验公网属性，连接已校验的 IP，保留原域名和 TLS 证书验证。可另加内网授权。 |
| `trusted_proxy` | 仅允许 `proxy_targets` 中的 HTTPS 目标经显式代理连接，以及 `allowed_addresses` 指定的内网直连。代理失败即返回错误。 |
| `restricted` | 仅直连 `allowed_addresses` 指定的内网目标。 |

**代理示例**。在 [本地覆盖文件](../docs/development.md#配置与资源) 中指定管理员控制的
HTTP(S) 正向代理，要求代理在解析后、连接前检查最终 IP，拦截内网、回环、链路本地和云元数据等目标。
代理地址需要显式端口，不含凭据、路径和查询参数。网络层也应限制代理的出站范围。
后端使用 CONNECT 传递目标主机名，由代理负责最终 DNS 和目的地址验证。
普通桌面代理可在隔离进程中针对已知域名联调，不具备上述访问控制时勿用于多租户部署。

```yaml
mcp_outbound:
  mode: trusted_proxy
  proxy_url: http://egress.example:3128
  proxy_targets: ["mcp.api-inference.modelscope.net:443"]
  allowed_addresses: []
```

**内网示例**。保留公网直连，额外授权指定内网服务。将 `mode` 改为 `restricted` 可关闭公网直连。

```yaml
mcp_outbound:
  mode: direct
  allowed_addresses: ["mcp.corp.example:8443", "10.10.3.8:8080", "[fd00::20]:9000"]
```

两个列表均要求精确的 ASCII 主机名和端口，不支持通配符、CIDR 或路径。省略端口的请求按协议使用
443 或 80。代理列表只接受域名。内网列表也接受私有 IP，解析结果必须全部属于 RFC 1918 或 IPv6 ULA，
拒绝 EC2 的 IPv6 元数据地址。域名授权随 DNS 变化，限用管理员控制的内部域名。直连逐次校验并固定
连接地址。启用代理或内网授权后，同一连接的重定向和 SSE 消息地址必须保持同源。
撤销例外时删除覆盖并重启，恢复默认值。

**诊断**。连接测试失败仍返回 HTTP 200 和 `retcode=102`，新增 `error_code` 和安全的 `retmsg`。
批量导入检查每个 `data.results[]` 的 `success`、`error_code` 和 `message`。工具发现失败不会写入空工具缓存。

| 错误码 | 排查方向 |
| --- | --- |
| `MCP_INVALID_URL`、`MCP_DNS_FAILED` | 核对 HTTP(S) 地址、端口、后端 DNS。URL 里不得嵌入账号或密码。 |
| `MCP_NON_PUBLIC`、`MCP_FAKE_IP` | 核对全部 A/AAAA 结果。DNS 返回基准测试地址可能与 Fake-IP 有关，可对目标域名使用真实解析或配置受信任代理。 |
| `MCP_POLICY_DENIED`、`MCP_PROXY_FAILED` | 核对授权主机、端口、协议、代理可达性及其目的地址策略。 |
| `MCP_UNAUTHORIZED`、`MCP_FORBIDDEN` | 查看远端 MCP 的认证与授权，区分 401 和 403。 |
| `MCP_ENDPOINT_GONE`、`MCP_PRECONDITION_FAILED` | 远端 410 需检查端点是否已失效，412 需核对远端服务和会话状态。 |
| `MCP_TIMEOUT`、`MCP_CONNECTION_FAILED` | 核对超时、远程服务可用性、传输协议和工具发现。 |

## 尚未实现或不能宣称

- 入站 `/mcp` 已实现并验证 MCP `2026-07-28` modern 基线，但这只是协议/传输事实，
  **不证明**企业身份、OAuth Resource Server、scope 或 MRTR Host 已完成；legacy HTTP/SSE
  兼容仍保留并回归；
- 入站 Server 尚未提供企业级 protected-resource metadata、独立 canonical audience、Principal、
  tool scope/step-up 和跨 worker 分布式限流；
- 出站 Client 已迁移到官方 MCP SDK 2，但尚无 Principal/token/scope 链，因此仍不能代表
  当前飞书用户已被安全委托到 `of_mcp`；
- 两个方向仍共享主仓依赖解析面；EIM-F6/F7 已选择并实施整仓协调升级，未拆独立
  Server runtime。回滚因此是整个技术切换面，不得把 outbound/inbound 任一方单独降级到 SDK 1；
- 本模块没有 MCP InteractionSession、飞书 form/H5 renderer、Confirmation Store 或端到端副作用
  幂等。这些属于 EIM 项目，不应直接塞进 `mcp/server/server.py`；
- FastMCP/SDK 提供的 auth、provider 或 middleware 不能替代 MultiRAG tenant/Principal，也不能替代
  业务系统/PDP 的对象级授权。

## 验证入口

出站 Client 与入站 Server 的封闭回归：

```bash
uv run pytest -q \
  tests/unit/test_mcp_tool_call_conn_compat.py \
  tests/unit/test_mcp_server_transport.py \
  tests/unit/test_mcp_server_security.py \
  tests/unit/test_mcp_server_datasets.py \
  tests/unit/test_mcp_document_metadata_pagination.py
```

真实 loopback 子进程的 modern/legacy 双方向矩阵（含协商、路由 headers、无 session、
401/403、structured result 和 timeout/cancellation）：

```bash
make mcp-compat
```

`InputRequiredResult` 的 SDK2 类型、JSON-safe 旁路 metadata 和“不自动重跑”边界由上面的封闭
`test_mcp_tool_call_conn_compat.py` 固定；当前跨进程矩阵不宣称已经实现 MRTR Host 或恢复状态机。

入站检索元数据用 `make integration TESTS=tests/integration/test_mcp_document_metadata.py`
验证真实 MCP 客户端、REST 鉴权、分页和 SQL 读回。模型、排序与后页读失败由测试控制。
其余验证按仓库根 [`AGENTS.md`](../AGENTS.md) 选择范围，完整本地验证使用 `make verify`
和适用的 `make integration`。版本、身份、授权或 MRTR 任务还必须执行对应 ROADMAP 行声明的
现代/legacy、正反授权和跨仓契约测试。

## 只读 Skills resources

设置 `MULTIRAG_MCP_SKILLS_RESOURCES_ENABLED=true` 启用 Python 资产扩展分发，默认关闭。
后端需提供 `/api/v1/skill-assets`；独立的 Go 核心能力不会被伪装成资产发布协议。

`resources/list` 只发现已发布活动版本的元数据。URI
`skill://<space-id>-<skill-id>-<version-id>/SKILL.md` 固定一个不可变版本；`_manifest`
返回path/size/SHA256，附件按需读取。可用FastMCP的`list_skills`、`get_skill_manifest`、
`download_skill`直接消费。版本仍存在且有权限时，固定URI可继续读取；删除中立即不可读。
没有跨租户全局目录或正文缓存。host模式每次从当前请求显式提取Authorization，再由
资产API验证租户；self-host沿用单独配置的静态身份。读取逐项验证内容摘要，错误不转成
成功的空列表。资源只负责分发，不执行包中的脚本或自动接入Agent。

MCP 协议保留根路径 `_manifest`。若原始包有同名附件，manifest/客户端下载明确拒绝，
以免用合成 JSON 替换真实文件；原始资产和 ZIP 下载不受影响，可另发改名后的版本。
普通百分号、空格和中文路径保留原始文件名与字节，不当成其他附件返回。

专项验收：`tests/integration/test_mcp_skill_distribution.py` 使用真实HTTP MCP与隔离
PostgreSQL/MinIO，验证官方客户端下载、中文/二进制附件、租户拒绝及删除后拒绝；
`make mcp-compat`继续覆盖现有入站/出站与modern/legacy协议矩阵。
