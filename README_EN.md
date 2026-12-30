<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./.github/assets/readme-hero-dark.svg">
    <img src="./.github/assets/readme-hero-light.svg" alt="MultiRAG connects documents and enterprise data to retrieval, agents and MCP tools." width="100%">
  </picture>
</p>

<h1 align="center" id="overview">MultiRAG</h1>

<p align="center">
  <strong>Build an AI assistant that cites your documents and calls your tools.</strong><br>
  A self-hosted backend for retrieval-augmented generation (RAG), agent workflows and model access.
</p>

<p align="center">
  <a href="./pyproject.toml"><img src="https://img.shields.io/badge/version-0.9.9-176B52?style=flat-square&amp;labelColor=202D29" alt="Project version 0.9.9"></a>
  <a href="./pyproject.toml"><img src="https://img.shields.io/badge/Python-3.13-176B52?style=flat-square&amp;labelColor=202D29" alt="Python 3.13"></a>
  <a href="./LICENSE"><img src="https://img.shields.io/badge/license-Apache--2.0-176B52?style=flat-square&amp;labelColor=202D29" alt="Apache 2.0 license"></a>
</p>

<p align="center">
  <a href="./README.md">简体中文</a> · <strong>English</strong>
</p>

<p align="center">
  <a href="#quick-start">Try retrieval</a> ·
  <a href="#capabilities">Use cases</a> ·
  <a href="#self-hosting">Self-host</a> ·
  <a href="#api">API &amp; MCP</a> ·
  <a href="#development">Develop</a> ·
  <a href="#documentation">Docs</a> ·
  <a href="https://github.com/yuehong136/web">Web client ↗</a>
</p>

<a id="quick-start"></a>

## One document, two searches

Use the [Ollama guide](./docs/ollama.md) in this repository as your sample document. You can run both searches without installing Ollama.

> **How does MultiRAG in a Docker Desktop container reach Ollama on the host?**<br>
> `http://host.docker.internal:11434`
>
> **What address should MultiRAG use when it runs directly on the same host as Ollama?**<br>
> `http://localhost:11434`

