<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./.github/assets/readme-hero-dark.svg">
    <img src="./.github/assets/readme-hero-light.svg" alt="MultiRAG 将文档与企业数据接入知识检索、Agent 和 MCP 工具。" width="100%">
  </picture>
</p>

<h1 align="center" id="overview">MultiRAG</h1>

<p align="center">
  <strong>构建能引用原文、调用工具的 AI 助手。</strong><br>
  MultiRAG 是可自托管的检索增强生成（RAG）后端，支持 Agent 工作流和模型网关。
</p>

<p align="center">
  <a href="./pyproject.toml"><img src="https://img.shields.io/badge/version-0.9.9-176B52?style=flat-square&amp;labelColor=202D29" alt="项目版本 0.9.9"></a>
  <a href="./pyproject.toml"><img src="https://img.shields.io/badge/Python-3.13-176B52?style=flat-square&amp;labelColor=202D29" alt="Python 3.13"></a>
  <a href="./LICENSE"><img src="https://img.shields.io/badge/license-Apache--2.0-176B52?style=flat-square&amp;labelColor=202D29" alt="Apache 2.0 许可证"></a>
</p>

<p align="center">
  <strong>简体中文</strong> · <a href="./README_EN.md">English</a>
</p>

<p align="center">
  <a href="#quick-start">检索示例</a> ·
  <a href="#capabilities">应用场景</a> ·
  <a href="#self-hosting">Docker 部署</a> ·
  <a href="#api">API 与 MCP</a> ·
  <a href="#development">源码开发</a> ·
  <a href="#documentation">文档</a> ·
  <a href="https://github.com/yuehong136/web">Web 客户端 ↗</a>
</p>

<a id="quick-start"></a>

## 用一份文档试两次检索

用本仓库的 [Ollama 指南](./docs/ollama.md)回答两个问题。这个例子只用到指南里的文字，无需安装 Ollama。

> **MultiRAG 在 Docker Desktop 容器里，怎么连接宿主机上的 Ollama？**<br>
> `http://host.docker.internal:11434`
>
> **MultiRAG 和 Ollama 都直接运行在同一台主机上，怎么连接？**<br>
> `http://localhost:11434`

