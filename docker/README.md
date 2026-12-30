# README

<details open>
<summary><b>📗 目录</b></summary>

- 🐳 [Docker Compose](#-docker-compose)
- 🏗️ [架构设计](#-架构设计)
- 🐬 [Docker 环境变量](#-docker-环境变量)
- 📦 [独立镜像部署](#-独立镜像部署)
- 🧠 [外部模型目录](#-外部模型目录)
- 🌐 [Nginx 配置](#-nginx-配置)
- 🧠 [TEI 服务配置](#-tei-服务配置)
- 🐋 [启动选项](#-启动选项)
- 📋 [使用示例](#-使用示例)

</details>

## 🐳 Docker Compose

> [!IMPORTANT]
> 基础服务使用 PostgreSQL 19.0 和 Valkey 9.2.2，沿用服务名 `postgres`、`redis`。
> **已有部署先按[升级和回滚步骤](../docs/database-migration.md#升级到-postgresql-19-和-valkey-922)迁移，再启动新版。**
> 新卷 `postgres19_data`、`valkey9_data` 不会自动继承旧数据。直接启动可能初始化空库。

外部 S3 兼容对象存储（含 Tigris）的字段、桶路径和切换边界见
[S3 兼容对象存储](../docs/s3-storage.md)。

- **docker-compose.yml**  
  配置 MultiRAG 主服务，通过 `include` 引用 `docker-compose-base.yml` 获取基础设施服务。
- **docker-compose-base.yml**  
  基础设施服务配置（PostgreSQL、Redis、MinIO、Elasticsearch、Milvus 等），供 `docker-compose.yml` 引用。
- **docker-compose-macos.yml**  
  macOS (Apple Silicon) 专用配置，通过 Rosetta 2 模拟 x86_64 架构。
- **docker-compose-standalone.yml**
  可脱离源码仓库分发的单镜像配置，只依赖外部 `service_conf.yaml` 和模型目录。
- **docker-compose-tei.yml**  
  TEI 服务独立部署配置（已整合到 base 文件中，此文件保留用于向后兼容）。
- **.env**  
  包含 Docker 服务的重要环境变量配置。
- **entrypoint.sh**  
  容器启动脚本，支持灵活的组件启停控制。普通启动先检查 PostgreSQL 表和迁移版本。仓库的应用服务显式传入 `--migrate` 以便首次建表或升级。多副本部署请按[迁移指南](../docs/database-migration.md#启动会自动做什么)指定单一迁移执行者，其他副本移除此参数。
- **nginx/**  
  Nginx 反向代理配置目录，包含 HTTP/HTTPS 站点配置和代理规则。

> [!NOTE]
> 本目录结构和配置方式参考了 [ragflow](https://github.com/infiniflow/ragflow) 项目。
> - 基于 ragflow 的 73144e27 提交：使用 Docker Compose profiles 机制支持按需启动不同服务组合
> - 基于 ragflow 的 3fe71ab7 提交：使用数组语法定义 command，避免参数引用问题

### 可选的 DeepDoc 推理服务

构建当前 MultiRAG 镜像后，在本目录用 `docker compose --profile deepdoc up -d --build deepdoc` 单独启动。服务仅在 Compose 网络中提供 `http://deepdoc:9390`，无宿主机端口映射。CPU、GPU 主服务均可独立启动。模型来源、Go 调用和验证见 [DeepDoc 服务](../deepdoc/server/README.md)。

## 🏗️ 架构设计

### 文件分层结构

```
┌─────────────────────────────────────────────────────────────────────────────┐
│  docker-compose.yml (主配置文件)                                              │
│  ┌────────────────────────────────────────────────────────────────────────┐ │
│  │  include:                                                               │ │
│  │    - ./docker-compose-base.yml   ◀─── 引用基础设施服务                    │ │
│  │                                                                         │ │
│  │  services:                                                              │ │
│  │    multirag-cpu:    # CPU 版本主服务                                     │ │
│  │    multirag-gpu:    # GPU 版本主服务                                     │ │
│  └────────────────────────────────────────────────────────────────────────┘ │
└─────────────────────────────────────────────────────────────────────────────┘
                                    ▲
                                    │ include
                                    │
┌─────────────────────────────────────────────────────────────────────────────┐
│  docker-compose-base.yml (基础设施配置)                                       │
│  ┌────────────────────────────────────────────────────────────────────────┐ │
│  │  services:                                                              │ │
│  │    postgres:         # PostgreSQL 数据库                                 │ │
│  │    redis:            # Redis 缓存                                        │ │
│  │    minio:            # MinIO 对象存储                                    │ │
│  │    es01:             # Elasticsearch 搜索引擎                            │ │
│  │    opensearch01:     # OpenSearch 搜索引擎                               │ │
│  │    milvus-standalone:# Milvus 向量数据库                                 │ │
│  │    infinity:         # Infinity 向量数据库                               │ │
│  │    oceanbase:        # OceanBase 向量数据库                              │ │
│  │    tei-cpu/tei-gpu:  # Text Embeddings Inference                        │ │
│  │    sandbox-executor: # 沙箱执行器                                        │ │
│  │    kibana:           # Elasticsearch 可视化                              │ │
│  └────────────────────────────────────────────────────────────────────────┘ │
└─────────────────────────────────────────────────────────────────────────────┘
```

### 设计优势

1. **关注点分离**：基础设施服务与应用服务分开管理
2. **便于维护**：修改基础设施不影响主服务配置
3. **灵活组合**：通过 profiles 按需启用可选服务
4. **复用性强**：base 文件可被多个配置文件引用

### 服务分类

服务分为**必需服务**和**可选服务**两类：

#### 必需服务（默认启动，无需指定 profile）

| 服务 | 容器名 | 端口 | 说明 |
|------|--------|------|------|
| postgres | multirag-postgres | 5432 | PostgreSQL 数据库 |
| redis | multirag-redis | 6379 | Redis 缓存服务 |
| minio | multirag-minio | 9000, 9001 | MinIO 对象存储 |

#### 可选服务（需要指定 profile 启动）

| Profile | 服务 | 说明 |
|---------|------|------|
| `cpu` | multirag-cpu | MultiRAG 主服务（CPU 版本） |
| `gpu` | multirag-gpu | MultiRAG 主服务（GPU 版本） |
| `elasticsearch` | es01 | Elasticsearch 搜索引擎 |
| `opensearch` | opensearch01 | OpenSearch 搜索引擎 |
| `milvus` | milvus-standalone, milvus-etcd, milvus-minio, milvus-volume-init | Milvus 3.0.6 Standalone；volume-init 是一次性卷权限初始化 |
| `infinity` | infinity | Infinity 向量数据库 |
| `serenedb` | serenedb | SereneDB 26.07.5 文档检索与元数据 |
| `oceanbase` | oceanbase | OceanBase 向量数据库 |
| `tei-cpu` | tei-cpu | TEI 服务（CPU 版本） |
| `tei-gpu` | tei-gpu | TEI 服务（GPU 版本） |
| `sandbox` | sandbox-executor-manager | 沙箱执行器 |
| `kibana` | kibana | Elasticsearch 可视化工具 |
| `clickhouse` | clickhouse | 可选分析库，管理端可查询服务器版本 |
| `jaeger` | jaeger | 可选 OTLP 收集器及查询界面 |
| `channel` | multirag-channel-supervisor | 外部消息渠道（飞书等）的 supervisor，见下方专节 |

Infinity 使用 `linux/amd64` 镜像，主机或其模拟器需要支持 x86-64-v3。
已在 ARM64 Mac 上通过 OrbStack 的 amd64 模拟运行。原版 `v0.7.2-arm64` 镜像
提供 glibc 2.35，程序需要 2.38，无法直接启动。SDK、服务镜像和
`infinity_conf.toml` 需要使用相同的版本。已有数据应先用独立备份验证升级和恢复，
本次仅验证新实例。参见 [Infinity 兼容范围](../docs/references/infinity-stable.md)。

已有 Milvus 数据卷在启动新镜像前，先按 [Milvus 升级与恢复](../docs/references/milvus-upgrade.md)
完成停写边界、独立备份与恢复演练。3.0.6 使用非 root 用户，`milvus-volume-init` 按官方配置
准备专属数据卷后才启动服务；升级后的卷不能靠换回旧镜像恢复。

### 可选的 SereneDB 文档存储

仅在新实例或已单独验证索引重建的环境启用。设置 `DOC_ENGINE=serenedb`，通过部署环境提供
独立的非空 `SERENEDB_PASSWORD`。先启动 `serenedb` 服务，健康检查成功后再启动使用同一
配置的 API、摄取和检索进程。镜像使用 `serenedb_data` 卷，端口 7890 仅在 Compose 网络中可达。
修改已有卷的密码需要先在服务端轮换账户凭据。

文档、向量和检索元数据存放在 SereneDB。应用关系库仍为 PostgreSQL，对象存储和队列继续沿用
当前配置。切换引擎不会搬迁旧索引，回切前保留旧卷并核对增量数据。此选项没有消息记忆存储实现。
外部实例及 TLS 配置见[配置与资源](../docs/development.md#配置与资源)。

### 可选的 ClickHouse 和 Jaeger

两个 profile 默认都关闭。启动容器、启用管理端探测、开启追踪分别由独立开关控制。
在 `docker/` 下使用原项目的 Compose 参数。启用 ClickHouse 前，先通过当前 shell
或受保护的本地环境文件提供非空 `CLICKHOUSE_PASSWORD`，不要将密码写进仓库。
如果同时需要两个服务，可以用下面的命令启动。

```bash
docker compose --profile clickhouse --profile jaeger up -d --no-deps clickhouse jaeger
```

ClickHouse 使用 `CLICKHOUSE_USER` 和 `CLICKHOUSE_DATABASE`，两者默认都是
`multirag`。首次启动在独立卷 `clickhouse_data` 中建库。将 `CLICKHOUSE_ENABLED=true`
和相同的凭据传给 CPU 或 GPU 主服务，再用原来的参数重建该服务。
Go 管理端走原生 TCP 9000，Python 管理端走 HTTP 8123。两个容器端口分别映射到本机
`127.0.0.1` 的 9900 和 18123，可用 `EXPOSE_CLICKHOUSE_TCP_PORT` 和
`EXPOSE_CLICKHOUSE_HTTP_PORT` 改宿主机端口。容器间连接仍用内部端口。
接入已有实例时，`CLICKHOUSE_HOST` 只填主机名或 IP，按实际服务设置
`CLICKHOUSE_TCP_PORT`、`CLICKHOUSE_HTTP_PORT` 和 `CLICKHOUSE_SECURE`。

Go API 与管理端通过 `OTEL_ENABLED=true` 开启 OTLP/HTTP，默认连接
`jaeger:4318`。Go 记录路由模板、方法和状态码，采样率由配置中的
`otel.sample_ratio` 控制。Python 使用 `OBSERVABILITY_ENABLED=true`
和 `OBSERVABILITY_OTLP_ENDPOINT`，默认走 `http://jaeger:4317` 的 gRPC。
自动埋点按各插件支持的依赖版本启用，版本不兼容时查看进程日志。
两端退出时会排空自己的追踪队列。打开 [Jaeger 查询界面](http://127.0.0.1:16686)
可按服务名查找已导出的请求。

登录管理端 CLI 后使用 `LIST SERVICES;` 查看本次返回的服务 ID，再用
`SHOW SERVICE 0;` 查询对应详情（将 0 换成实际 ID）。启用的分析库通过查询
服务器版本确认连通性，追踪端点用空 OTLP 请求检查。关闭相应开关并重建主服务后，
列表会隐藏这些探测。停掉可选容器时保留数据卷。

### 快速启动示例

```bash
cd docker

# 最小化部署（自动启动 postgres + redis + minio + multirag）
docker compose --profile cpu up -d

# 加上 Milvus 向量数据库
docker compose --profile cpu --profile milvus up -d

# 加上 Elasticsearch 搜索引擎
docker compose --profile cpu --profile elasticsearch up -d

# 加上 TEI Embedding 服务
docker compose --profile cpu --profile tei-cpu up -d

# 完整部署（Milvus + TEI）
docker compose --profile cpu --profile milvus --profile tei-cpu up -d

# GPU 模式
docker compose --profile gpu --profile milvus --profile tei-gpu up -d

# 带外部消息渠道（飞书等）
docker compose --profile cpu --profile channel up -d
```

### Channel supervisor（外部消息渠道）

**不启用 `channel` profile，channel 功能就是完全不工作的**，而且不工作的方式没有任何提示：
管理页照常能建渠道、能保存凭据、能点「启用」，运行时状态永远停在 `waiting`——而这个
`waiting` 与「worker 正在启动」是同一个值，UI 分不出来，也就不会告诉你少了个进程。
supervisor 是独立进程，API 容器不会替它跑。

启用前先在 `.env` 里补三个变量：

| 变量 | 必填 | 说明 |
|------|:---:|------|
| `CHANNEL_INTERNAL_API_TOKEN` | 是 | supervisor / worker 访问内部私有路由的静态凭据，**至少 32 字符**。留空 = 内部接口关闭 |
| `CHANNEL_SECRET_ENCRYPTION_KEY` | 是 | 渠道凭据主密钥，URL-safe base64 编码的 32 字节。**只发给 API 容器** |
| `CHANNEL_RUNTIME_API_BASE_URL` | 否 | 默认 `http://multirag:8123`（同一 compose 网络内的 API 容器） |

生成两个值：

```bash
python -c "import secrets; print(secrets.token_urlsafe(32))"   # INTERNAL_API_TOKEN
python -c "import base64, os; print(base64.urlsafe_b64encode(os.urandom(32)).decode())"  # ENCRYPTION_KEY
```

**主密钥只给 API 容器**。supervisor 的 `environment` 里把它显式置空——compose 的
`environment` 优先级高于 `env_file`，所以即使这个值写在 `.env` 里，supervisor 也拿不到；
它同样不挂 `../configs`（那是 API 渲染配置的落点，共享它等于用文件系统把密钥递过去）。
解密在 API 侧完成，runner 只通过私有路由按 binding 拿到连接材料。
`tests/unit/test_docker_channel_supervisor_service.py` 把这几条钉住了。

丢失主密钥 = 全部已存凭据永久不可解密，且没有回退路径——**先备份再上线**。

```bash
docker compose logs -f multirag-channel-supervisor   # 应出现 worker_started / ws_connected
```

排查：

- 日志反复出现 `error_code=CHANNEL_RUNTIME_CONTROL_NOT_CONFIGURED` → 两个必填变量没配
  或没到容器里；容器会退出并由 docker 的重启退避接住，不会打满 CPU。
- 起来了但渠道仍是 `waiting` → 看 API 侧是否也拿到了同一个 `CHANNEL_INTERNAL_API_TOKEN`，
  两边不一致时 supervisor 每轮 reconcile 都会被拒。
- 单副本即可：一个 supervisor 协调全部 binding，Redis leader lease 是故障保护，
  不是主动扩容手段。滚动升级用 recreate。

### 启动的容器数量

| 命令 | 启动的容器 |
|------|-----------|
| `--profile cpu` | postgres, redis, minio, multirag-cpu (4个) |
| `--profile cpu --profile milvus` | 上述 + milvus-etcd, milvus-minio, milvus-standalone (7个) |
| `--profile cpu --profile milvus --profile tei-cpu` | 上述 + tei-cpu (8个) |
| `--profile cpu --profile elasticsearch` | postgres, redis, minio, multirag-cpu, es01 (5个) |

### OceanBase 启动与宿主机前提

`oceanbase` profile 保留固定的 CE 4.4.1 镜像、`ob_data` named volume 和端口映射。
入口 `oceanbase-entrypoint.sh` 先启动镜像自带 sshd/start.sh，再等待 sys 就绪，确保 tenant
与文档数据库存在。`OB_TENANT_NAME` 默认 `multirag`，`OCEANBASE_DOC_DBNAME` 默认
`multirag_doc`；两者只接受以字母开头、最多 64 位的字母/数字/下划线名称，不允许系统库名。
`OB_SYS_PASSWORD`、`OB_TENANT_PASSWORD` 未设置时使用 `OCEANBASE_PASSWORD`
（再回退到 `.env` 的开发默认值）；显式空值保留为空，生产应自行配置凭据。

已有 tenant 接受配置密码时不会改密码；只有能够使用空密码登录时才设置配置密码。
不存在的 tenant 由 obd 创建。已有非空密码与配置不符时，启动失败并明确拒绝重置；
应核对持久配置及凭据，不要删除 volume 来绕过。数据库使用 `CREATE DATABASE IF NOT EXISTS`，
重启可重复执行。SQL/客户端原始输出不写启动日志，错误日志只报告失败阶段。
客户端密码通过环境传递；obd 创建 tenant 的接口要求密码参数，容器进程列表访问须受限。
密码可包含引号与反斜线，但不接受换行符。

`OB_WAIT_ATTEMPTS` 默认 120（每次失败等待 1 秒），`OB_COMMAND_TIMEOUT` 默认 30 秒，
`OB_STOP_TIMEOUT` 默认 10 秒，均接受 1–9999 的整数。每个客户端/obd 命令也有超时，
所以启动总时长还包括各次命令耗时。reconcile 失败会使容器非零退出；TERM/INT 会转发给
启动子进程并有界回收。只有 tenant 与数据库独立查询成功后才写入临时 readiness 标记；
`bash /root/boot/multirag-oceanbase-entrypoint.sh --healthcheck` 检查标记及数据库查询，
不会创建库或改密码。退出时标记移除，重启时也会先清除旧标记。

Linux Docker Engine 应允许容器 `nofile` soft/hard 达到 **655350**（Compose 明确设置）。
部署前可只读核对 `docker info`、Docker daemon/systemd 的 `LimitNOFILE` 与容器内
`ulimit -Sn` / `ulimit -Hn`；宿主进程的 `ulimit` 并不能单独证明容器生效值。
若宿主发行版通过 PAM 管理登录会话限制，管理员可按发行版规范在
`/etc/security/limits.d/` 配置 nofile；Debian/Ubuntu 的 `common-session*` 与 RHEL 系列
的 PAM 路径不同。只有使用 PAM 的会话才会应用 `pam_limits.so`，它不替代 systemd 的
服务限制。变更后重新建立相应会话或按维护计划重启服务，再核对有效限制；
不要盲目追加 PAM 配置或为此重启共享服务。core dump 的启用及大小由运维策略决定，
本 profile 不强制启用无限 core。

macOS/Windows Docker Desktop 的容器运行在 Linux VM 中，主机的 PAM/limits 文件
不控制 VM；应检查 Desktop VM 资源和实际容器限制。此脚本不修改宿主机 PAM、sysctl
或 limits。受控客户端测试仅证明协调与失败语义，真实 OceanBase 启动、存储恢复和
目标平台资源限制仍需在该平台验收。

## 📦 独立镜像部署

`docker-compose-standalone.yml` 用于服务器上只保留 MultiRAG 镜像、一份配置文件和
外部模型的场景。它不依赖仓库的 `configs/`、`entrypoint.sh` 或源码目录。

宿主机与容器的映射契约为：

| 宿主机参数 | 容器内固定路径 | 说明 |
|---|---|---|
| `MULTIRAG_CONFIG_FILE` | `/multirag/configs/service_conf.yaml` | 可指向现有 `service_config.yaml` 或任意文件名 |
| `MULTIRAG_MODEL_DIR` | `/root/.ragdatav` | embedding/rerank 运行时模型根目录 |

示例：

```bash
mkdir -p /opt/multirag /data/multirag/models
cd /opt/multirag

# 放入 docker-compose-standalone.yml 和你现有的 service_config.yaml
MULTIRAG_IMAGE=datav/multirag:latest \
MULTIRAG_CONFIG_FILE=/opt/multirag/service_config.yaml \
MULTIRAG_MODEL_DIR=/data/multirag/models \
DOC_ENGINE=milvus \
STORAGE_IMPL=MINIO \
docker compose -f docker-compose-standalone.yml up -d
```

Compose 通过 `configs` 将配置文件只读挂载，并为容器设置
`SKIP_CONFIG_GENERATE=1`，因此入口脚本不会重新生成或覆盖该文件。容器默认会启动自带
Redis；如果 `service_conf.yaml` 使用外部 Redis，设置 `ENABLE_REDIS=0` 即可关闭容器内 Redis。

> [!IMPORTANT]
> 镜像、`service_conf.yaml` 与数据库迁移必须保持版本兼容。更新镜像时建议同时保存一份对应的
> 配置文件，并先运行 `docker compose config` 检查最终编排。

## 🧠 外部模型目录

主镜像和 build-only 依赖镜像都不再包含 embedding/rerank 模型。宿主机可以使用任意
磁盘路径，但容器内根目录始终是 `/root/.ragdatav`。目录必须按模型 basename 平铺：

```text
${MULTIRAG_MODEL_DIR}/
├── bge-large-zh-v1.5/
├── bge-reranker-v2-m3/
├── bce-embedding-base_v1/
└── bce-reranker-base_v1/
```

只需上传部署实际使用的模型。不要直接把带有 `BAAI/` 和 `maidalun1020/` 中间层的
`huggingface.co/` 根目录挂载进去，因为加载器会直接查找
`/root/.ragdatav/<model-basename>`。

仓库 Compose 和 standalone Compose 都默认使用只读挂载。这可避免 API 和 TaskExecutor
并发下载模型、模型目录无限增长；代价是启动前必须上传完整文件。需要自动下载时，
建议在独立准备机器上运行：

```bash
HF_ENDPOINT=https://hf-mirror.com uv run --script ragflow_deps/download_deps.py \
  --runtime-models-only --runtime-model-dir /data/multirag/models
```

## 🐬 Docker 环境变量

[.env](./.env) 文件包含 Docker 的重要环境变量配置。

### 基础运行配置

- `MULTIRAG_IMAGE`
  主服务镜像引用。未设置时，[仓库版 Compose](./docker-compose.yml) 和
  [macOS Compose](./docker-compose-macos.yml) 默认为 `multirag:latest`，
  [Standalone Compose](./docker-compose-standalone.yml) 默认为 `datav/multirag:latest`。
  可通过 `.env` 或调用 Compose 的环境设置已验证的镜像标签或 digest。
  仓库版 Compose 挂载的 `configs/`、`entrypoint.sh` 和配置模板应与镜像版本配套；
  只分发镜像时使用[独立镜像部署](#-独立镜像部署)。

- `WS`  
  TaskExecutor（任务执行器）的数量。默认值为 `1`。
  
- `PYTHON_BIN`  
  Python 解释器路径。默认值为 `python3`。通常无需修改。

- `STRICT_MODE`  
  是否启用严格模式。`1` 表示启用，`0` 表示禁用。启用后脚本遇到错误会立即退出。默认值为 `0`。

### 开发环境的数据库连接测试

默认情况下，`POST /api/v1/agents/test_db_connection` 只接受解析到公网的数据库主机。
在**隔离的开发环境**里测试本机或内网数据库时，可在 API 进程环境中同时设置
`MULTIRAG_ENV=development` 和 `ALLOW_ANY_HOST=1`，然后重启服务。
使用 Compose 时，在本地覆盖文件中为对应服务设置这两个环境变量并重建容器。
仅设置其中一个不会生效。生产环境请保留默认值 `production` 和 `0`。

开启后，已登录的用户可通过连接测试访问回环地址、IPv4 私网和 IPv6 本地唯一路由地址。
服务仍检查全部 DNS 结果，拒绝链路本地及云元数据地址，固定连接到通过校验的 IP，
只执行连接测试的固定查询。该设置不会改变 SQL 工具、MCP 和其他 URL 的出站限制。
测试结束后移除覆盖并重启服务。

### Admin Server 配置

- `ADMIN_SVR_HTTP_PORT`  
  Admin Server 的 HTTP 端口，用于将容器内的服务暴露到宿主机。默认值为 `8130`。

### Redis 配置

Compose 中的 Valkey 默认使用 `volatile-lru`。达到内存上限时只淘汰设置了过期时间的键，保留共享认证密钥等持久数据。没有可淘汰的键时，写入可能因内存不足失败。请监控 `used_memory`、`evicted_keys` 和写入错误，按工作集调整内存。外部 Redis 的策略由运维方配置。

- `REDIS_CONF_PATH`  
  Redis 配置文件在容器内的路径。默认值为 `/etc/redis/redis.conf`。

- `REDIS_HOST`  
  如果使用外部 Redis，指定 Redis 主机地址。

- `REDIS_PORT`  
  如果使用外部 Redis，指定 Redis 服务端口。默认值为 `6379`。

- `REDIS_PASSWORD`  
  如果使用外部 Redis，指定 Redis 密码。

### Docling 解析器配置

- `USE_DOCLING`  
  是否启用 Docling PDF 解析器。设置为 `true` 启用，`false` 禁用。默认值为 `false`。  
  启用后，容器启动时会自动检测并安装 docling 依赖。

- `DOCLING_VERSION`  
  可选。指定要安装的 Docling 版本。格式示例：  
  - `==1.0.0`（精确版本）
  - `>=1.0.0,<2.0.0`（版本范围）  
  留空则安装最新版本。

### HuggingFace 镜像站点

- `HF_ENDPOINT`  
  HuggingFace 镜像站点 URL。如果您访问 huggingface.co 受限，可配置此项。默认值为 `https://hf-mirror.com`。

### 时区设置

- `TZ`  
  容器的时区设置。默认值为 `Asia/Shanghai`。

### Nginx / Web Server 配置

- `ENABLE_WEBSERVER`  
  Web Server 开关。`1` 启用 Nginx，`0` 禁用。默认值为 `1`。

- `SVR_WEB_HTTP_PORT`  
  Nginx HTTP 端口（对外暴露）。默认值为 `80`。

- `SVR_WEB_HTTPS_PORT`  
  Nginx HTTPS 端口（对外暴露，需配置 SSL 证书）。默认值为 `443`。

### 直连端口配置（兼容模式）

以下端口用于直连后端服务，主要用于调试或兼容旧版客户端。如需关闭直连，在 `docker-compose.yml` 中注释对应端口映射即可。

- `SVR_HTTP_PORT`  
  主服务 API 直连端口。默认值为 `8123`。

- `ADMIN_SVR_HTTP_PORT`  
  管理后台 API 直连端口。默认值为 `8130`。

## 🌐 Nginx 配置

`nginx/` 目录包含 Nginx 反向代理配置文件，用于统一管理 API 路由和静态资源服务。

### 访问方式

服务启动后，支持两种访问方式（平滑过渡设计）：

#### 方式一：通过 Nginx（推荐）

```bash
# HTTP（端口 80）
curl http://your-server/api/v1/auth/login
curl http://your-server/api/v1/admin/users

# HTTPS（端口 443，需配置证书）
curl https://your-server/api/v1/auth/login
```

#### 方式二：直连后端（兼容/调试）

```bash
# 主服务 API（端口 8123）
curl http://your-server:8123/api/v1/auth/login

# 管理后台 API（端口 8130）
curl http://your-server:8130/api/v1/admin/users
```

> [!TIP]
> 如需关闭直连访问，在 `docker-compose.yml` 中注释以下端口映射即可：
> ```yaml
> # - "${SVR_HTTP_PORT:-8123}:8123"       # 主服务 API 直连
> # - "${ADMIN_SVR_HTTP_PORT:-8130}:8130" # 管理后台 API 直连
> ```

### 目录结构

```
nginx/
├── nginx.conf              # Nginx 主配置文件
├── proxy.conf              # 代理通用配置（请求头、超时、缓冲区）
├── multirag.conf.python    # Python HTTP 配置源（默认模式）
├── multirag.conf.golang    # Go HTTP 配置源
├── multirag.conf.hybrid    # Python/Go 分流配置源
├── multirag.conf           # 旧 HTTP 示例；容器中的同名路径是生成目标
└── multirag.https.conf     # Python HTTPS 配置源（需证书）
```

镜像内置前三套配置源。`docker/entrypoint.sh:start_nginx` 按
`API_PROXY_SCHEME=python|go|hybrid` 选择源（缺省为 `python`），复制到
`/etc/nginx/conf.d/multirag.conf`；`nginx.conf` 只 include 这个生成文件。
该目标必须留在容器可写层，不能用宿主文件或只读 ConfigMap 占住。
挂可写宿主文件会被启动时的复制覆盖，挂只读文件会使复制失败。启用 Web Server 时，
站点源缺失、复制失败或 Nginx 无法用 `/etc/nginx/nginx.conf` 启动都会中止入口脚本。
前端单独构建。需要此容器提供静态页面时，将 Web 的 `dist` 目录只读挂载到 `/multirag/web/dist`。

本地覆盖应只读挂到选用模式的源路径。例如 Python 模式：

```yaml
volumes:
  - ./nginx/multirag.conf.python:/etc/nginx/conf.d/multirag.conf.python:ro
```

Go 和 hybrid 分别覆盖 `multirag.conf.golang`、`multirag.conf.hybrid` 同名路径。
Python 源挂载只影响 Python 模式，不会取代其他模式的内置源。
macOS Compose 已启用 Python 源挂载；普通 Compose 的覆盖示例默认注释。

### 开发环境单独启动摄取进程

在项目根目录运行 `API_PROXY_SCHEME=go WS=2 bash docker/launch_backend_service.sh ingestor` 启动两个 Go 摄取进程。
`ingestor` 与 `task_executor` 等价。Go 模式要求已构建的 `bin/multirag_server` 和完整词典，可用 `RAG_DICT_PATH` 指定。单独启动 Go 摄取进程时不会运行 Python 数据库引导。
默认的 `python` 模式和 `hybrid` 模式仍运行 Python 任务进程。`data_sync` 在所有模式下都使用 Python，启动前检查 Python 数据库结构。
本脚本的 `--migrate` 仅用于 Python 数据库。Go 模式请先对独立数据库运行 `bin/multirag_server --api --migrate`。
这些参数只适用于开发启动脚本，容器仍由 `docker/entrypoint.sh` 启动。

### 端口映射

根据 `configs/service_conf.yaml` 配置：

| 服务 | 内部端口 | 路由规则 |
|------|---------|---------|
| 主服务 API | 8123 | `/v1/*`, `/api/*` |
| 管理后台 API | 8130 | `/api/v1/admin/*` |
| 前端静态资源 | - | `/`（预留） |

### 配置文件说明

#### nginx.conf

主配置文件，包含：
- Worker 进程配置（自动检测 CPU 核心数）
- 日志格式定义
- 最大上传文件大小（1024M）
- 引入 `multirag.conf` 站点配置

#### proxy.conf

代理通用配置，被其他配置文件引用：
- 请求头转发（Host, X-Forwarded-For, X-Forwarded-Proto）
- 超时配置（3600s，支持长时间运行的请求）
- 缓冲区配置（适合大文件传输）

#### multirag.conf.python / multirag.conf.golang / multirag.conf.hybrid

HTTP 配置源，均监听端口 80：

- Python 主服务/admin 代理到 8123/8130；Go 模式代理到 8127/8132
- hybrid 按文件中的 location 分流，主服务一般请求仍到 Python 8123
- Gzip 压缩
- 前端静态资源服务（预留）

#### multirag.https.conf

HTTPS 站点配置模板（预留），包含：
- HTTP 到 HTTPS 重定向
- SSL 证书配置占位
- 与 HTTP 版本相同的路由规则

### 启用 HTTPS

以下示例适用于 Python 模式的 Docker 部署；CPU 服务名为 `multirag-cpu`，GPU
为 `multirag-gpu`，macOS Compose 使用 `multirag-cpu`。先确认实际部署文件、服务名、
域名和宿主机端口，再安排变更窗口。下列命令是操作示例，不会由部署自动执行。

#### 1. 准备证书与持久化目录

使用域名对应的 PEM 证书链和私钥：`fullchain.pem` 是服务器证书及中间证书链，
`privkey.pem` 是对应私钥。域名须匹配证书，并通过 DNS 指向部署入口；仅修改
`server_name` 不会签发证书。

证书由现有 CA 或证书管理工具签发。本例将普通 PEM 文件放在宿主机的
`/srv/multirag/tls/`，将站点配置放在 `/srv/multirag/nginx/`；均独立于容器生命周期。
下面是 Linux 上准备文件的示例，`/path/to/issued/` 需替换为真实签发目录：

```bash
sudo install -d -m 700 /srv/multirag/tls
sudo install -d -m 755 /srv/multirag/nginx
sudo install -m 644 /path/to/issued/fullchain.pem /srv/multirag/tls/fullchain.pem
sudo install -m 600 /path/to/issued/privkey.pem /srv/multirag/tls/privkey.pem
# 从仓库 docker/ 目录执行，保留仓库模板供后续对照
sudo install -m 644 nginx/multirag.https.conf /srv/multirag/nginx/multirag.https.conf
```

当前镜像以 root 启动 Nginx；私钥应由 root 持有且只允许所需进程读取，不要以
`chmod 777` 解决读取失败。若自行设置了容器 `user`、rootless Docker 或不同文件共享
权限，需按实际 UID/GID 调整目录遍历和文件读取权限，并通过下述 `nginx -t` 检查。
证书、私钥和部署覆盖文件放在仓库外，不提交到 Git。

#### 2. 修改 HTTPS 配置源并挂载

编辑宿主机 `/srv/multirag/nginx/multirag.https.conf`：

- 将两个 `server_name your-multirag-domain.com` 都替换为实际域名。
- 确认 `ssl_certificate /etc/nginx/ssl/fullchain.pem` 和
  `ssl_certificate_key /etc/nginx/ssl/privkey.pem` 与容器挂载路径一致。
- 此模板将 API/admin 代理到 Python 8123/8130；不提供 Go/hybrid 的 TLS 分流。
- HTTP 重定向默认使用 HTTPS 443；若对外使用非标准端口，须同步修改重定向地址。

在仓库外保存 `/srv/multirag/compose.https.yml`，以下片段与原 Compose 合并。
GPU 部署将键名改为 `multirag-gpu`；原有环境变量和数据卷保留：

```yaml
services:
  multirag-cpu:
    environment:
      API_PROXY_SCHEME: python
      ENABLE_WEBSERVER: "1"
    volumes:
      - type: bind
        source: /srv/multirag/nginx/multirag.https.conf
        target: /etc/nginx/conf.d/multirag.conf.python
        read_only: true
        bind:
          create_host_path: false
      - type: bind
        source: /srv/multirag/tls
        target: /etc/nginx/ssl
        read_only: true
        bind:
          create_host_path: false
```

只读覆盖选中模式的**源文件**，同一容器目标仅保留一个挂载。macOS 原有 Python
HTTP 源挂载也由上面的同目标条目替换。不要挂载生成目标
`/etc/nginx/conf.d/multirag.conf`，也不要修改 `nginx.conf` 的 include；入口脚本会在
每次启动时将选中的源复制到这个可写目标。镜像未内置 HTTPS 模板，需保留宿主配置。
`create_host_path: false` 可让缺文件/目录直接报错，避免误建空目录。

普通和 macOS Compose 已映射容器 80/443，外部端口分别由 `SVR_WEB_HTTP_PORT` /
`SVR_WEB_HTTPS_PORT` 控制。仅镜像的
[`docker-compose-standalone.yml`](docker-compose-standalone.yml) 服务名为 `multirag`，
默认只映射 HTTP；如采用该入口，覆盖文件须改用该服务名，并额外合并
`ports: ["443:443"]`，同时在服务器上准备本节的配置源和证书。

#### 3. 检查后仅重建主服务

下面命令从仓库 `docker/` 目录执行；macOS 替换 `COMPOSE_FILE`，GPU 替换服务名及
profile。若部署另有覆盖文件，检查、应用和回退时均须带上同一组文件和环境参数。

```bash
COMPOSE_FILE=docker-compose.yml
HTTPS_OVERRIDE=/srv/multirag/compose.https.yml
MULTIRAG_SERVICE=multirag-cpu
MULTIRAG_PROFILE=cpu

docker compose -f "$COMPOSE_FILE" -f "$HTTPS_OVERRIDE" --profile "$MULTIRAG_PROFILE" config --quiet
# 一次性容器内检查新源及证书；不运行应用入口，不发布服务端口
# 复制只发生在该临时容器的可写层，不修改正在运行的容器
docker compose -f "$COMPOSE_FILE" -f "$HTTPS_OVERRIDE" --profile "$MULTIRAG_PROFILE" \
  run --rm --no-deps --entrypoint /bin/sh "$MULTIRAG_SERVICE" -c \
  'cp /etc/nginx/conf.d/multirag.conf.python /etc/nginx/conf.d/multirag.conf && nginx -t'
```

两项检查成功后再应用。配置源/挂载变化需要重建选中的应用容器；单纯 `restart`
不会更新 Compose 挂载。重建会短暂中断该容器中的请求与任务，需安排窗口；无需
`compose down` 停止数据库和其他服务：

```bash
docker compose -f "$COMPOSE_FILE" -f "$HTTPS_OVERRIDE" --profile "$MULTIRAG_PROFILE" \
  up -d --no-deps --force-recreate "$MULTIRAG_SERVICE"
docker compose -f "$COMPOSE_FILE" -f "$HTTPS_OVERRIDE" --profile "$MULTIRAG_PROFILE" \
  exec -T "$MULTIRAG_SERVICE" nginx -t
# 使用真实域名和对外端口；不要用 -k 跳过证书校验
curl --fail --show-error https://your-multirag-domain.com/api/v1/system/ping
```

核对证书域名/有效期、HTTP 重定向和端点的业务响应。`nginx -t` 仅验证配置与证书
可加载，不能替代实际 TLS 访问及业务检查。若变更失败，恢复变更前的配置和挂载，
用原 Compose 文件组合仅重建同一主服务；回退到 HTTP 也须先确认入口与访问策略。

#### 4. 续期与重新加载

宿主目录挂载和配置源在容器重建后仍有效；`docker cp` 或仅在容器内编辑生成目标
不能提供这种持久性。续期时更新宿主目录中的完整证书链和私钥，然后先检查再加载：

```bash
docker compose -f "$COMPOSE_FILE" -f "$HTTPS_OVERRIDE" --profile "$MULTIRAG_PROFILE" \
  exec -T "$MULTIRAG_SERVICE" nginx -t && \
docker compose -f "$COMPOSE_FILE" -f "$HTTPS_OVERRIDE" --profile "$MULTIRAG_PROFILE" \
  exec -T "$MULTIRAG_SERVICE" nginx -s reload
```

目录挂载可看到目录内替换后的证书文件；单文件 bind mount 在签发工具原子替换文件
后可能仍指向旧文件，需重建挂载。若使用 Let's Encrypt 的 `live/` 符号链接，不要只
挂载 `live/` 子目录：可将整个 `/etc/letsencrypt` 树只读挂到容器同路径，覆盖链接引用的
`archive/`，并把 Nginx 证书路径改为真实域名的 `live/...` 路径；或由续期流程把普通
PEM 文件同步到本例的专用目录。保持私钥权限，成功 reload 后再验证外部证书已更新。
修改站点**配置源**内容后，需按步骤 3 重新检查并重建容器，入口脚本才会更新生成目标。

### 自定义配置

如需修改上传文件大小限制，编辑 `nginx/nginx.conf`：

```nginx
# 修改此值（默认 1024M）
client_max_body_size 2048M;
```

同时确保 `configs/service_conf.yaml` 中的相关配置保持一致。

## 🧠 TEI 服务配置

TEI (Text Embeddings Inference) 是 HuggingFace 提供的高性能 embedding 推理服务。通过 Docker Compose 的 profiles 机制，可以将 TEI 作为独立容器部署，实现微服务架构。

### 架构说明

```
┌────────────────────────────────────┐      HTTP API     ┌──────────────────────────────────────┐
│  Container: multirag               │ ──────────────▶   │  Container: tei-cpu/tei-gpu          │
│  Image: multirag:latest            │                   │  Image: text-embeddings-inference    │
│                                    │   POST /embed     │                                      │
│  轻量级镜像，不含模型权重              │   {inputs: [...]} │  独立 embedding 服务                  │
│  通过 HTTP 调用 TEI 服务             │                   │  加载指定的 embedding 模型             │
│                                    │  ◀─────────────── │                                      │
│                                    │   embeddings      │                                      │
└────────────────────────────────────┘                   └──────────────────────────────────────┘
```

### TEI 环境变量

| 变量名 | 默认值 | 说明 |
|--------|--------|------|
| `DEVICE` | `cpu` | 设备类型：`cpu` 或 `gpu` |
| `COMPOSE_PROFILES` | `${DEVICE}` | Docker Compose profiles，启用 TEI 需追加 `,tei-cpu` 或 `,tei-gpu` |
| `TEI_IMAGE_CPU` | `ghcr.io/huggingface/text-embeddings-inference:cpu-1.8` | TEI CPU 版本镜像 |
| `TEI_IMAGE_GPU` | `ghcr.io/huggingface/text-embeddings-inference:1.8` | TEI GPU 版本镜像 |
| `TEI_PORT` | `6380` | TEI 服务端口（映射到宿主机） |
| `TEI_MODEL` | `BAAI/bge-small-en-v1.5` | 使用的 embedding 模型 |
| `TEI_MODEL_CACHE` | `~/.cache/huggingface` | 模型缓存目录 |
| `HF_ENDPOINT` | `https://hf-mirror.com` | HuggingFace 镜像站点 |

### 推荐模型

| 模型名称 | 最大 Tokens | 语言 | 说明 |
|----------|-------------|------|------|
| `BAAI/bge-small-en-v1.5` | 512 | 英文 | 小型模型，适合快速测试 |
| `BAAI/bge-m3` | 8192 | 多语言 | 支持中英文，推荐生产使用 |
| `Qwen/Qwen3-Embedding-0.6B` | 32768 | 多语言 | 支持超长文本 |

### 启用 TEI 服务

1. **进入 `docker` 目录**：
   ```bash
   cd docker
   ```

2. **编辑 `.env` 文件启用 TEI**：
   ```bash
   # CPU 模式 + TEI
   DEVICE=cpu
   COMPOSE_PROFILES=cpu,tei-cpu
   TEI_MODEL=BAAI/bge-m3
   
   # 或 GPU 模式 + TEI
   # DEVICE=gpu
   # COMPOSE_PROFILES=gpu,tei-gpu
   ```

3. **启动服务**：
   ```bash
   docker compose up -d
   ```

4. **验证 TEI 服务**：
   ```bash
   # 查看容器状态
   docker ps --format "table {{.Names}}\t{{.Status}}\t{{.Ports}}"
   
   # 测试 TEI 服务
   curl -X POST http://localhost:6380/embed \
     -H "Content-Type: application/json" \
     -d '{"inputs": "Hello world"}'
   ```

### Profiles 组合说明

> [!TIP]
> **必需服务**（postgres、redis、minio）会**自动启动**，无需在 COMPOSE_PROFILES 中指定。

| COMPOSE_PROFILES | 启动的容器 | 说明 |
|------------------|-----------|------|
| `cpu` | postgres, redis, minio, multirag-cpu | 最小化部署（4个容器） |
| `gpu` | postgres, redis, minio, multirag-gpu | GPU 模式最小化部署 |
| `cpu,milvus` | 上述 + milvus-etcd, milvus-minio, milvus-standalone | 加上 Milvus（7个容器） |
| `cpu,milvus,tei-cpu` | 上述 + tei-cpu | 完整部署（8个容器） |
| `cpu,elasticsearch` | postgres, redis, minio, multirag-cpu, es01 | 使用 Elasticsearch |
| `gpu,milvus,tei-gpu` | GPU 版本完整部署 | GPU 模式 |

> [!NOTE]
> TEI 服务首次启动时会自动从 HuggingFace 下载模型，可能需要几分钟时间。
> 如果下载缓慢，请确保配置了 `HF_ENDPOINT` 使用国内镜像站点。

### macOS (Apple Silicon) 专用配置

由于 TEI 只有 x86_64 版本，Apple Silicon Mac 需要使用专用配置文件：

```bash
# 使用 macOS 专用配置
docker compose -f docker-compose-macos.yml up -d

# 启用 TEI 服务
docker compose -f docker-compose-macos.yml --profile tei up -d
```

**前提条件**：
1. Docker Desktop 设置中启用 **"Use Rosetta for x86_64/amd64 emulation on Apple Silicon"**
2. 或使用 OrbStack 并选择 x86-64 (emulated) 架构

**性能说明**：
- 通过 Rosetta 2 模拟运行，性能约为原生的 50-70%
- 适合开发测试，生产环境建议使用 Linux x86_64 服务器

## 🐋 启动选项

MultiRAG 支持通过命令行参数灵活控制启动哪些组件。

### 可用的命令行参数

| 参数 | 说明 |
|-----|------|
| `--disable-redis` | 不启动内置 Redis |
| `--disable-server` | 不启动 API Server |
| `--disable-taskexecutor` | 不启动 TaskExecutor |
| `--disable-webserver` | 不启动 Nginx（Web Server） |
| `--enable-adminserver` | 启动 Admin Server（默认不启动） |
| `--workers=<num>` | 指定 TaskExecutor 数量（覆盖 `WS` 环境变量） |
| `--consumer-no-beg=<num>` | 消费者 ID 起始编号（包含） |
| `--consumer-no-end=<num>` | 消费者 ID 结束编号（不包含） |
| `--host-id=<string>` | 手动指定 HOST_ID |
| `-h` 或 `--help` | 显示帮助信息 |

### 在 docker-compose.yml 中配置

通过修改 `docker-compose.yml` 中的 `command` 字段来配置启动参数：

#### 默认启动（Redis + API Server + TaskExecutor）
```yaml
command: []
```

#### 启用 Admin Server
```yaml
command:
  - --enable-adminserver
```

#### 只启动 Admin Server 和 Redis
```yaml
command:
  - --enable-adminserver
  - --disable-server
  - --disable-taskexecutor
```

#### 自定义 TaskExecutor 数量
```yaml
command:
  - --workers=4
  - --enable-adminserver
```

#### 指定消费者 ID 区间
```yaml
command:
  - --consumer-no-beg=0
  - --consumer-no-end=10
```

## 📋 使用示例

### 🚀 快速启动

#### 方式一：使用环境变量（推荐）

```bash
cd docker

# 1. 编辑 .env 配置 COMPOSE_PROFILES
# 例如：COMPOSE_PROFILES=cpu  或  COMPOSE_PROFILES=cpu,milvus,tei-cpu

# 2. 启动服务（自动启动 postgres + redis + minio + 指定的 profile 服务）
docker compose up -d
```

#### 方式二：命令行指定 profile

```bash
cd docker

# 最小化部署（自动启动 postgres + redis + minio + multirag）
docker compose --profile cpu up -d

# 加上 Milvus 向量数据库
docker compose --profile cpu --profile milvus up -d

# 加上 TEI Embedding 服务
docker compose --profile cpu --profile milvus --profile tei-cpu up -d

# GPU 模式
docker compose --profile gpu --profile milvus --profile tei-gpu up -d
```

#### 方式三：从项目根目录运行

```bash
docker compose -f docker/docker-compose.yml --profile cpu up -d
```

> [!NOTE]
> **必需服务**（postgres、redis、minio）会**自动启动**，无需指定 profile。
> 只需要指定主服务（cpu/gpu）和可选的向量数据库、搜索引擎等服务的 profile。

### 📊 查看日志

```bash
cd docker

# 查看主服务日志（compose 认服务名 multirag-cpu / multirag-gpu）
docker compose logs -f multirag-cpu

# 也可以用容器名（docker 命令认容器名 multirag）
docker logs -f multirag --tail 100

# 查看 TEI 服务日志（如果启用）
docker compose logs -f tei-cpu
```

> [!IMPORTANT]
> **服务名 ≠ 容器名**：`docker compose` 系列命令用**服务名**（`multirag-cpu`、`postgres`、`redis`…），
> `docker logs` / `docker exec` / `docker inspect` 用**容器名**（`multirag`、`multirag-postgres`…）。
> 对 compose 传容器名会报 `no such service: multirag`。

### 🔄 重启服务

```bash
cd docker

# 全部重启
docker compose restart

# 只重启主服务（依赖起来晚于主服务时最常用）
docker compose restart multirag-cpu
```

### 🛑 停止服务

```bash
cd docker
docker compose down
```

### 🔁 主机重启与自动恢复

所有服务均为 `restart: unless-stopped`，**主机重启后自动拉起，无需手动操作**。

| 场景 | `unless-stopped` 的行为 |
|---|---|
| 容器崩溃（非零退出） | 自动重启 |
| 主机 / Docker 守护进程重启 | **自动拉起** |
| 人为 `docker compose stop` | 保持停止（尊重人为操作） |

> [!WARNING]
> 早期的 `docker-compose-base.yml` 用的是 `restart: on-failure`，它**只覆盖非零退出**。
> 主机重启时守护进程对容器做的是清洁停止（退出码 0），基础服务因此不会被拉起；
> 而主服务本就是 `unless-stopped`，会起来并对着不存在的依赖栈停在 unhealthy——
> 表现就是每次重启都得手动跑一遍 `docker compose up -d`。
> 排查用 `docker inspect <容器名> --format '{{.HostConfig.RestartPolicy.Name}}'`，
> 若仍是 `on-failure`，更新 compose 后重建容器，或对运行中的容器就地改：
> `docker update --restart=unless-stopped <容器名>`。

**手动兜底**（容器被删除、或上次是人为 stop 的，这两种 `unless-stopped` 管不到）：

```bash
cd docker && docker compose up -d
```

**开机自动执行上面这条**（可选，把上述两种情况也兜住）：

```bash
sudo tee /etc/systemd/system/multirag.service > /dev/null <<'EOF'
[Unit]
Description=MultiRAG docker compose stack
Requires=docker.service
After=docker.service network-online.target
Wants=network-online.target

[Service]
Type=oneshot
RemainAfterExit=yes
WorkingDirectory=/path/to/multirag/docker
ExecStart=/usr/bin/docker compose up -d
TimeoutStartSec=0

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload && sudo systemctl enable multirag.service
```

**验证恢复情况**：

```bash
docker ps -a --format '{{.Names}}\t{{.Status}}' | sort
curl -s localhost/api/v1/system/healthz
```

判读：compose 管理的容器应全部 `healthy`；沙箱执行器派生的 `sandbox_python_0` /
`sandbox_nodejs_0` 没有健康检查，显示 `Up` 即正常。healthz 里
`db` / `db_pool` / `redis` / `doc_engine` / `storage` 为 `ok` 即服务可用
（`chat` 取决于是否配置了 `user_default_llm.factory`，未配置时为 `nok`，不影响其他功能）。

### 🔧 使用外部 Redis

如果您已有 Redis 服务，可以配置 MultiRAG 使用外部 Redis：

1. 在 `.env` 中配置：
   ```bash
   REDIS_HOST=your-redis-host
   REDIS_PORT=6379
   REDIS_PASSWORD=your-password
   ```

2. 在 `docker-compose.yml` 中添加启动参数：
   ```yaml
   command:
     - --disable-redis
   ```

3. 重新启动服务：
   ```bash
   docker compose down
   docker compose up -d
   ```

### 📄 启用 Docling 解析器

Docling 是一个高级的 PDF 解析器，支持复杂文档的解析。

1. 在 `.env` 中配置：
   ```bash
   USE_DOCLING=true
   DOCLING_VERSION==1.0.0  # 可选，指定版本
   ```

2. 启动服务：
   ```bash
   docker compose up -d
   ```

3. 查看安装日志：
   ```bash
   docker compose logs multirag-cpu | grep docling
   ```

> [!TIP]
> 首次启用 Docling 时，容器启动可能会稍慢，因为需要下载并安装 docling 及其依赖。

### 🧠 启用 TEI Embedding 服务

TEI 提供独立的高性能 embedding 服务，适合需要大量向量化的场景。

1. 进入 `docker` 目录：
   ```bash
   cd docker
   cp env.template .env
   ```

2. 在 `.env` 中配置：
   ```bash
   # 设备类型
   DEVICE=cpu
   
   # 启用 TEI 服务
   COMPOSE_PROFILES=cpu,tei-cpu
   
   # 选择模型（推荐 bge-m3 支持中英文）
   TEI_MODEL=BAAI/bge-m3
   
   # 国内用户使用镜像站点
   HF_ENDPOINT=https://hf-mirror.com
   ```

3. 启动服务：
   ```bash
   docker compose up -d
   ```

4. 查看容器状态：
   ```bash
   docker ps
   # 应该看到两个容器：multirag 和 tei-cpu
   ```

5. 测试 TEI 服务：
   ```bash
   curl -X POST http://localhost:6380/embed \
     -H "Content-Type: application/json" \
     -d '{"inputs": "这是一段测试文本"}'
   ```

6. 查看 TEI 日志：
   ```bash
   docker compose logs tei-cpu
   ```

> [!TIP]
> - TEI 首次启动需要下载模型，请耐心等待
> - 使用 `docker compose logs -f tei-cpu` 可以实时查看下载进度
> - 模型会缓存到 `TEI_MODEL_CACHE` 目录，下次启动无需重新下载

#### GPU 模式启用 TEI

如果有 NVIDIA GPU，可以使用 GPU 版本获得更好的性能：

```bash
# .env 配置
DEVICE=gpu
COMPOSE_PROFILES=gpu,tei-gpu
TEI_MODEL=BAAI/bge-m3
```

```bash
# 启动
docker compose up -d

# 验证 GPU 使用
docker exec tei-gpu nvidia-smi
```

### 🔨 重新构建镜像

修改代码或 Dockerfile 后，从仓库根目录运行 `bash scripts/build_docker_image.sh multirag:latest`。
脚本先用 `uv run --script ragflow_deps/download_deps.py` 下载资源，再以
`ragflow_deps/` 为构建上下文生成依赖镜像，最后构建并验证主镜像。
首次构建或更新依赖时需要执行完整流程。

构建脚本默认从 Gitee 拉取公开的 Infinity 资源。如镜像源需要鉴权，可通过受管环境变量
`GITEE_TOKEN` 提供只读令牌。脚本仅向主镜像构建传递 BuildKit 密钥，资源下载步骤从
`/run/secrets/gitee_token` 读取。手动构建时可加
`--build-arg NEED_MIRROR=1 --secret id=gitee_token,env=GITEE_TOKEN`。
不要把令牌拼入 URL 或构建参数。未配置时仍可匿名访问，`NEED_MIRROR=0` 走 GitHub。

主镜像使用 `Dockerfile.dockerignore` 收敛构建上下文；日志、运行数据、测试结果和
本地编译产物不会传入构建器。`bin`、`mirror` 仍是所需输入。
构建脚本从当前检出读取版本号。手动构建时，普通检出可用只读挂载的 `.git` 生成版本号。
在 linked worktree 中运行下方主镜像命令时，加上
`--build-arg MULTIRAG_VERSION="$(git describe --tags --match='v*' --first-parent --always)"`。
生产镜像从构建阶段复制 `/multirag/VERSION`，不包含 Git 仓库。
Redis 在独立阶段编译，Python 扩展的编译器和头文件只安装在 builder 阶段。
运行阶段保留对应共享库、Redis 程序，以及 worker 启动使用的 pkg-config/jemalloc。
`scripts/build_docker_image.sh` 在完整镜像构建后检查这些运行依赖和编译器隔离。

```bash
# 已下载资源时可从项目根目录分步构建，依赖镜像标签与 Dockerfile 的默认值保持一致
docker build --platform linux/amd64 -f ragflow_deps/Dockerfile \
  -t multirag_deps:uv0.13.10-tika3.3.0-stagehand3.7.2 ragflow_deps
docker build --platform linux/amd64 -t multirag:latest .

# 然后重启服务
cd docker
docker-compose down
docker-compose up -d
```

### 🐛 调试模式

查看容器内的环境变量：

```bash
docker exec multirag env | grep -E 'USE_DOCLING|WS|ADMIN_SVR'
```

进入容器调试：

```bash
docker exec -it multirag bash
```

### 📦 多实例部署

使用消费者 ID 区间部署多个 TaskExecutor 实例：

**实例 1 (处理 ID 0-5):**
```yaml
command:
  - --consumer-no-beg=0
  - --consumer-no-end=5
  - --disable-server
```

**实例 2 (处理 ID 5-10):**
```yaml
command:
  - --consumer-no-beg=5
  - --consumer-no-end=10
  - --disable-server
```

> [!IMPORTANT]
> - 确保不同实例的消费者 ID 区间不重叠
> - 只需要一个实例启动 API Server
> - 所有实例应连接到同一个 Redis 和数据库
