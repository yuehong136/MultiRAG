# 数据库 schema、升级与恢复

本指南说明 MultiRAG Python 后端的 schema 升级、数据库服务换版和恢复边界。
实际操作前应核对目标 checkout、镜像、迁移文件和应用连接。生产停写、迁移或恢复
需针对具体环境安排。Docker 存量部署请先看[双服务升级步骤](#升级到-postgresql-19-和-valkey-922)。

## 三类不同的工作

| 工作 | 范围 | 本仓入口与限制 |
|---|---|---|
| schema 升级 | 表、列、类型、索引、约束及迁移版本 | [模型与升级函数](../api/db/db_models.py)、[Alembic 配置](../alembic.ini)、[迁移目录](../configs/alembic/versions/)；只执行已编写的迁移 |
| 业务数据迁移 | ID、模型引用、默认值及历史业务记录转换 | 部分 Alembic revision 和 [数据初始化](../api/db/init_data.py) 包含数据写入；没有覆盖全部历史版本和业务数据的统一迁移工具 |
| 备份与恢复 | SQL、文件对象、索引、队列及解密所需材料 | [迁移脚本](../docker/migration.sh) 提供 PostgreSQL 与 Valkey 迁移、同版本六卷归档两种路径。其他存储、配置和密钥需要独立备份 |

软件版本、Git SHA、Alembic revision 和实际 schema 应分别记录。达到迁移 `head`
不代表数据已全部转换、索引与对象一致或生产业务已经验收。

## 启动会自动做什么

应用表使用 `usr_ai` schema，版本记录为 `usr_ai.alembic_version`。
普通启动仅检查版本是否处于当前 head、模型对应的表是否齐全。检查失败时先确认目标库和备份，
再由单个实例执行 `uv run --no-sync python -m api.db.schema_bootstrap --migrate`。也可在
`python -m api.multirag_server` 或开发启动器命令中加 `--migrate`。
显式迁移时，[schema 引导](../api/db/schema_bootstrap.py) 根据该 schema 是否存在表区分两条路径。

1. **空 schema**：`init_database_tables()` 按当前模型和外键依赖顺序建表，随后
   `upgrade_database_tables(is_fresh_install=True)` 在没有 revision 时 stamp 到 head。
   stamp 只登记版本，历史迁移没有执行；根迁移是列补丁，不能把空库直接
   `alembic upgrade head` 当作完整建库流程。
2. **存量 schema**：先 `upgrade_database_tables(is_fresh_install=False)` 执行迁移到
   head，再 `init_database_tables()` 补建缺失的模型表。已存在表由建表函数跳过，
   字段和约束变化依赖迁移文件，不会仅因改了模型而自动同步。

`usr_ai` 必须预先存在；建表函数不负责创建 schema。仓库的
[PostgreSQL 初始化 SQL](../docker/postgres/init.sql) 创建 schema 并授权给 `usr_ai` 角色，
由 Compose 的 PostgreSQL 服务挂载到初始化目录。已有数据目录、外置数据库或不同角色
不能仅靠再次启动容器获得该初始化，需核对真实 schema 和权限。
schema 缺失或连接检查失败时，建表函数抛错并阻断启动；仍需同时读回真实 schema、
迁移版本和业务记录，不能仅以“初始化完成”日志判定数据迁移完整。

[API 进程入口](../api/multirag_server.py) 在开始 serving 前调用 schema 引导，再调用
`init_web_data()`；后者刷新模型厂商和模型目录，并包含历史名称、模型引用等修复。
其中若干 service 自行提交事务，部分模型目录保存失败会 rollback 后记录警告，
不能把整个启动看作一个原子数据迁移事务。应同时核对日志和实际业务记录。
`uv run python -m api.db.init_data` 也会引导 schema 并写入默认数据，不是只读诊断命令。
直接使用其他 ASGI 启动方式时，应检查是否经过上述进程入口，不能假定导入 `app`
就完成了同样的迁移。

[容器入口](../docker/entrypoint.sh) 在拉起子进程前执行相同的检查。仓库的 Compose 配置在
应用服务上显式传入 `--migrate`，保留单实例安装时的初始化行为。多副本部署请先单独迁移，
再从各副本的 command 移除此参数。即使设置 `--disable-server`，检查或迁移失败也会阻止
admin、同步服务和 worker 启动。API 进程会再次检查结构并初始化默认数据。
`SKIP_CONFIG_GENERATE` 只控制配置生成，`MULTIRAG_RENDER_CONFIG_ONLY` 只生成配置后退出，
均不能用作正常运行服务时的迁移开关。

初始化耗时可能延后监听和健康检查。应在演练中测量耗时、锁等待与失败行为，再调整部署
启动预算；本仓没有统一的“十分钟内完成”保证，也不能通过单纯延长健康检查掩盖迁移失败。

## 升级前的只读核对

升级到 `7b4012ed637a` 前，按租户检查有效知识库是否存在忽略大小写的同名记录。

```sql
SELECT tenant_id, lower(name), count(*)
FROM usr_ai.t_ai_knowledgebases
WHERE status = '1'
GROUP BY tenant_id, lower(name)
HAVING count(*) > 1;
```

有结果时，先由业务负责人核对各库引用，确认并逐一改名。迁移报告冲突组数后停止，
不会自动重命名或删除记录。退回上一版本只移除唯一索引，不会撤销业务改名。

升级到 [`1af397d0be25`](../configs/alembic/versions/flatten_dataset_settings.py) 前，先完成或取消旧 Wiki 任务，暂停配置写入与解析任务，备份知识库和文档的 `parser_config`。可在备份副本上统计影响范围。

```sql
SELECT 'knowledgebases' AS source, count(*) FROM usr_ai.t_ai_knowledgebases
WHERE parser_config ? 'ext' OR (parser_config->'raptor') ? 'ext'
UNION ALL
SELECT 'documents', count(*) FROM usr_ai.t_ai_documents
WHERE parser_config ? 'ext' OR (parser_config->'raptor') ? 'ext';
```

迁移沿用升级前实际生效的值。编译组以显式选择为准，空列表也生效。RAPTOR 的建树方式、聚类方法和两项 PSI 参数取旧执行器使用的值，覆盖建库时填充的默认值。迁移只提升这五个字段，插件的其他数据原样保留，不参与配置解析。升级后，Web、API 和解析进程需共同切换到直接字段。读回一份知识库和一份文档快照核对设置，再恢复写入。回退迁移会把 PSI 参数放回旧执行器读取的位置。要精确还原原始 JSON，使用升级前备份。

先确认源版本、目标版本、数据库主机/库名/角色、当前 schema、实际存储后端和所有写入者，
记录脱敏结果。不要打印数据库 URL、密码、API key 或密钥。

在目标仓库根目录，以下命令只读取 Git 和迁移文件，不连接业务数据库：

```bash
git status --short
git rev-parse HEAD
git describe --tags --match='v*' --first-parent --always
uv run --no-sync alembic heads
uv run --no-sync alembic history
```

运行镜像还需记录镜像标识及其 `VERSION` 文件；[版本函数](../common/versions.py) 优先读取
`VERSION`，缺失时才使用 Git 描述。版本标签不能代替逐 revision 审核。检查当前 revision
到目标 head 之间的升级和降级函数，特别留意删除、重命名、类型转换、唯一约束、回填和
不可逆的数据变更。多个 head、未知 revision、已有表却无版本记录都应先调查，不能用
`stamp head` 消除不确定性。

数据库连接来源必须分清：

- 应用引擎由 `api/db/db_models.py` 经 `DB_TYPE`（默认 `postgresql`）和
  `common/config_utils.py:decrypt_database_config()` 读取对应 section；文件覆盖来自
  `service_conf.yaml`、`local.service_conf.yaml` 和 `MULTIRAG_CONFIG_OVERLAY_FILE`，按顶层
  section 整体替换。进程启动前设好的 `MULTIRAG_<SECTION>__<FIELD>` 环境变量优先于文件，
  核对目标时要连同 shell 和容器环境里的 `MULTIRAG_POSTGRESQL__*` 一起看。
- Alembic CLI 的 [env.py](../configs/alembic/env.py) 优先使用
  `ALEMBIC_DATABASE_URL`；未设置时，当前 ini 的占位 URL 会使 CLI 回用应用引擎。
  调用方传入 SQLAlchemy connection 时以该 connection 为准。**启动引导使用应用引擎，
  不受 `ALEMBIC_DATABASE_URL` 重定向。**

确认连接目标并通过受控渠道注入 URL，且将其导出给子进程后，才运行以下数据库检查；本文不要求连接生产。
没有显式 URL 时不要直接复制执行：

```bash
: "${ALEMBIC_DATABASE_URL:?请先注入已核对目标的数据库 URL}"
export ALEMBIC_DATABASE_URL
uv run --no-sync alembic current
```

也可在已核对目标的 PostgreSQL SQL 会话中使用只读事务记录环境：

```sql
BEGIN READ ONLY;
SELECT current_database(), current_user, current_setting('server_version'),
       current_setting('search_path');
SELECT to_regnamespace('usr_ai'), to_regclass('usr_ai.alembic_version');
SELECT table_name FROM information_schema.tables
 WHERE table_schema = 'usr_ai' ORDER BY table_name;
COMMIT;
```

只有版本表存在时，另在只读事务中查询
`SELECT version_num FROM usr_ai.alembic_version;`。结合目标迁移逐表核对列、类型、默认值、
索引和约束；必要时保存受影响表的精确计数、ID/引用关系以及对象和索引的对应清单。
SQL 会话与 Alembic 必须确认是同一库，不能用另一实例的检查结果代替。

## 备份对象与当前恢复能力

备份清单应同时覆盖：

- PostgreSQL 业务记录、schema、revision，以及恢复所需角色/权限；
- 当前对象存储的文件字节及其 SQL 登记，文档索引的切片、向量和父子关系；
- Redis 中实际需要恢复的任务流/队列与运行状态；恢复旧队列前判断是否会重复执行；
- 生效配置、镜像/代码版本、模型配置，以及独立保管的解密密钥和历史 key ring。
  Channel 主密钥的分发及丢失后果见 [Docker 文档](../docker/README.md)；其他密钥按实际
  加密配置另行核对。凭据材料不能入库或写入公开报告。

## 升级到 PostgreSQL 19 和 Valkey 9.2.2

[基础 Compose](../docker/docker-compose-base.yml) 使用 `postgres:19.0-alpine` 和
`valkey/valkey:9.2.2`，服务名仍为 `postgres`、`redis`。新安装可直接启动。
**存量环境先迁移再启动新版**。直接 `up` 会创建空卷，应用可能在空库初始化。

| 服务 | 旧卷后缀与挂载点 | 新卷后缀与挂载点 |
|---|---|---|
| PostgreSQL | `postgres_data` → `/var/lib/postgresql/data` | `postgres19_data` → `/var/lib/postgresql` |
| Valkey | `redis_data` → `/data` | `valkey9_data` → `/data` |

[官方镜像](https://hub.docker.com/_/postgres)在 PostgreSQL 18 起改变目录布局。
19 的默认 `PGDATA` 是 `/var/lib/postgresql/19/docker`。按
[PostgreSQL 跨大版本升级说明](https://www.postgresql.org/docs/19/upgrading.html)
进行逻辑导出和恢复，旧物理卷、旧 tar 均不能直接挂到 19。

### 确认范围和停写

1. 核对当前 Compose 项目、实际容器、挂载、镜像 ID、端口和应用生效的数据库连接。
   从应用连接读回 `current_database()`、`current_user`、`version()`、revision 和关键表计数。
   宿主机可能同时运行 PostgreSQL 和空的 Docker 数据库。记录 Valkey 的逻辑库、键数、
   TTL、流长度、消费组进度、待确认消息和内存占用。新实例仍采用 128 MB 和
   `allkeys-lru`，预先确认容量足够，避免载入或写入时淘汰任务。
2. 此流程适用于单个已有 `usr_ai.alembic_version` 的 MultiRAG 库和独立 Valkey 8/9.2
   主节点。恢复使用 `--no-owner --no-acl`，对象归目标 `POSTGRES_USER` 所有。
   多库、多角色、自定义权限、表空间、额外扩展、复制、集群或 AOF 需要另行设计和验证。
   自行备份数据库角色和授权。仅恢复来源可信的归档。
3. 保留旧镜像、旧版 Docker 目录、环境覆盖、应用配置与密钥。确认磁盘可同时容纳新旧卷和备份。
   先在隔离项目演练，显式覆盖固定容器名、端口、网络和外部配置。使用 Python 3、Docker Compose v2，
   从仓库根目录执行。所有命令使用同一项目名。若有本地覆盖，向迁移脚本和新版 Compose
   导出同一组目标变量，特别是 `POSTGRES_USER`、`POSTGRES_DBNAME` 和 `POSTGRES_PASSWORD`。
4. 停止收新请求，排空任务并暂停所有 API、执行器、网关、调度和其他写入者。确认无在途写入。
   此时先保持旧数据库和 Valkey 在线。两个快照按顺序生成，脚本无法替你停写。

### 导出、恢复和切换

以下 Bash 示例要求 `old_docker` 指向保留的旧版 Docker 目录，含旧 `.env` 和
`postgres/init.sql`。在维护窗口前获取镜像，记录旧镜像 ID，避免浮动标签被替换。
`backup` 指向私有父目录下尚未创建的子目录。若新旧版本使用不同环境覆盖，分别在
`old`、`new` 中显式指定；不要让目标环境变量覆盖旧配置。

```bash
set -euo pipefail
umask 077
: "${project:?设置已核对的 Compose 项目名}"
: "${old_docker:?设置旧版 docker 目录的绝对路径}"
: "${backup:?设置本次备份目录的绝对路径}"
export COMPOSE_REMOVE_ORPHANS=0
old=(docker compose -p "$project" --env-file "$old_docker/.env" -f "$old_docker/docker-compose-base.yml")
new=(docker compose -p "$project" -f docker/docker-compose-base.yml)
"${new[@]}" pull postgres redis

# 停写后只执行一种导出。默认使用旧 Compose postgres 容器中的 POSTGRES_DB。
# 外部库先用相应版本的 pg_dump -Fc -w -f /private/app.dump 备份实际业务库，
# 再设置 postgres_dump=/private/app.dump。凭据由连接环境或密码文件提供。
export_cmd=(bash docker/migration.sh -p "$project" export-stores "$backup")
if [ -n "${postgres_dump:-}" ]; then
  export_cmd+=(--postgres-dump "$postgres_dump")
fi
"${export_cmd[@]}"
bash docker/migration.sh -p "$project" prepare-stores "$backup"

# 确认输出的数据库版本和源 revision 正确，原写入者仍已停止。
"${old[@]}" stop postgres redis
"${new[@]}" up -d --no-deps --no-build --pull never --wait postgres redis
"${new[@]}" exec -T postgres sh -ec 'psql -XAt -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "SHOW server_version; SHOW data_directory; SELECT version_num FROM usr_ai.alembic_version"'
"${new[@]}" exec -T redis sh -ec '
  if [ -n "$REDIS_PASSWORD" ]; then export REDISCLI_AUTH="$REDIS_PASSWORD"; fi
  valkey-cli INFO server | grep "^valkey_version:"
  valkey-cli INFO keyspace
'
```

- `export-stores` 按项目和服务标签定位正在运行的旧容器。它导出一个 custom 格式
  `postgres.dump`，执行阻塞式 `SAVE` 并复制 `/data/dump.rdb` 为 `valkey.rdb`，生成
  `SHA256.json`。另存一份校验清单并保护备份目录。失败后使用新目录重新导出。
- `prepare-stores` 校验摘要和文件头，拒绝复用任一目标卷。在无网络的临时容器内用
  `valkey-check-rdb` 检查 RDB，用 `pg_restore --single-transaction --exit-on-error`
  恢复到新集群，读取版本和 revision，执行 `ANALYZE` 并正常关闭。它不会启动业务或替你
  执行 Alembic。若曾误启动新版，先保全并检查已有卷，另选干净的演练目标。
- 宿主机已有 PostgreSQL 时，可设置 `EXPOSE_POSTGRES_PORT=127.0.0.1:55432`，
  同步调整宿主机应用的 `postgresql.port`、用户、密码、库名。容器间仍走
  `postgres:5432` 和 `redis:6379`。把本地变量保存在未跟踪的受限文件中，后续每次
  Compose 操作都传入同样的覆盖，例如 `--env-file docker/.env --env-file docker/.env.local`。
- **恢复写入前**，逐表比对行数、内容摘要、序列、索引有效性，核对每个逻辑库的值、
  到期时间、消费组、待确认消息和淘汰计数。允许有证据的自然过期。按下节核实应用
  连接并执行 schema 升级，再检查 revision 和受影响数据。只启一个 API 实例，检查
  `/api/v1/system/healthz`、匿名鉴权、实际数据库连接及执行器心跳，再逐步恢复业务。

### 回滚到旧服务

若尚未切换，保留原服务和旧连接配置即可。若已切换且**尚未接受新写入**，保持应用停写，
先保存失败现场，复核旧卷仍在，确认旧配置指向原来的端口和镜像。使用前述 Bash 变量：

```bash
docker volume inspect "${project}_postgres_data" "${project}_redis_data" >/dev/null
"${new[@]}" stop postgres redis
# 在此恢复原环境覆盖和旧应用连接配置，确认 old 使用旧版镜像。
"${old[@]}" up -d --no-deps --no-build --pull never --wait postgres redis
```

原库为外部 PostgreSQL 时恢复到原连接，旧项目未运行 `postgres` 时只检查旧 Valkey 卷、
拉起旧 `redis`。复核版本、源 revision、表数据、队列进度和身份鉴权，恢复匹配的旧应用。
不要运行 `down -v`、删除旧卷、将新卷挂给旧镜像或将新版快照直接交给旧 Valkey。
[Valkey 9.2.2](https://github.com/valkey-io/valkey/blob/9.2.2/src/rdb.h)
写出的 `VALKEY081` 在 8.1.5 的回退演练中无法载入，回退必须保留旧 RDB 或旧卷。

**已有新写入时**，重新停写并保存新库、队列和外部存储的同一时间点副本。先核对增量、
任务重放和幂等性，演练数据补偿或向前修复。直接恢复旧卷会丢失新数据，也可能重复执行任务。

## 同版本离线整卷备份

`backup` / `restore` 仅用于同布局、同服务版本的离线恢复。脚本按 `-p` 拼接卷名，
默认项目名为 `docker`，不解析 profile 或实际挂载。完整清单如下。

| 卷名后缀 | 归档文件 |
|---|---|
| `postgres19_data` | `postgres19_backup.tar.gz` |
| `minio_data` | `minio_backup.tar.gz` |
| `valkey9_data` | `valkey9_backup.tar.gz` |
| `milvus_etcd_data` | `milvus_etcd_backup.tar.gz` |
| `milvus_minio_data` | `milvus_minio_backup.tar.gz` |
| `milvus_data` | `milvus_backup.tar.gz` |

停止所有相关写入者和数据服务。脚本拒绝正在使用的目标卷，备份要求六卷齐全且目录为空，
恢复要求六份归档均可列出、目标卷均不存在。恢复前确认本机有 `tar` 和 `alpine` 镜像，
独立验证归档校验和，失败后保留现场。旧版六卷归档先按旧版脚本在隔离环境恢复，再逻辑迁移。
仅使用两种服务时用上文的 `export-stores` / `prepare-stores`。

```bash
bash docker/migration.sh help
bash docker/migration.sh -p "${migration_project:?设置源项目名}" backup "${migration_backup_dir:?设置空目录}"
bash docker/migration.sh -p "${migration_restore_project:?设置全新恢复项目名}" restore "$migration_backup_dir"
```

[Compose 定义](../docker/docker-compose-base.yml) 中的 `esdata01`、`osdata01`、
`infinity_data`、`ob_data`，以及 SeekDB 实际使用的 `./seekdb` bind mount，均不在这六卷
覆盖范围内。外部数据库、远程对象存储、其他 bind mount 和配置/密钥也需独立备份。

## 在隔离副本中演练升级

先恢复源数据到隔离的 SQL、对象、索引和 Redis 资源，核对源 revision 和基线清单。
应用启动还可能写默认数据、连接模型服务并启动后台活动；演练配置应禁止真实业务及
外部副作用。只复制 SQL 库不能证明全套恢复能力。

对于**已有 schema 和业务表的存量副本**，在确认 `ALEMBIC_DATABASE_URL` 指向该副本后，
可以提前执行已审核的迁移，记录退出码、耗时、日志及独立读回：

```bash
: "${ALEMBIC_DATABASE_URL:?请先注入隔离副本的数据库 URL}"
export ALEMBIC_DATABASE_URL
uv run --no-sync alembic upgrade head
uv run --no-sync alembic current
uv run --no-sync alembic check
```

`upgrade` 会写数据库；`check` 检测 Alembic autogenerate 范围内是否仍需 schema 变更，
不会生成迁移文件，不是业务数据核验。它依赖可连接的目标 schema/版本，失败应分析
实际差异，不能靠 stamp、吞异常或放宽检查通过。迁移使用反射查询，不能假定
`upgrade --sql` 支持完整历史链或是可用的 dry-run。

对于**全新隔离环境**，先按部署方案准备 `usr_ai` 及权限，再使用已配置隔离目标的应用
schema 引导。以下命令使用应用配置，必须独立核对其数据库目标，不能只设置
`ALEMBIC_DATABASE_URL`：

```bash
uv run --no-sync python -m api.db.schema_bootstrap --migrate
```

schema 准备后，按 [服务与运行](development.md#服务与运行) 在隔离环境启动目标 API，
验证数据初始化及实际受影响业务。提前执行 CLI 升级只完成其迁移链，不替代显式引导时的
补表、默认数据写入或验收；当前 API 正常入口仍会再次检查 schema 并运行数据初始化。

生产切换方案应使用演练得到的停写范围、耗时和恢复步骤，指定单一迁移执行者，避免
多个新旧实例并发迁移或在结构切换期间继续写入。当前 bootstrap 没有部署级迁移互斥锁，
也没有统一的自动重试、数据转换预览或跨存储回退命令。

## 验后对账与回退边界

升级与恢复后分别核对 revision、真实 schema、受影响业务表精确计数和引用关系、文件
字节与登记、索引切片/向量/状态，以及任务队列和执行状态。对允许发生的数据变化列出
预期映射；其余关键记录应保持一致。验证权限、模型选择、上传/解析/检索等受影响流程，
读回实际结果，不能只看 HTTP 200、启动日志或一个总行数。

健康入口为 `GET /api/v1/system/ping` 和 `GET /api/v1/system/healthz`，判读规则见
[服务与运行](development.md#服务与运行)。探活证明组件可访问，不证明每个迁移对象或
业务记录已正确转换。

`alembic downgrade` 仅运行写好的降级函数，可能删除新列、新表及其数据，不能恢复文件、
索引、队列或升级后新写入的业务。[租户模型主键迁移](../configs/alembic/versions/284487da1d89_migrate_tenant_llm_id_to_bigint_pk.py)
的 downgrade 会重新生成字符串 ID，不会恢复原 ID；所以代码切回、schema 降级和业务
数据恢复必须分别判断。fresh-install stamp 过的 schema 也不能当成逐一执行过历史升级
后可任意反向回放的数据库。

迁移失败时先保持停写，记录当前 revision、真实 schema 和已提交的数据变化；迁移事务
失败不代表整个启动或跨存储操作全部回滚。不要盲目重启反复触发初始化。只有验证了
对应源代码/镜像与一致性备份的恢复组合，才可以据此安排回退；新版本已接受写入时，
还需确定增量数据处理和可接受的数据丢失范围。本文未执行生产迁移，也未证明任何
现有生产备份可恢复。


## 升级文档管线的知识编译节点

升级后，一个 `Compiler` 节点选择一个来源。`compilation_template_group_id` 运行一个有序模板组，`compilation_template_id` 运行租户内的一个模板，`builtin_compiler_id` 引用内置模板。文档或知识库顶层的默认模板组配置仍允许多选。历史结果的模板 ID 列表继续用来追溯来源。

在隔离副本中先演练。为每个租户显式提供 `MULTIRAG_COMPILER_MIGRATION_DSN`，用密钥管理工具注入 PostgreSQL 连接串，避免写入命令历史。默认使用 `usr_ai`。仅当独立安装将全部表放在 `public` 时才显式传入 `--schema public`。脚本不会借用应用配置。

```bash
python -m scripts.migrate_compiler_selectors --database "$DB" --tenant "$TENANT"
```

默认命令只读。核对 `target`、各表行数以及 `changes`、`blocked`、`retained`。记录标识取数据库中原始 ID 的 JSON 字符串的 SHA-256 前 16 位。工具只处理能确认归属、类型和唯一组的编译节点及其图层、数据集和文档覆盖。重复的同一组按原有语义去重。多个不同组、无效值、找不到的组、图层冲突或未完成任务都会阻断该租户的整次写入。请在编辑器中重新选择，必要时先创建包含所需模板的新组。公共目录和历史版本保留原文。重新使用历史管线时，先修正选择并另存一个版本。

先备份数据库，停止编辑、摄取和发布写入，确认相关任务已结束并处理完 Redis 中尚未保存的编辑副本。脚本不会更改 Redis、消息队列或历史记录。停写后重新盘点，把这次的 `digest` 作为 `PLAN_DIGEST`。在仓库外建立仅当前账户可读写的备份目录，`BACKUP` 必须是里面尚不存在的文件。备份含完整原始配置，按敏感资料保管。

```bash
python -m scripts.migrate_compiler_selectors --database "$DB" --tenant "$TENANT" \
  --writers-stopped --apply "$PLAN_DIGEST" --backup "$BACKUP"
python -m scripts.migrate_compiler_selectors --database "$DB" --tenant "$TENANT"
```

脚本重新锁定并核对版本，在同一事务中更新，提交前将可回退的原始值写入权限为 `0600` 的文件。提交后另开连接逐行验证。保留输出的 `rollback_digest`，确认新一轮盘点没有待写入条目。在新版本 Web 中打开管线，核对分组和模型，在隔离环境执行真实文件后再恢复生产写入。

如需回退，保持停写，先核实当前版本和备份来自同一数据库、模式及租户，按下列命令恢复原配置。表的版本时间会更新。任何新修改都会阻断覆盖。若提交后独立验证失败，先对照原始备份与实际数据库，避免直接重跑。完成核对后切回相匹配的服务端与 Web 版本。

```bash
python -m scripts.migrate_compiler_selectors --database "$DB" --tenant "$TENANT" \
  --writers-stopped --rollback "$ROLLBACK_DIGEST" --backup "$BACKUP"
```

## 升级 RAPTOR 摘要设置

升级前先在隔离副本演练。通过密钥管理工具单独注入 PostgreSQL 连接串 `MULTIRAG_RAPTOR_MIGRATION_DSN`，
逐个租户核对数据库、模式、检查行数和阻断项。默认模式为 `usr_ai`，独立部署在 `public` 时传入
`--schema public`。脚本不读取应用连接配置。第一次运行只读。

```bash
python -m scripts.migrate_raptor_settings --database "$DB" --tenant "$TENANT"
```

脚本检查知识库、文档和编译模板组。知识库和文档中，只有离线脚本会提取
`parser_config.raptor.ext.clustering_threshold` 到同名平铺字段，保留显式的 0，并将
0–511 的整数 `max_token` 提到 512。预览时核对这些记录，预算提高可能增加模型用量。
空 `ext` 或两处阈值相同可以删除旧容器。两处值不一致、`ext` 中还有其他配置、
负数、非整数和已退役算法参数会阻止写入。线上请求与 Web 表单只使用现行字段。

树模板只自动替换能准确表达的分组设置。
原有 `tree_order` 为 2、4、5、10 时，`clustering_threshold` 分别为 0.5、0.25、0.2、0.1，
`clustering_ratio` 为 1。其他模板和用户提示词原样保留。聚类算法和摘要格式已更新，
升级参数不保证重建后产生相同的分组和文本。

`blocked` 非空会阻止整个租户写入。记录用其原始 ID 对应 JSON 字符串的 SHA-256 前 16 位表示。
若有未完成摄取或摘要任务，先等待结束或取消并核实。
若出现旧算法、旧阈值、无法准确换算的树阶数、新旧字段混用、无效的提示词或摘要长度，
保留原始配置，先由管理员逐条确认分位数、比例、提示词和 512–2048 个令牌的摘要预算，
在隔离副本形成新的配置并单独审核。旧算法的阈值没有通用换算公式，不能直接改名。
部署和重建前须核对修订后的完整配置并重新盘点。

先备份数据库，停止编辑、摄取、任务派发和发布，确认没有待写入数据。重新运行只读盘点，
保存 `digest` 到 `PLAN_DIGEST`。在仓库外新建权限为 `0700` 的目录，
将 `BACKUP` 指向目录内尚不存在的文件。备份含原始配置，按敏感数据保管。

```bash
python -m scripts.migrate_raptor_settings --database "$DB" --tenant "$TENANT" \
  --writers-stopped --apply "$PLAN_DIGEST" --backup "$BACKUP"
python -m scripts.migrate_raptor_settings --database "$DB" --tenant "$TENANT"
```

工具锁定并核对记录版本，在提交前生成权限为 `0600` 的备份，提交后用独立连接验证。
核对 `verified` 和变更数，确认再次盘点时没有待修改记录。保留 `rollback_digest`。
工具不改动历史摘要、向量、检查点和队列。重启匹配的后端、执行器与 Web 后，
在隔离环境重新生成摘要并核对来源。确认结果符合预期后再恢复写入。

需要回退时保持停写，核实数据库、模式、租户及备份对应关系。如有新的修改，工具会拒绝覆盖。
将 `rollback_digest` 存入 `ROLLBACK_DIGEST`，恢复原始配置并验证后切回配套版本。
若已经重建索引或摘要，需要另行恢复对应的数据备份。

```bash
python -m scripts.migrate_raptor_settings --database "$DB" --tenant "$TENANT" \
  --writers-stopped --rollback "$ROLLBACK_DIGEST" --backup "$BACKUP"
```