两个地址出现在[同一张表](./docs/ollama.md#2-从后端所在网络选择-base-url)中。检查命中切片时，留意**地址和适用环境是否仍然对应**。

1. 用 [Docker Compose](#self-hosting) 或[源码](#development)启动后端，连接独立的 [Web 客户端](https://github.com/yuehong136/web/blob/master/README_zh.md#quick-start)。
2. 在「设置 → 模型提供商」添加嵌入模型。用它创建名为 `OllamaGuide` 的[知识库](./docs/knowledge-base-guide.md)，上传 `docs/ollama.md` 并启动解析。
3. 等文档显示「已完成」且切片数大于零，在「检索测试」中分别输入两个问题，展开切片核对原文。

<details>
<summary><strong>用 curl 查看第一个问题命中的文件名和正文</strong></summary>

在「设置 → RAG API 密钥」创建密钥，保存到环境变量 `MULTIRAG_API_KEY`。从仓库根目录运行 [`bash examples/http/list_datasets.sh --name OllamaGuide`](./examples/README.md) 找到知识库 ID，设为 `MULTIRAG_DATASET_ID`。以下示例使用 Bash、curl 和 jq。

```bash
set -o pipefail
base=${MULTIRAG_BASE_URL:-http://127.0.0.1:8123}
curl -sS --fail-with-body "${base%/}/api/v1/datasets/${MULTIRAG_DATASET_ID:?}/search" \
  -H "Authorization: Bearer ${MULTIRAG_API_KEY:?}" \
  -H 'Content-Type: application/json' \
  -d '{"question":"Docker Desktop 容器怎么连接宿主机上的 Ollama？","size":3}' |
  jq -e 'if .code == 0 then [.data.chunks[] | {source: .docnm_kwd, text}]
         else error(.message // .retmsg // "Search failed") end'
```

成功时返回最多三条命中。若得到 `[]`，先在知识库检查文档的解析状态、切片内容和启用状态，再调整[检索参数](./api/apps/restful_apis/README.md#数据集检索)。

</details>

<a id="capabilities"></a>

## 可以用 MultiRAG 做什么

| 场景 | 做法 |
| --- | --- |
| **搜索产品手册** | 用 [DeepDoc](./deepdoc/README_zh.md) 解析 PDF、表格和扫描件。按版本元数据过滤文档，结合关键词和向量检索，再对候选段落重排序。需要跨文档梳理实体关系时，可构建 [GraphRAG](./docs/references/graphrag-checkpoints.md) 图谱。 |
| **同步团队资料** | 用[数据连接器](./common/data_source/README.md)从 GitHub、Confluence、Notion、SharePoint、对象存储或 RSS 导入内容，按计划同步更新。 |
| **让 Agent 处理工单** | 在 [Canvas](./agent/component) 中串联分类、知识库检索、条件分支和 MCP 工具，通过 [SSE](./docs/references/http_api_reference.md#agent-运行的进度事件) 展示各节点进度。 |
| **回看上次决策** | 用 [Memory](./docs/references/memory-query.md) 按用户、Agent 或会话查找记录，查看可用的原始消息摘录，核对摘要的来源。 |
| **把助手接到飞书** | 将对话或已发布的 Agent 绑定到[消息渠道](./api/channels/README.md)，让用户在聊天中提问、追问和查看回复。 |
| **生成图片与短片** | 用[绘画工具](./docs/references/image-generation.md)生成或局部修改图片，再把图片作为[短片](./docs/references/video-generation.md)的首帧。所选服务商会收到素材并可能收费。 |
| **为多个应用提供模型** | 通过[模型网关](./docs/model-gateway/README.md)分配独立密钥，限制可用模型和预算，按调用查看用量与费用。 |

[模型目录](./configs/llm_factories.json)包含 OpenAI、Anthropic、Gemini、DeepSeek、通义千问、Ollama 等提供商的预设。聊天、嵌入、重排序和多媒体模型可分别配置，实际可用能力取决于连接和所选型号。

<a id="-快速开始"></a>
<a id="self-hosting"></a>

## 用 Docker Compose 部署

> [!WARNING]
> **升级已有实例时，先迁移数据。** 当前 Compose 使用 PostgreSQL 19.0 和 Valkey 9.2.2。新卷 `postgres19_data` 和 `valkey9_data` 不会自动继承旧数据，直接启动可能初始化空库。请先查看[数据库迁移与回滚](./docs/database-migration.md#升级到-postgresql-19-和-valkey-922)。已有 Milvus 数据也要先核对[升级与恢复步骤](./docs/references/milvus-upgrade.md)。

以下示例在新环境运行 **CPU + Milvus**。建议从 4 核 CPU、16 GB 内存起步，使用 Docker 24+ 和 Docker Compose 2.26+。本地构建需要 [uv](https://docs.astral.sh/uv/)，默认目标为 `linux/amd64`。

### 1. 准备镜像

```bash
git clone https://github.com/yuehong136/MultiRAG.git
cd MultiRAG
./scripts/build_docker_image.sh multirag:latest
```

已有镜像可以跳过最后一行，设置 `MULTIRAG_IMAGE` 指向已验证的镜像标签。构建脚本默认使用国内镜像源，构建前可设置 `NEED_MIRROR=0` 关闭此选项。

### 2. 检查配置并启动

先检查 [`docker/.env`](./docker/.env) 的端口、数据库、缓存和对象存储凭据。默认配置适合隔离的本地环境。容器启动时根据[模板](./docker/service_conf.yaml.template)写入挂载的 `configs/service_conf.yaml`。这两个配置文件都受 Git 跟踪，请勿提交实际密钥或渲染后的敏感配置。

```bash
cd docker
export DOC_ENGINE=milvus DEVICE=cpu
docker compose --profile cpu --profile milvus config --quiet
docker compose --profile cpu --profile milvus up -d
docker compose logs --tail 100 multirag-cpu
```

### 3. 检查服务并连接 Web

```bash
curl -sS --fail-with-body http://127.0.0.1:8123/api/v1/system/ping
curl -sS --fail-with-body http://127.0.0.1:8123/api/v1/system/healthz
```

- `ping` 返回 `pong` 表示 API 可达。宿主机端口由 `SVR_HTTP_PORT` 控制。
- `healthz` 的 HTTP 状态取决于 `db` 和 `chat`。若返回 HTTP 500 且 `"chat":"nok"`，检查模板中的 `CHAT_MODEL_FACTORY` 或 `LLM_FACTORY`。`chat` 只检查厂商配置。还要逐项查看 `redis`、`message_queue`、`storage`、`doc_engine` 和 `db_pool`。
- 管理端口默认为 `8130`。`GET /live` 检查进程存活，`GET /healthz` 在数据库、Redis、任务队列、文档引擎或对象存储任一不可用时返回 HTTP 500。两个探针均免登录，省略内部诊断信息。
- [Web 客户端](https://github.com/yuehong136/web/blob/master/README_zh.md#quick-start)单独运行。本机开发时，在 Web 仓库的 `.env.local` 设置 `VITE_API_BASE_URL=http://127.0.0.1:8123`，重启开发服务器后即可[试一次检索](#quick-start)。

<details>
<summary><strong>Apple Silicon、GPU 和其他检索引擎</strong></summary>

以下是替代启动方式，从 `docker/` 选择一组运行。`DOC_ENGINE`、`DEVICE` 应与启用的 profile 一致。Apple Silicon 需先在容器运行时启用 x86_64 仿真。

```bash
# Apple Silicon
DOC_ENGINE=milvus DEVICE=cpu \
  docker compose -f docker-compose-macos.yml --profile cpu --profile milvus up -d

# GPU + Milvus + TEI
DOC_ENGINE=milvus DEVICE=gpu \
  docker compose --profile gpu --profile milvus --profile tei-gpu up -d

# CPU + Infinity
DOC_ENGINE=infinity DEVICE=cpu \
  docker compose --profile cpu --profile infinity up -d
```

其他[检索后端](./common/doc_store)包括 Elasticsearch、OpenSearch、OceanBase 和 SeekDB。配置要求见 [Docker 部署指南](./docker/README.md)。

</details>

<details>
<summary><strong>本地模型与外部基础设施</strong></summary>

主镜像不包含本地嵌入和重排序模型。使用这些模型时，在仓库根目录准备文件。Compose 默认将 `./models` 只读挂载到 `/root/.ragdatav`，宿主机目录可由 `MULTIRAG_MODEL_DIR` 调整。

```bash
uv run --script ragflow_deps/download_deps.py \
  --runtime-models-only --runtime-model-dir ./models
```

使用独立推理服务可参照 [Ollama 指南](./docs/ollama.md)。已有数据库、缓存、对象存储和检索服务时，也可使用[独立镜像部署](./docker/docker-compose-standalone.yml)，通过 `MULTIRAG_CONFIG_FILE` 挂载完整配置。

</details>

<a id="api"></a>

## API 与 MCP

- **[RAG API](./docs/references/http_api_reference.md)** 在 `http://127.0.0.1:8123/api/v1` 提供知识库、对话和 Agent 接口。可直接运行 [curl 和 Python 示例](./examples/README.md)。
- **[MCP Server](./mcp/README.md)** 单独启动，外部客户端通过 `http://127.0.0.1:9382/mcp` 列出知识库、检索原文。Agent 也能作为 MCP 客户端调用外部工具。
- **[模型网关](./docs/model-gateway/README.md)** 单独启用并启动，通过 `http://127.0.0.1:9390/v1` 直接调用已登记的模型。网关密钥和 RAG API 密钥分别创建。

### 用 OpenAI Python 客户端读取引用

给聊天助手配置 Chat 模型并关联上面的知识库。安装 `openai` 后，设置 `MULTIRAG_CHAT_ID` 为助手 ID，`MULTIRAG_API_KEY` 为「设置 → RAG API 密钥」中的密钥。`model="model"` 表示使用助手已配置的模型。

```python
import os

from openai import OpenAI

base = os.getenv("MULTIRAG_BASE_URL", "http://127.0.0.1:8123").rstrip("/")
client = OpenAI(
    base_url=f"{base}/api/v1/openai/{os.environ['MULTIRAG_CHAT_ID']}",
    api_key=os.environ["MULTIRAG_API_KEY"],
)
question = "Docker Desktop 容器怎么连接宿主机上的 Ollama？"
reply = client.chat.completions.create(
    model="model",
    messages=[{"role": "user", "content": question}],
    extra_body={"reference": True},
)
message = reply.choices[0].message
print(message.content)
for source in message.model_dump()["reference"]:
    print(source["document_name"], source["content"])
```

这个接口只使用本次传入的消息。需要保存会话时，使用 [`POST /api/v1/chat/completions`](./api/apps/restful_apis/README.md#聊天会话兼容) 并传入 `chat_id`。运行中的 API 提供 `/openapi.json`，默认关闭 `/docs` 和 `/redoc` 页面。

<details>
<summary><strong>让外部 AI 助手通过 MCP 检索同一份指南</strong></summary>

在本机后端已启动、[源码依赖](#development)已安装的情况下，从仓库根目录另开终端运行以下命令。

```bash
uv run --no-sync python mcp/server/server.py --mode=host \
  --base-url=http://127.0.0.1:8123
```

在客户端选择 Streamable HTTP，地址填 `http://127.0.0.1:9382/mcp`。在客户端的凭据设置中配置 RAG API 密钥，作为 Bearer 令牌随请求发送。然后试试这条指令。

> 用 `list_datasets` 找到 OllamaGuide 知识库，把它的 ID 放进 `dataset_ids`，再用 `multirag_retrieval` 查询「Docker Desktop 容器怎么连接宿主机上的 Ollama？」。回答时附上文件名和支持结论的原文。

客户端还可以通过 `datasets://list` 读取目录。`/sse` 仅用于兼容旧客户端。入站和出站连接分别配置凭据。

</details>

<details>
<summary><strong>常用 REST 路由</strong></summary>

下表路径相对于 `/api/v1`。

- `GET /datasets` 和 `POST /datasets` 列出或创建知识库。
- `POST /datasets/{dataset_id}/documents` 上传文档，再用 `POST /datasets/{dataset_id}/documents/parse` 提交解析任务。
- `GET /datasets/{dataset_id}/documents/{document_id}/chunks` 读取切片。修改时在路径后追加 `/{chunk_id}`，使用 `PATCH`。
- `POST /datasets/search` 联合检索多个可访问且嵌入模型相同的知识库。
- `POST /agents/chat/completions` 运行 Agent 或 Canvas。

</details>

<a id="architecture"></a>

## 从文档到引用

```mermaid
flowchart TB
    D["文档与数据源"] -->|解析 · 切片 · 向量化| I[("检索索引")]
    I --> R["检索与重排序"]
    Q["用户问题"] --> R
    R -->|原文与来源| A["聊天助手 / Agent"]
    A --> O["带引用的回答"]
    A <--> T["外部 MCP 工具"]
```

[API](./api) 接收请求，[后台执行器](./core/svr/README.md)处理解析和索引。[对象存储](./docs/s3-storage.md)保存原文件，PostgreSQL 保存业务记录，Valkey 承载缓存与任务队列。排查回答偏差时，先检查解析后的切片，再检查检索命中，最后对照回答里的引用。

<a id="development"></a>

## 从源码开发

使用 [`pyproject.toml`](./pyproject.toml) 指定范围内的 uv，它会按 [`.python-version`](./.python-version) 选用 Python 3.13。以下命令在仓库根目录执行，准备 OCR 启动资源，仅用 Compose 启动基础服务。复用旧数据卷前先查看[迁移提醒](#self-hosting)。

```bash
uv sync --group dev --frozen
uv run --no-sync python scripts/provision_test_assets.py
export DOC_ENGINE=milvus
docker compose -f docker/docker-compose-base.yml --profile milvus up -d
```

确认数据库、Valkey、MinIO 和 Milvus 已就绪，本机连接使用宿主机地址和映射端口。将差异写入 Git 忽略的 `configs/local.service_conf.yaml`。文件按顶层配置段整体替换，单字段可用 `MULTIRAG_<SECTION>__<FIELD>` 覆盖，详见[配置与资源](./docs/development.md#配置与资源)。

```bash
./docker/launch_backend_service.sh --migrate
```

首次启动或升级时，由一个实例使用 `--migrate` 创建或升级数据库表。日常重启可省略该参数，[启动脚本](./docker/launch_backend_service.sh)会先检查表和迁移版本，再启动 Python API 和一个 worker。需要数据源同步和管理服务时可传入 `all`。生产后端使用 [Python / FastAPI](./api/apps/__init__.py)。`cmd/` 和 `internal/` 是独立的 [Go 实现](./cmd/README.md)，`server/` 已停止维护。

<a id="documentation"></a>

## 文档导航

| 任务 | 参考 |
| --- | --- |
| 调整检索和引用 | [知识库指南](./docs/knowledge-base-guide.md) · [检索分数](./docs/references/http_api_reference.md#检索分数字段) · [引用元数据](./docs/references/reference-metadata.md) |
| 选择与管理模型 | [模型适配](./core/llm/README.md) · [模型配置生命周期](./docs/model-provider-lifecycle.md) |
| 调用多媒体接口 | [图片与视频 API](./docs/model-gateway/media.md) · [语音转写 API](./docs/model-gateway/speech.md) · [平台生图用量](./docs/references/image-usage.md) |
| 管理可复用的知识与技能 | [记忆核验](./docs/references/memory-verification.md) · [启动上下文](./docs/references/memory-startup.md) · [技能资产库](./docs/skills/README.md) |
| 接手 Cairvo Studio | [创作平台](./docs/creative-studio/README.md) · [进度与计划](./docs/creative-studio/ROADMAP.md) · [Windows 与 Claude Code](./docs/creative-studio/WINDOWS-HANDOFF.md) |
| 部署与运维 | [HTTPS 与容器配置](./docker/README.md) · [数据库迁移](./docs/database-migration.md) · [Channel supervisor](./api/channels/README.md) |
| 了解设计与实现进度 | [企业身份与 MCP 委托](./docs/enterprise-identity-mcp/README.md) · [远程运行平台设计](./docs/run-platform/README.md) |

<a id="contributing"></a>

## 参与贡献

欢迎提交 [Issue](https://github.com/yuehong136/MultiRAG/issues) 或 [Pull Request](https://github.com/yuehong136/MultiRAG/pulls)。先阅读[协作规范](./AGENTS.md)和[开发细则](./docs/development.md)。安全问题按[安全政策](./SECURITY.md)报告。

按改动范围选择检查，依赖和完整分组见[测试说明](./tests/README.md)。

| 命令 | 检查内容 |
| --- | --- |
| `make verify` | 依次运行 `make lint`、`make typecheck` 和 `make test` |
| `make integration TESTS=...` | 在隔离资源上运行指定集成测试 |
| `make acceptance-api` | 用测试文档和受控嵌入模型验证上传、解析、分块与检索 |
| `make smoke` | 检查已运行服务的健康端点 |
| `make mcp-compat` | 验证新旧 MCP 客户端与服务端的双向兼容性 |

MultiRAG 采用 [Apache License 2.0](./LICENSE)。感谢 [RAGFlow](https://github.com/infiniflow/ragflow) 及其贡献者。上游变更的适配情况见[移植记录](./docs/ragflow-porting/PROGRESS.md)。