Both addresses appear in [one table](./docs/ollama.md#2-从后端所在网络选择-base-url). **Check that the retrieved passage pairs each address with the right environment.**

1. Start the backend with [Docker Compose](#self-hosting) or [from source](#development). Connect the separate [Web client](https://github.com/yuehong136/web#quick-start).
2. Under **Settings → Model providers**, add a multilingual embedding model for the Chinese sample document. Use it to create a [knowledge base](./docs/knowledge-base-guide.md) called `OllamaGuide`, upload `docs/ollama.md` and start parsing.
3. Once parsing finishes and the chunk count is positive, run both questions in the retrieval test and inspect the matching passages.

<details>
<summary><strong>Inspect the source and passage for the first question with curl</strong></summary>

Create a key under **Settings → RAG API keys** and provide it through `MULTIRAG_API_KEY`. From the repository root, run [`bash examples/http/list_datasets.sh --name OllamaGuide`](./examples/README.md) to find the dataset ID and set `MULTIRAG_DATASET_ID`. This example uses Bash, curl and jq.

```bash
set -o pipefail
base=${MULTIRAG_BASE_URL:-http://127.0.0.1:8123}
curl -sS --fail-with-body "${base%/}/api/v1/datasets/${MULTIRAG_DATASET_ID:?}/search" \
  -H "Authorization: Bearer ${MULTIRAG_API_KEY:?}" \
  -H 'Content-Type: application/json' \
  -d '{"question":"How can a Docker Desktop container reach Ollama on the host?","size":3}' |
  jq -e 'if .code == 0 then [.data.chunks[] | {source: .docnm_kwd, text}]
         else error(.message // .retmsg // "Search failed") end'
```

A successful query returns up to three matches. If you see `[]`, check the parsing status, inspect the chunks and confirm they are enabled before changing [retrieval settings](./api/apps/restful_apis/README.md#数据集检索).

</details>

<a id="capabilities"></a>

## What you can build

| Use case | How it works |
| --- | --- |
| **Search product manuals** | Parse PDFs, tables and scans with [DeepDoc](./deepdoc/README.md). Filter by version metadata, combine keyword and vector search, rerank results or explore relationships with [GraphRAG](./docs/references/graphrag-checkpoints.md). |
| **Sync team knowledge** | Use [connectors](./common/data_source/README.md) to import and refresh content from GitHub, Confluence, Notion, SharePoint, object storage or RSS feeds. |
| **Triage support tickets** | Connect classification, retrieval, branches and MCP tools in [Canvas](./agent/component). Stream each step's progress over [SSE](./docs/references/http_api_reference.md#agent-运行的进度事件). |
| **Trace a past decision** | Search [Memory](./docs/references/memory-query.md) by user, agent or session and compare a summary with excerpts from the original messages when available. |
| **Bring an assistant to Feishu** | Bind a chat assistant or a published agent to a [messaging channel](./api/channels/README.md) so teammates can ask follow-up questions in chat. |
| **Create images and short videos** | [Generate an image or edit a selected region](./docs/references/image-generation.md), then use the image as the first frame of a [video](./docs/references/video-generation.md). The provider receives the media and may charge for generation. |
| **Share models across applications** | Issue separate keys through the [model gateway](./docs/model-gateway/README.md), restrict model access, set budgets and review usage and costs per request. |

The [model catalog](./configs/llm_factories.json) includes presets for OpenAI, Anthropic, Gemini, DeepSeek, Qwen, Ollama and others. Configure chat, embedding, reranking and media models independently. Available capabilities depend on the provider connection and model you choose.

<a id="self-hosting"></a>

## Self-host with Docker Compose

> [!WARNING]
> **Migrate existing installations before starting the new stack.** Compose now uses PostgreSQL 19.0 and Valkey 9.2.2. The new volumes `postgres19_data` and `valkey9_data` start empty. Starting the application directly can initialize a blank database. Follow the [migration and rollback guide](./docs/database-migration.md#升级到-postgresql-19-和-valkey-922) and check the [Milvus upgrade procedure](./docs/references/milvus-upgrade.md) if you have existing indexes.

This example sets up **CPU + Milvus** on a fresh host. Start with 4 CPU cores and 16 GB RAM, Docker 24+ and Docker Compose 2.26+. Local builds require [uv](https://docs.astral.sh/uv/) and target `linux/amd64` by default.

### 1. Prepare the image

```bash
git clone https://github.com/yuehong136/MultiRAG.git
cd MultiRAG
./scripts/build_docker_image.sh multirag:latest
```

If you already have an image, skip the last command and set `MULTIRAG_IMAGE` to the tag you have verified. The build script defaults to mirrors in China. Set `NEED_MIRROR=0` to disable them.

### 2. Check configuration and start the services

Review ports and credentials for the database, cache and object storage in [`docker/.env`](./docker/.env). Use the defaults only in an isolated local environment. At startup the container renders the [template](./docker/service_conf.yaml.template) into the mounted `configs/service_conf.yaml`. Git tracks both configuration files. Keep credentials and rendered secrets out of commits.

```bash
cd docker
export DOC_ENGINE=milvus DEVICE=cpu
docker compose --profile cpu --profile milvus config --quiet
docker compose --profile cpu --profile milvus up -d
docker compose logs --tail 100 multirag-cpu
```

### 3. Check the API and connect the Web client

```bash
curl -sS --fail-with-body http://127.0.0.1:8123/api/v1/system/ping
curl -sS --fail-with-body http://127.0.0.1:8123/api/v1/system/healthz
```

- `ping` returns `pong` when the API is reachable. `SVR_HTTP_PORT` controls the host port.
- The `healthz` HTTP status depends on `db` and `chat`. If you get HTTP 500 with `"chat":"nok"`, check `CHAT_MODEL_FACTORY` or `LLM_FACTORY` in the template. The chat check only looks for a configured provider. Inspect `redis`, `message_queue`, `storage`, `doc_engine` and `db_pool` individually as well.
- On the admin port (default `8130`), `GET /live` checks process liveness. `GET /healthz` returns HTTP 500 if the database, Redis, task queues, document engine or object storage is unavailable. Both probes are public and omit internal diagnostics.
- Run the [Web client](https://github.com/yuehong136/web#quick-start) separately. For local development, set `VITE_API_BASE_URL=http://127.0.0.1:8123` in the Web repository's `.env.local`, restart the dev server and [try retrieval](#quick-start).

<details>
<summary><strong>Apple Silicon, GPU and other retrieval engines</strong></summary>

Choose one of these alternatives from `docker/`. Match `DOC_ENGINE` and `DEVICE` to the profiles you enable. On Apple Silicon, enable x86_64 emulation in your container runtime first.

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

Other [retrieval backends](./common/doc_store) include Elasticsearch, OpenSearch, OceanBase and SeekDB. See the [Docker deployment guide](./docker/README.md) for configuration requirements.

</details>

<details>
<summary><strong>Local models and external infrastructure</strong></summary>

To run local embedding or reranking models, prepare their files separately from the application image. Run this command from the repository root. Compose mounts `./models` read-only at `/root/.ragdatav` by default. Set `MULTIRAG_MODEL_DIR` to change the host directory.

```bash
uv run --script ragflow_deps/download_deps.py \
  --runtime-models-only --runtime-model-dir ./models
```

See the [Ollama guide](./docs/ollama.md) for a separate inference service. If you already run a database, cache, object store and retrieval engine, use [standalone Compose](./docker/docker-compose-standalone.yml) with `MULTIRAG_CONFIG_FILE` pointing to a complete configuration file.

</details>

<a id="api"></a>

## API and MCP

- **[RAG API](./docs/references/http_api_reference.md)** serves datasets, chat assistants and agents at `http://127.0.0.1:8123/api/v1`. Try the [curl and Python examples](./examples/README.md).
- **[MCP server](./mcp/README.md)** runs separately. External clients can list datasets and retrieve passages at `http://127.0.0.1:9382/mcp`. MultiRAG agents can also act as MCP clients to call external tools.
- **[Model gateway](./docs/model-gateway/README.md)** provides direct access to registered models at `http://127.0.0.1:9390/v1`. Enable and run it separately. Gateway keys and RAG API keys are issued independently.

### Read citations with the OpenAI Python client

Select a chat model and connect the knowledge base from the first example to a chat assistant. Install `openai`, set `MULTIRAG_CHAT_ID` to the assistant ID and set `MULTIRAG_API_KEY` to a key from **Settings → RAG API keys**. The value `model="model"` selects the assistant's configured model.

```python
import os

from openai import OpenAI

base = os.getenv("MULTIRAG_BASE_URL", "http://127.0.0.1:8123").rstrip("/")
client = OpenAI(
    base_url=f"{base}/api/v1/openai/{os.environ['MULTIRAG_CHAT_ID']}",
    api_key=os.environ["MULTIRAG_API_KEY"],
)
question = "How can a Docker Desktop container reach Ollama on the host?"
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

This endpoint uses only the messages in the current request. To save conversation history, call [`POST /api/v1/chat/completions`](./api/apps/restful_apis/README.md#聊天会话兼容) with `chat_id`. The running API exposes `/openapi.json`. The `/docs` and `/redoc` pages are disabled by default.

<details>
<summary><strong>Search the same guide from an external AI assistant over MCP</strong></summary>

With the local backend running and the [Python dependencies](#development) installed, open another terminal in the repository root.

```bash
uv run --no-sync python mcp/server/server.py --mode=host \
  --base-url=http://127.0.0.1:8123
```

In the client, select Streamable HTTP and enter `http://127.0.0.1:9382/mcp`. Configure your RAG API key in the client's credential settings as a Bearer token for each request. Then try this prompt.

> Use `list_datasets` to find OllamaGuide. Pass its ID in `dataset_ids` to `multirag_retrieval` and ask “How can a Docker Desktop container reach Ollama on the host?” Include the filename and the passage that supports your answer.

Clients can also read the catalog at `datasets://list`. The `/sse` endpoint supports legacy clients. Configure credentials separately for inbound and outbound connections.

</details>

<details>
<summary><strong>Common REST routes</strong></summary>

Paths below are relative to `/api/v1`.

- `GET /datasets` and `POST /datasets` list and create datasets.
- `POST /datasets/{dataset_id}/documents` uploads files. Use `POST /datasets/{dataset_id}/documents/parse` to queue them for parsing.
- `GET /datasets/{dataset_id}/documents/{document_id}/chunks` lists chunks. To edit one, append `/{chunk_id}` and use `PATCH`.
- `POST /datasets/search` searches across accessible datasets that share an embedding model.
- `POST /agents/chat/completions` runs an agent or Canvas.

</details>

<a id="architecture"></a>

## From document to citation

```mermaid
flowchart TB
    D["Documents and data sources"] -->|Parse · Chunk · Embed| I[("Search index")]
    I --> R["Retrieve and rerank"]
    Q["Question"] --> R
    R -->|Passages and sources| A["Chat assistant / Agent"]
    A --> O["Answer with citations"]
    A <--> T["External MCP tools"]
```

The [API](./api) handles requests. [Workers](./core/svr/README.md) parse and index documents. [Object storage](./docs/s3-storage.md) holds the original files, PostgreSQL stores application records and Valkey provides caching and task queues. To investigate a wrong answer, check the parsed chunks, then the retrieved passages and finally the citations.

<a id="development"></a>

## Develop from source

Use a uv version in the range specified by [`pyproject.toml`](./pyproject.toml); it selects Python 3.13 from [`.python-version`](./.python-version). Run these commands from the repository root to prepare OCR assets and start only the supporting services with Compose. Before reusing existing volumes, read the [migration warning](#self-hosting).

```bash
uv sync --group dev --frozen
uv run --no-sync python scripts/provision_test_assets.py
export DOC_ENGINE=milvus
docker compose -f docker/docker-compose-base.yml --profile milvus up -d
```

Wait for PostgreSQL, Valkey, MinIO and Milvus to be ready. Use host addresses and published ports for local processes. Put overrides in the Git-ignored `configs/local.service_conf.yaml`. File overrides replace entire top-level sections. To override one field, use `MULTIRAG_<SECTION>__<FIELD>` as described in [configuration and resources](./docs/development.md#配置与资源).

```bash
./docker/launch_backend_service.sh --migrate
```

On first use or upgrade, run one instance with `--migrate` to create or upgrade the database tables. On routine restarts, omit the flag. The [launcher](./docker/launch_backend_service.sh) checks tables and migration revision before starting the Python API and one worker. Pass `all` to include data sync and the admin service. The production backend uses [Python and FastAPI](./api/apps/__init__.py). The [Go implementation](./cmd/README.md) in `cmd/` and `internal/` is independent. The older `server/` tree is inactive.

## Documentation

Most of the detailed guides are in Chinese.

| Task | Guides |
| --- | --- |
| Tune retrieval and citations | [Knowledge base](./docs/knowledge-base-guide.md) · [Scores](./docs/references/http_api_reference.md#检索分数字段) · [Citation metadata](./docs/references/reference-metadata.md) |
| Choose and manage models | [Adapters](./core/llm/README.md) · [Model lifecycle](./docs/model-provider-lifecycle.md) |
| Integrate media APIs | [Images and video](./docs/model-gateway/media.md) · [Speech to text](./docs/model-gateway/speech.md) · [Image usage](./docs/references/image-usage.md) |
| Manage memory and reusable skills | [Verification](./docs/references/memory-verification.md) · [Startup context](./docs/references/memory-startup.md) · [Skill library](./docs/skills/README.md) |
| Continue work on Cairvo Studio | [Creative workspace](./docs/creative-studio/README.md) · [Progress and roadmap](./docs/creative-studio/ROADMAP.md) · [Windows and Claude Code](./docs/creative-studio/WINDOWS-HANDOFF.md) |
| Operate a deployment | [HTTPS and containers](./docker/README.md) · [Database migration](./docs/database-migration.md) · [Channel supervisor](./api/channels/README.md) |
| Review designs and implementation status | [Enterprise identity and MCP delegation](./docs/enterprise-identity-mcp/README.md) · [Remote run platform design](./docs/run-platform/README.md) |

## Contributing

Open an [issue](https://github.com/yuehong136/MultiRAG/issues) or a [pull request](https://github.com/yuehong136/MultiRAG/pulls). Read the [collaboration rules](./AGENTS.md) and [development guide](./docs/development.md) first. Report vulnerabilities through the [security policy](./SECURITY.md).

Choose checks that cover your changes. See [Testing](./tests/README.md) for prerequisites and the full list of suites.

| Command | What it checks |
| --- | --- |
| `make verify` | Runs `make lint`, `make typecheck` and `make test` |
| `make integration TESTS=...` | Selected integration tests with isolated resources |
| `make acceptance-api` | Upload, parsing, chunking and retrieval with a test document and controlled embeddings |
| `make smoke` | Health endpoints on a running instance |
| `make mcp-compat` | Compatibility between modern and legacy MCP clients and servers in both directions |

MultiRAG is licensed under [Apache 2.0](./LICENSE). Thanks to [RAGFlow](https://github.com/infiniflow/ragflow) and its contributors. The [porting log](./docs/ragflow-porting/PROGRESS.md) tracks how upstream changes are adapted.
