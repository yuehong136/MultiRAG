# MultiRAG 模型网关（Model Gateway）

> 状态：**P1 最小闭环、P2 限额、模型目录（取代发布）、调用记录清理、费用与按日汇总、多部署路由、Redis 共享计数、后台健康检查、Key 轮换、`/v1/messages`、视觉模型（image2text）、`/v1/rerank`、Anthropic 协议上游的原生透传、`/v1/responses`（原生透传，以及给没有这个接口的模型用的 chat completion 桥）、语音转写（`/v1/audio/transcriptions` 与 `/v1/realtime`）、语音合成（`/v1/audio/speech`）已实现；P3 余项尚未实现**（见第 10 节）
> 图片和视频接口核验于 2026-12-17，语音转写和语音合成核验于 2026-12-24，其他章节以各自核验记录为准。
> 维护范围：把已登记的模型以标准模型接口对外提供、API Key、调用记录与用量、限额

本目录是模型网关的权威文档入口。它不替代模型连接与目录的合同
（[MODEL_PROVIDERS](../../api/db/services/MODEL_PROVIDERS.md)）、模型删除保护
（[模型配置生命周期](../model-provider-lifecycle.md)），也不改变既有 RAG SDK 接口。
第 10 节标为未实现的内容仍是提案，其余描述当前实现。

[图片和视频 API 接入指南](media.md)列出可调用型号、请求示例、成本口径和异步任务的恢复方式。
[语音转写接入指南](speech.md)列出各模型支持的格式、哪些能返回时间，以及实时会话的语音检测怎么用。

## 0. 启用与运行

仓库的 `configs/service_conf.yaml` 默认启用网关。主 API 启动后提供管理接口，数据面进程单独启动。

```bash
uv run python -m api.model_gateway.server
```

数据面进程不做数据库引导：网关的表由主 API 启动时的 schema 引导和迁移创建，所以升级后先启动一次主 API。
使用自定义配置文件时，主 API 和数据面进程均需启用 `model_gateway.enabled`。配置段是 `model_gateway`
（`common/app_config.py` 的 `ModelGatewayConfig`）：监听地址默认 `127.0.0.1:9390`，
`public_base_url` 是调用方使用的地址（显示在管理页面上，留空时由监听地址推导），
另有请求体上限（`max_request_bytes`，默认 32 MiB，见第 4 节的视觉模型；改图表单另有 `max_image_request_bytes`，默认 128 MiB，见第 4 节的图像编辑；录音另有 `max_audio_request_bytes`，默认 128 MiB，见第 4 节的语音转写）、四个超时、多部署的重试次数、冷却时间和会话粘性（`num_retries` 默认 2、`cooldown_time_seconds` 默认 5、`session_affinity_seconds` 默认 3600，见第 4 节）、
调用记录保留天数（`log_retention_days`，默认 0 即不清理，见第 6 节）
和调用方连接数上限（`max_connections`，默认 0 即不限制，Windows 上总是不超过 200，见本节末）。
`state_store` 决定限额计数和冷却状态放在 Redis（`redis`，默认）还是本进程（`memory`），见第 7 节；
`health_check_interval_seconds` 开启后台健康检查，见第 4 节；`price_map_refresh_hours` 和 `price_map_url` 控制价格表的定时拉取，见第 6 节。
这两项默认开启，分别是 300 秒和 24 小时，设为 0 关闭；不能访问外网的环境把 `price_map_refresh_hours` 设为 0 或改 `price_map_url`。
`codex_release_files_url` 是给 Codex 组模型目录时读取其发布文件的地址，同样是对外请求，留空关闭，见第 4 节「编程客户端的入口」。
注意本地覆盖文件按顶层配置段整体替换：`local.service_conf.yaml` 里只写 `enabled` 时，其余各项取的是这些代码默认值；`messages_api_warm_up`（默认开）让数据面启动时预先加载 `/v1/messages` 的转换器。未启用时管理路由返回 404，数据面进程拒绝启动。

最小使用路径：

1. 在模型管理里登记模型（已有功能）。它会自动出现在网关目录里，不需要发布。
2. `POST /api/v1/model-gateway/keys` 创建 Key 并选择可调用范围，响应里的 `key` 只出现这一次。
3. 调用方把 SDK 的 `base_url` 指向 `http://<网关地址>/v1`，用这把 Key 和模型名调用。Claude Code 和 Codex 各有自己的地址
   （`/claude-code`、`/codex/v1`），见第 4 节「编程客户端的入口」。
4. `GET /api/v1/model-gateway/overview`、`/logs` 和 `/usage` 查看用量和调用记录。

### 连接数上限，以及指回网关自身的连接

**现象**（2026-11-26 和 2026-12-02 在 Windows 上各出现一次）：数据面进程整个退出，stderr 末尾是
`ValueError: too many file descriptors in select()`，当时几乎没有调用，退出的时间正是下一轮后台健康检查开始的时候。

**原因**有两层：

- 触发点是一个地址指回网关自己的连接：模型管理里登记了 `http://127.0.0.1:9390/v1` 加一把网关 Key（用来让系统的其他部分
  经网关调用模型）。它名下的模型和别的登记模型一样是网关的部署，调用被路由到它就原样回到网关。同名的真实部署排在它后面时
  （上一轮健康检查判真实部署不健康，或它正在冷却），路由每次都先选指回自己的那个，调用一层套一层，每层占一个调用方连接和
  一个上游连接。健康检查探测这个模型时同样会进来。这一层与平台无关。
- 进程退出是 Windows 特有的：数据面在 Windows 上跑 asyncio 的选择器事件循环（psycopg 的异步驱动需要 `add_reader`，
  Proactor 循环没有），它用 `select()` 等待，而 CPython 在 Windows 上一次最多给 512 个套接字，多一个就在事件循环里抛错，
  进程结束。套到约 250 层就到这个数；同时保持 500 多个调用方连接也一样。Linux 上没有这个上限。

**现在的行为**：

- **不再成环**（`api/model_gateway/loops.py`，所有平台）：发给上游的每个请求都带 `x-multirag-gateway-visited`，
  列出这次调用已经经过的部署（部署 id 的摘要，不是 id 本身）；带着它进来的请求不会再被路由到其中任何一个。
  所以调用第二次进来时由同名的其他部署应答；没有其他部署时，第二次进来的请求得到 508 `loop_detected`，
  最初的调用方看到 502 `upstream_error`。健康检查的探测带同一个头。不是网关的模型服务会忽略它。
  调用每经过网关一次就写一行调用记录，所以经过这种连接的调用有两行、用量算两次。
- **连接数上限**（`api/model_gateway/overload.py`）：`max_connections` 是数据面进程同时保持的调用方连接数，默认 0 即不限制。
  到上限后，新连接立即收到 503 `gateway_overloaded`（OpenAI 的错误体，带 `Retry-After: 1`）并被关闭，已有连接上的调用
  不受影响，进程不退出，日志每 10 秒最多记一行告警。Windows 上这个上限总是生效：0 或大于 200 的值都按 200 执行，
  上游连接池同时收紧到 216 个（空闲保留 16 个），Redis 连接池收紧到 16 个且用完时等待而不是新开，
  所有套接字加起来留在 512 以内。其他平台不设这一项时，行为与没有这个上限时完全相同。
  实时转写的 WebSocket 会话在整个会话期间占一个名额，到上限后握手收到同样的 503。调用方断开后名额先不还，
  等会话结清、连上游的套接字也关了才还：否则反复连接又马上断开的调用方会让上游套接字越积越多，在 Windows 上超过 512 就退出进程。
  两点要知道：空闲的保持连接也占名额（uvicorn 5 秒后关闭它）；拒绝在读取请求之前发出，正在上传大请求体的调用方
  可能看到连接被重置而不是 503，一次涌入的拒绝超过 512 个时多出的连接直接被断开。

两种情况都可以用 `tests/manual/model_gateway_socket_limit.py` 重现和验证，用法见 [tests/manual/README.md](../../tests/manual/README.md)。

## 1. 定位

模型网关把租户已经登记的模型，以标准模型接口提供给外部程序调用。已连接提供商里的模型
自动进入网关目录，管理者主要做两件事：创建 API Key 并选择它能调用的提供商连接或模型，
查看调用记录和用量。需要时可以关闭某个模型、给模型起别名，或按 Key、按模型加限额。

不设单独的发布步骤：同类网关（New-API、One-API、LiteLLM、Bifrost、Portkey）都直接把已配置的
模型作为可授权对象，暴露范围由每把 Key 的授权和模型上的开放开关决定（第 12 节）。

不在范围内：

- 组织、部门、应用、项目、联系人等登记对象，以及申请、审批、分发流程。
- 钱包、充值和账单。费用是按价格表折算的参考值（美元），可用于 Key 预算，不实际扣款。
- 执行工具调用、改写提示词、绑定知识库或助手。这些属于既有 RAG/Agent 接口。
- 不对同一个部署自动重试；不做按延迟、按用量的路由策略。多部署路由、冷却和换部署重试见第 4 节。

### 通用性准则

网关是面向所有部署方的通用能力。新增字段或对象时逐条判定，任何一条不成立就不进核心：

1. 在默认资源范围内，「登记模型 → 创建 Key → 用标准 SDK 调用 → 查到调用记录」不需要任何额外登记。
2. Key 的说明和标签为空时，授权、调用和统计行为不变。
3. 标签和请求体里的 `user` 只用于检索和归因，不参与授权、路由或限额身份。
4. 使用方如何组织人员、提出需求、分发 Key，由部署方在平台之外决定；这些信息只会以
   Key 的名称、说明、标签值出现在数据里。
5. 需要隔离时复用既有租户范围，不为了分组新增必填层级。

## 2. 现状与缺口

| 现状（代码事实） | 结论 |
|---|---|
| `APIToken`（`api/db/db_models.py`）明文存储、整租户范围，没有有效期、启停和模型范围；现有鉴权依赖（`api/utils/api_utils.py`）对登录态和令牌一视同仁，令牌可以调用包括令牌管理在内的接口 | 不作为模型调用凭据。新建独立 Key；既有 RAG SDK 令牌保持不变 |
| `api/apps/restful_apis/openai_api.py` 的 `/api/v1/openai/{chat_id}/chat/completions` 绑定聊天助手并进入检索链路，用量是本地估算 | 不是模型直连接口。保持原合同，不在其上扩展 |
| 用量只有 `TenantModel.used_tokens` 累计值，由 `LLMBundle`（`api/db/services/llm_service.py`）写入 | 没有按请求、按 Key 的记录。新增调用记录表 |
| `core/llm` 的驱动面向 RAG：失败以 `**ERROR**` 前缀文本返回，流式只产出文本 | 不承载标准协议。网关不经过它 |
| 模型登记为 Provider → Instance → Model；`api/db/services/model_provider_service.py` 的 `resolve_config()` 按租户、模型 ID 和能力返回连接配置，并校验启用状态 | 连接和上游凭据继续只在此维护。网关只读 |
| `common/url_utils.py` 提供 `ensure_api_version()` 等地址归一化 | 直接复用 |
| `core/utils/redis_conn.py` 有 Redis 令牌桶脚本 | 没有用它：那是同步客户端和令牌桶，网关的限额是固定一分钟窗口，用自己的 Lua 脚本和异步客户端（第 7 节） |
| 没有请求级限流，也没有按租户或按 Key 的配额 | 第二阶段补齐 |

## 3. 对象模型

网关自有五张表，位于 `usr_ai` schema，沿用 `t_ai_` 前缀，都带 `tenant_id`。上游部署不新建对象，
继续使用已有的 Provider / Instance（连接）/ Model。

### 模型目录（不落表）

目录是租户全部已登记模型的派生视图（`api/model_gateway/directory.py`），由三部分合成：
`catalog` 读出的登记信息、下面的模型设置行、租户设置。每个模型有：

| 属性 | 含义 |
|---|---|
| `servable_types` | 网关可服务的能力包括 `chat`、`embedding`、`rerank`、`image_generation`、`video_generation`、`speech2text` 和 `tts`。`chat` 与 `image2text` 共用聊天端点。图片、视频、语音转写和语音合成使用各自的专用端点 |
| `supports_vision` | 是否读图：登记能力里有 `image2text`，或登记为 `chat` 且 LiteLLM 价格表里这个模型的 `supports_vision` 为真（价格表把会改图的生图模型也标为读图，那说的是改图时读参考图，不是对话里读图，所以只登记为 `image_generation` 的模型不算）。只用于展示和 `/v1/models`，不参与授权和路由 |
| `reason` | 当前不能服务的原因：`provider_not_supported`（厂商不在转发规则里）、`endpoint_not_supported`（没有可服务的能力）、`model_disabled`（模型、连接或厂商在模型管理里停用） |
| `enabled` | 开放开关。没人设置过时取租户默认值（`enabled_by_default` 为真） |
| `state` | 有 `reason` 时为 `unavailable`；否则关闭为 `closed`，开放为 `callable` |
| `names` | 能调到它的全部名字，第一个是调用名 `call_name` |

**调用名规则**。每个模型可以被以下名字调用，字符串冲突时按此顺序优先：

1. 别名（可选；几个模型可以填同一个别名）；
2. `提供商/连接名/模型名`，始终唯一；
3. `提供商/模型名`，同一提供商内同名模型只有一个拥有它；
4. 模型名本身，同名模型只有一个拥有它。

第 3、4 条由标记为首选（`preferred`）的模型拥有，否则由最早登记的模型拥有。所有已登记模型都参与
命名，无论是否开放，所以开放、关闭或新增模型都不会抢走另一个模型已经在用的名字。模型名去掉登记时
追加的 `___` 后缀。调用名依次取别名、模型名、`提供商/模型名`、`提供商/连接名/模型名` 中第一个归它的。

**多部署**。"拥有"只决定这个名字在目录和 `/v1/models` 里列在哪个模型下。调用一个名字时，在同一级
有这个名字的模型都可以承接：同别名的模型、同提供商同模型名的模型（`提供商/模型名`）、同模型名的模型
（模型名本身）。它们是这个名字的多个部署，对应 LiteLLM 的 model group；怎么选见第 4 节。
`提供商/连接名/模型名` 始终只指一个模型。别名优先于模型名：一个别名和另一个模型的模型名相同时，
这个名字只指有别名的那个模型。

### 模型设置 `GatewayModelSetting`（`t_ai_gateway_model_settings`）

只有管理者改过某个模型时才有这一行。

| 字段 | 含义 |
|---|---|
| `id`、`tenant_id` | 标识和所属租户 |
| `model_id` | 已登记模型的 32 位十六进制字符串 ID（`TenantModel.id`）；模型删除后保留该行供追溯 |
| `enabled` | 开放开关 |
| `alias` | 可空；不唯一，同别名的模型是这个名字的多个部署。别名不能是另一个模型的非别名调用名 |
| `preferred` | 同名模型共用的名字列在哪个模型下；设为真时清除其他同名模型的标记。不影响流量分配 |
| `weight`、`deployment_order` | 可空，多部署路由用，对应 LiteLLM 的 `weight` 和 `order`（接口字段名是 `weight`、`order`）；权重为空按 1，顺序为空排在所有有顺序的部署之后 |
| `description` | 可空 |
| `rpm_limit`、`tpm_limit`、`max_parallel_requests` | 可空，该模型所有 Key 合计的限额（第 7 节） |
| `input_cost_per_token`、`output_cost_per_token`、`cache_read_input_token_cost` | 可空，管理者给这个模型定的价格（美元 / token，字段名与 LiteLLM 一致）；为空时用 LiteLLM 价格表（第 6 节） |
| `created_by`、`updated_by` | 管理操作人 |

### 租户设置 `GatewaySetting`（`t_ai_gateway_settings`）

| 字段 | 含义 |
|---|---|
| `tenant_id` | 唯一 |
| `new_models_enabled` | 没有模型设置行的模型是否开放，默认开放。修改时，已经存在、还跟随默认值的模型写入当前状态，所以只有之后登记的模型跟随新默认值 |
| `model_routes` | 模型名映射规则，可空：`[{"pattern": "claude-opus*", "model": "qwen-max"}]`。调用方用的名字不是这里的任何模型时，按顺序取第一条匹配的规则，改由 `model` 这个调用名应答。`*` 代表任意一段字符，不分大小写；不带 `*` 就是一个确切的名字，单独一个 `*` 匹配所有名字。真正的调用名永远优先于规则。最多 50 条，保存时每条的 `model` 必须是现有的调用名。Key 的可调用范围照常作用于最终的模型 |
| `web_search` | 网关代为执行联网搜索时用的搜索服务，可空：`{"provider": "tavily", "api_key": "...", "api_base": "", "max_results": 5}`。为空表示没有配置：模型发起搜索时会被告知搜不了（第 4 节「联网搜索」）。Key 和模型厂商的 Key 一样明文存库，管理接口从不返回它 |

### API Key `GatewayKey`（`t_ai_gateway_keys`）

| 字段 | 含义 |
|---|---|
| `id` | 公开标识（key_id），用于调用记录关联和管理接口；不是秘密 |
| `tenant_id` | 所属租户 |
| `name` | 必填，在未撤销的 Key 之间租户内唯一；撤销后名称可以再用，方便轮换 |
| `description`、`tags` | 可空。`tags` 是字符串键值，最多 16 项 |
| `secret_hash` | 整串 Key 的 SHA-256 |
| `status` | `active` / `disabled` / `revoked`；撤销不可恢复 |
| `expires_at` | 可空 |
| `allow_all_models`、`allowed_instance_ids`、`allowed_model_ids` | 可调用范围：全部开放模型（含以后开放的）；或者整个连接（含该连接以后开放的模型）加上逐个指定的已登记模型 ID（快照）。默认不允许全部；两个列表都为空且未允许全部时拒绝一切调用。ID 指向的对象删除后保留，管理页面据此显示已失效 |
| `rpm_limit`、`tpm_limit`、`max_parallel_requests` | 可空，这把 Key 的限额（第 7 节） |
| `quotas` | 这把 Key 的配额，每项是一个窗口里的 token 数或花费（美元）：`[{"window": "5h", "unit": "tokens", "limit": 2000000}, {"window": "month", "unit": "usd", "limit": 50}]`，窗口是 `5h`、`day`、`week`、`month`，单位是 `tokens`、`usd`，`day` 另支持 `image_usd`，一个窗口每种单位至多一项；空数组表示不设配额（第 7 节） |
| `ipm_limit` | 每分钟允许请求的最大出图张数，正整数，空值不限。生图、改图和 Responses 出图工具共用（第 7 节） |
| `quota_windows` | 滚动窗口的起点，由数据面写入：`{"5h": "2026-12-03T08:00:05+00:00"}`。放在 Key 这一行上，多个数据面进程和重启后的进程才会认同一个起点 |
| `last_used_at` | 低频更新，不随每个请求写库 |
| `created_by`、`updated_by` | 管理操作人，不代表调用身份 |

Key 的形态是 `sk-mrag-<key_id>-<secret>`：`key_id` 明文，用来查行；`secret` 为高熵随机串。
解析按固定长度切分，不按分隔符。明文只在创建响应里返回一次，之后只展示前缀和 `key_id`。
轮换（`POST /keys/{key_id}/rotate`）给同一把 Key 换一个新密钥：`key_id`、名称、范围、限额、用量和调用记录都不变。
被换下的密钥摘要存在 `previous_secret_hash`，在 `previous_secret_expires_at` 之前仍然能通过认证，对应 LiteLLM
`/key/regenerate` 的 `grace_period`；宽限期为 0 时旧密钥立即失效。只保留最近一次被换下的密钥，再次轮换会让更早的立即失效；
撤销 Key 时一并清掉。`rotated_at` 记录最近一次轮换的时间。

### 迁移已有调用方 Key

平台管理员在 Web 的「设置 → 模型网关 → API Key → 导入已有 Key」下载 JSON 模板、选择清单、预览结果，再确认整批导入。Web 限当前管理员自己的租户，每批最多 1,000 条，文件最大 2 MiB。模板默认停用且未授权模型，请按原策略填写。网页接受下述摘要清单，也支持用 `key` 代替 `sha256`；通过 HTTPS 或 localhost 打开时，浏览器可将完整旧 Key 就地计算成摘要。导入接口只接受摘要。选定文件后请核对预览中的名称、状态和模型范围。遇到冲突时，修正清单并重新预览。

具备目标数据库运维权限的管理员也可以用 CLI 导入相同格式的摘要清单。两种入口共用冲突校验和事务写入逻辑。导入成功的记录进入所属租户的 Key 列表，沿用网关的模型范围、限额、用量、停用、撤销和轮换。管理员第一次轮换会签发标准 `sk-mrag-` 密钥，原调用方可以在设定的宽限期内完成替换。

在受控源环境里，对客户端实际发送的**完整 token**（含其前缀，去掉 HTTP 的 `Bearer `）按 UTF-8 计算 SHA-256，写入清单的 `sha256`。转换器可调用 `api.model_gateway.keys.import_lookup_digest` 验证格式并计算摘要。可导入主体为 32–256 个 Bearer 字符，末尾可另带最多两个 `=`，原生网关与 SDK 命名空间保留。默认使用 Bearer 或 `x-api-key`。

若源系统接受同一凭据的多种写法，可将已核实为同等权限的其他完整写法逐个计算摘要，放入可选的 `alternate_sha256` 列表。若源系统允许直接将 token 作为 Authorization 头的值，可在该条记录设置 `allow_raw_authorization: true`。所有写法共用一条网关记录及其额度、宽限期、停用和撤销状态；每种写法的摘要在所有租户间唯一。具有额外语义的后缀（例如管理员指定渠道）不能登记为等价写法。

下面是一份清单的结构。将示例占位值替换为真实的目标租户 ID、目录模型 ID 和 64 位小写十六进制摘要。每个来源应保持稳定的实例名和记录 ID，同名 Key 通过来源 ID 区分；同一租户内仍需满足现有名称唯一规则。

```json
{
  "source": "previous-gateway",
  "keys": [{
    "source_id": "42",
    "tenant_id": "<target tenant>",
    "name": "support-bot",
    "description": "客服应用",
    "sha256": "<digest of the complete bearer token>",
    "status": "active",
    "expires_at": null,
    "allowed_model_ids": ["<registered model id>"],
    "unresolved": []
  }]
}
```

在已升级数据库的后端环境中执行。预览只查询数据库；加 `--apply` 后，所有条目通过才会在同一事务写入。

```bash
python -m api.model_gateway.import_keys migration.json
python -m api.model_gateway.import_keys migration.json --apply
```

清单必须显式提供状态、带时区的到期时间或 `null`，以及 `unresolved`。源转换器应把未映射的账户归属、余额、子网、模型或其他授权约束列在 `unresolved` 中；非空会阻止整批写入。保留原限制的模型应映射到具体的 `allowed_model_ids`。仅在源权限确实覆盖整个连接或未来新增模型时，才使用连接范围或 `allow_all_models`。旧系统的账户余额和本系统的周期 token 配额须单独核对。

输出报告按来源 ID 列出预览、已登记及冲突条目；相同清单可重跑，管理页面随后做出的撤销、轮换和范围变更优先。源数据变动会报告冲突，需由管理员核对差异。凭据摘要跨租户唯一，撤销或轮换后仍保留来源映射以防误重新签发。历史清单和凭据摘要留在部署环境。需要回退到旧 schema 时，应使用导入前配套备份。

### 调用记录 `GatewayRequestLog`（`t_ai_gateway_request_logs`）

| 字段 | 含义 |
|---|---|
| `id` | 服务端生成的请求 ID，同时写入响应头 `x-request-id` |
| `tenant_id`、`key_id`、`key_name` | 归属；`key_name` 是调用时的快照，改名不改写历史 |
| `model`、`upstream_model_id`、`upstream_model_name` | 调用方请求的模型名和实际调用的已登记模型；`gateway_model_id` 只在目录取代发布之前的记录里有值 |
| `endpoint`、`stream` | 调用的端点，是否流式 |
| `status_code`、`error_type`、`error_code` | 结果；客户端中途断开单独标记 |
| `prompt_tokens`、`completion_tokens`、`total_tokens`、`usage_details` | 用量；未知为空值，不写 0 |
| `cache_read_input_tokens` | 命中上游缓存的输入 token（包含在 `prompt_tokens` 里）；上游没有报告时为空 |
| `cost` | 这次调用按当时价格折算的美元费用；模型没有价格或用量未知时为空，不写 0 |
| `attempts` | 这次请求换过部署时，按先后记下每一次：模型、提供商、连接名、状态码、错误码、耗时；只调用了一个部署时为空 |
| `usage_source` | `reported`（上游返回）/ `estimated` / `unavailable` |
| `started_at`、`first_token_ms`、`duration_ms` | 时间和时延 |
| `end_user` | 请求体里的 `user`，可空，仅用于归因 |
| `client_ip`、`tags` | 来源地址；调用时的 Key 标签快照，可空 |
| `client`、`client_version`、`session_id` | 发起调用的客户端和它所属的会话，都取自请求头、可空，只用于归因（调用方可以随意声明）。客户端取 `User-Agent` 的第一个产品名：`claude-cli/…` 记为 `Claude Code`，`codex_exec/…` 等记为 `Codex`，OpenAI、Anthropic 的 SDK 和 OpenCode 各有名字，其余保留它自称的名字。会话取 `x-claude-code-session-id`（Claude Code）或 `session-id`（Codex） |

不保存请求和响应正文。索引围绕 `(tenant_id, started_at)`、`(key_id, started_at)`、
`(gateway_model_id, started_at)`，另有 `(started_at)` 供清理使用、`(session_id, started_at)` 供按会话查看。未通过 Key 认证的请求不写调用记录。

### 按日汇总 `GatewayDailyUsage`（`t_ai_gateway_daily_usage`）

每个「租户、UTC 日期、Key、模型、端点」一行，唯一约束就是这五列。写调用记录的同一个事务里对这一行做
`INSERT ... ON CONFLICT DO UPDATE` 累加，所以汇总和调用记录不会不一致，清理调用记录后汇总仍在。

| 字段 | 含义 |
|---|---|
| `date`、`key_id`、`model_id`、`endpoint` | 汇总维度；`model_id` 是实际调用的已登记模型，在解析出模型之前就被拒绝的调用记为空串 |
| `key_name`、`model_name` | 最近一次调用时的名称快照 |
| `prompt_tokens`、`completion_tokens`、`cache_read_input_tokens`、`total_tokens`、`spend` | 只累计用量已知的调用；`spend` 是美元 |
| `image_spend` | 上述花费中已计价的图像部分（美元），包括 Images 调用和 Responses 托管出图工具 |
| `api_requests`、`successful_requests`、`failed_requests`、`usage_unknown_requests`、`total_response_time_ms` | 调用数、成功数、失败数、用量未知的调用数、总耗时 |

度量列沿用 LiteLLM 日汇总表（`LiteLLM_DailyUserSpend`）的列名。迁移 `0a2c4e6f8b1d` 用已有的调用记录回填这张表。

## 4. 数据面：HTTP 透传

数据面是独立的 ASGI 应用和进程，对外提供 `/v1` 下的标准接口。它不导入 `api.apps`，
入口先调用 `common.bootstrap.ensure_initialized()`。独立进程的先例是管理服务
（`admin/server/`）和 MCP 服务（`mcp/server/`）。

首期端点：

| 端点 | 行为 |
|---|---|
| `GET /v1/models` | 返回当前 Key 可调用的开放模型的调用名，OpenAI 列表形状，每项另带 `architecture`、`endpoints` 和 `shutdown_date`，见下面的模型列表 |
| `POST /v1/chat/completions` | 透传，含流式；带图片的请求也走这里 |
| `POST /v1/embeddings` | 透传 |
| `POST /v1/rerank` | Cohere / Jina 形状的重排序请求，见下面的重排序 |
| `POST /v1/images/generations` | OpenAI 与方舟使用上游协议，万相、Gemini 和 FLUX 通过共享适配器返回 `b64_json` |
| `POST /v1/images/edits` | `multipart/form-data` 上传参考图。OpenAI 原样转发，万相、Gemini 和 FLUX 按各厂商协议转换。方舟经生成端点改图 |
| `POST /v1/videos`、`GET /v1/videos` | 创建视频任务或按当前 Key 查询历史。文本用 JSON，首帧可用 multipart 文件。参见[视频任务](media.md#视频任务) |
| `GET`、`DELETE /v1/videos/{id}` | 查询任务或删除已结束任务的本地内容 |
| `POST /v1/videos/{id}/cancel` | 请求取消，以厂商最终结果为准 |
| `GET`、`HEAD /v1/videos/{id}/content` | 成功后读取 MP4，支持单段 `Range` |
| `POST /v1/audio/transcriptions` | 录音转文字，`multipart/form-data`，含流式，见下面的语音转写 |
| `WS /v1/realtime?intent=transcription` | 边说边转：OpenAI Realtime API 的转写会话，见下面的实时转写 |
| `POST /v1/audio/speech` | 文字转语音，边生成边返回，也可以要 SSE 事件，见下面的语音合成 |
| `POST /v1/responses` | OpenAI 的 Responses API：上游有这个接口的模型原样透传，没有的转成 chat completion 再转回来，见下面的 Responses 和它后面的桥 |
| `POST /v1/responses/compact` | Responses API 的压缩对话请求，透传给提供它的上游，见下面的 Responses |

其余端点按需求逐个加入：每加一个端点，是一条转发规则加一个用量解析器。

### 模型列表（`/v1/models`）

除 OpenAI 的 `id`、`object`、`created`、`owned_by`，每个模型还有三个字段：

| 字段 | 含义 |
|---|---|
| `architecture` | 收什么、给什么，OpenRouter 的字段，见[视觉模型](#视觉模型image2text) |
| `endpoints` | 在本网关上能调用它的路径，如 `["/v1/audio/transcriptions", "/v1/realtime"]`。字段名和形状照 OpenRouter 的模型列表 |
| `shutdown_date` | 厂商停用它的日期（`YYYY-MM-DD`）或 `null`。这是 OpenAI 模型对象自己的字段，官方 SDK 直接读得到 |

- **两处端点出自同一条规则**（`directory.py` 的 `model_endpoints`）：管理目录用调用记录里的名字（`audio.transcriptions`），模型列表用路径。
  单测核对每个厂商可能列出的路径在数据面上都有路由。
- **日期取自 LiteLLM 价格表的 `deprecation_date`**，与价格一起定时更新。2026-12-25 抽查 17 个 OpenAI 模型，与[停用列表](https://developers.openai.com/api/docs/deprecations)全部一致；
  其他厂商只核对了 Anthropic 的一个。与价格一样按登记的厂商查，所以登记在 `OpenAI` 名下、地址却指向中转服务的模型，也显示 OpenAI 的日期。
- **`null` 是没有查到日期**，不是不会停用。日期过后网关照常转发，由厂商拒绝。
- **一个名字背后有多个部署时**，这几个字段说的是列出这个名字的那个模型。
- 没有列出替代模型：价格表的 `successor_model` 与官方有出入（`whisper-1` 官方给了两个替代，表里只有一个）。
  也没有列出支持的返回格式：价格表只标了 `gpt-transcribe` 一项，OpenRouter 和 Vercel 的转写模型同样不列，格式写在[语音转写接入指南](speech.md#选模型)里。
- 带 `anthropic-version` 头的分页形状，以及 Claude Code 和 Codex 自己的列表，都不带这些字段。

### Responses（`/v1/responses`）

OpenAI 的新版 SDK 和 Agents SDK 默认用 Responses API，Codex 只说这个协议。每个 OpenAI 协议的对话模型（含只登记了 `image2text` 的）
都能在这个端点上调用：上游自己有这个接口的模型，网关只做透传，不做转换；没有的，网关把请求转成 chat completion、把应答转回来
（下一小节「Responses 到 chat completion 的桥」）。对错以 [Open Responses 规范](https://www.openresponses.org) 和它的验收测试为准（结果见本节末尾）。
本小节其余各条讲透传：

- **哪些模型走透传**：由转发规则的 `responses` 标记决定，它按模型回答，不按厂商（`catalog.py` 的 `_AddressRule.serves_responses`）：
  一家服务有这个接口，不等于它的每个模型都能用（通义就是这样，见下面逐模型的实测）。
  `OpenAI` 的全部模型；`Tongyi-Qianwen` 只有名字以 `qwen3.5-` 开头的模型，名单之外的通义模型、包括以后出的新模型，在实测之前都走桥；
  五个自部署厂商各不相同，所以一律先试，服务以 404 / 405 表示没有这个接口时，网关对同一个部署改走桥，它的 chat completion 答上来之后在本进程内记住，之后不再试。
  其余托管厂商在核对其服务确实提供之前不透传，走桥。Anthropic 协议的模型在这个端点上返回 400 `model_endpoint_mismatch`（提示改用 `/v1/messages`），不调用上游。
  管理目录每个模型的 `endpoints` 列出它能被调用的端点（`chat.completions`、`messages`、`responses`、`embeddings`、`rerank`），OpenAI 协议的对话模型都带 `responses`。
- **请求与响应**：上游地址是对话的根地址加 `/responses`。请求体只改 `model`，类型化的输入项（`input_text`、`input_image`、`input_file`）、
  `instructions`、`tools`、`reasoning` 都原样到达上游；整段和流式响应逐字节返回，只有下一条是例外。不注入 `stream_options`。
- **补齐响应对象**（`open_responses.py`）：规范要求响应对象的每个字段都在，没有值时写 `null`。提供这个接口的上游并不都写全：
  DashScope 实测（2026-12-03，`qwen3.5-flash`）缺 `incomplete_details`、`previous_response_id`、`instructions`、`error`、`truncation`、
  `reasoning`、`max_output_tokens`、`max_tool_calls`、`safety_identifier`、`prompt_cache_key` 十个字段和每个工具的 `strict`。
  OpenAI 的 SDK 和 Codex 照样能读，按规范校验的客户端会拒收。网关只补缺的：请求里说过的照请求写（`instructions`、`truncation`、`reasoning` 等），
  没说过的写规范里的「无」或接口的默认值；上游给了的字段一个不改，什么都不缺的应答仍然逐字节返回。
  流式只改带整个响应对象的事件（`response.created`、`response.in_progress`、`response.completed` 等），其余事件原样。
- **压缩对话**（`POST /v1/responses/compact`，Codex 入口下是 `/codex/v1/responses/compact`）：透传到上游的 `/responses/compact`，
  应答（`object: response.compaction`）原样返回，调用记录记在 `responses` 端点下。上游没有这个接口（以 404 / 405 作答，DashScope 实测是 405）时，
  网关返回 400 `compaction_unavailable`，不算这个部署的故障；走桥的模型没有可以转发的压缩接口，直接返回同一个 400，不调用上游。
  网关自己不做压缩：实测 Codex 0.172.0 对自定义服务在本地压缩
  （发一个普通的 `/responses` 请求让模型写摘要），Claude Code 也在本地压缩，两个客户端都不调用这个接口。
- **流的完成**：没有 `[DONE]`，以 `response.completed`、`response.incomplete` 或 `response.failed` 事件为完成标志；
  流中失败（上游断流、超过总时限）由网关补一条 `response.failed`，`response.error` 是 `{"code": "server_error", "message": …}`。
  早先发的是顶层 `error` 事件，Codex 不认它的错误码，只报「流已关闭」再重连；现在它能显示原因（对不认识的错误码它仍会重连，上游断流时这正合适）。
- **输入过长**：上游以 400 / 413 / 422 拒绝、而措辞说的是输入超出上下文（例如 DashScope 的「Range of input length should be …」）时，
  网关把错误体的 `error.code` 改成 `context_length_exceeded`，其余原样。Codex 只凭这个错误码判断上下文已满。
- **用量**：读 `usage.input_tokens` / `output_tokens` / `total_tokens`，缓存命中取 `input_tokens_details.cached_tokens`（包含在输入里）；
  流式从结束事件的 `response.usage` 读。应答里的 `web_search_call` 项数记进 `usage_details.web_search_requests`，
  和网关代搜的次数用同一个名字（Anthropic 自己执行的搜索取它的 `usage.server_tool_use.web_search_requests`）；
  旁边的 `usage_details.web_search_by` 记是谁执行的，`service`（上游）或 `gateway`（网关代搜），调用详情据此写「上游执行 N 次」或「网关代搜 N 次」。
- **联网搜索由上游执行**：Responses API 自带的 `web_search` 工具是托管工具，谁提供接口谁执行。Codex 在每个请求里都声明它
  （`{"type": "web_search", "external_web_access": false}`），网关原样转发。实测（2026-12-03，真实的 Codex 0.172.0 经网关接通义 `qwen3.5-flash`）：
  通义自己搜索，流里有 `response.web_search_call.*` 事件，Codex 用搜索结果作答，调用记录记到 1 次搜索。搜索的费用由通义另计，不在网关按 token 算的费用里。
- **上游不认这个工具时**：通义对思考模式之外的模型（实测 `qwen-plus`、`qwen-flash`）拒绝同时带这个工具和函数工具的请求，
  错误出现在流的开头（`response.failed`：`Normal mode does not support web_extractor`），而 Codex 的每个请求都是这样的请求。
  网关对声明了这个工具、上游又不是 OpenAI 的请求，在第一次时先读到流里第一个不是「已开始」的事件再往下发：
  如果是点名这个工具的失败（或者上游直接以 400 / 422 拒绝并点名它），就去掉这个工具重发，调用方只看到重发的应答；
  这个部署此后的请求直接不带它，能执行的部署此后不再预读。模型于是不搜索、照常作答。结论记在进程内，重启后重新学一次。
  实测触发它的 `qwen-plus`、`qwen-flash` 现在走桥，桥不向模型提供这个工具；这段预读只对走透传的部署生效。
- **通义的 Responses 接口对哪些模型可用**（2026-12-03，用 Codex 的真实请求逐个重放）：`qwen3.5-flash`、`qwen3.5-plus`、`qwen3.5-122b-a10b`
  三种请求都通过（带搜索工具、不带、带工具结果的后续请求）。`qwen-plus`、`qwen-flash` 去掉搜索工具后首个请求通过，
  但带工具结果的后续请求被通义自己的 Agent 层拒绝（`tool must be one of user,assistant,system,function`），所以它们撑不起 Codex 这样的编程客户端；
  `qwen-max` 答「Unsupported model」，经通义转售的 `deepseek-v3.2`、`Moonshot-Kimi-K2-Instruct` 答「Model not found」。
  经 `/codex/v1` 入口时还有一层：目录按价格表说 `qwen-plus` 支持推理，Codex 于是发 `reasoning.effort`，
  通义以「The result_format parameter must be "message" when enable_thinking is true」拒绝，真实的 Codex 重连 5 次后报错。
  这些是上游的行为。网关据此按模型分流：qwen3.5 系列透传，其余通义模型走桥，chat completions 对它们都可用。
  走桥后这两种拒绝都不再出现（2026-12-06 对 `qwen-plus` 实测，见下一小节末尾）：`reasoning.effort` 以 `reasoning_effort` 发到 chat completions，
  通义在那里接受并忽略它；带工具结果的后续请求返回 200。
- **多部署**：选部署、换部署重试、限额与对话相同。同一个名字下，有 Responses 接口的部署排在前面原样透传，没有的排在后面走桥，
  同一类里仍是路由给的顺序；所以透传的部署失败时，由走桥的部署接着应答。上游以 404 / 405 表示没有这个接口时，同一个部署改走桥（见上），
  这不算它的故障（不触发冷却，尝试记录里也只有一次），因为它的对话接口并没有问题。
- **有状态的用法受限**：响应对象存在上游。网关只转发 `POST /v1/responses`，不提供按 ID 取回、删除、取消和 `input_items`。
  `previous_response_id` 只有在后续请求落到同一个上游账号时才有效，名字有多个部署时不能保证；需要多轮时让调用方每次带上完整输入（Agents SDK 的默认做法）。
  走桥的部署什么都不保存：请求带 `previous_response_id`、`conversation`、存储的 `prompt`、`background: true`，或输入里有 `item_reference`、`compaction` 项时，
  只发给有接口的部署；这个名字没有这样的部署时返回 400 `stored_responses_unavailable`，而不是丢掉历史去回答。
- 上游没有这个接口的模型由桥应答，见下一小节。
- 真实上游：通义千问已跑过（2026-12-01，`qwen-flash`，真实 OpenAI SDK 的 `responses.create`，当时这个模型走透传）：整段和流式都返回 200，流以 `response.completed` 结束，用量来自上游。
  `OpenAI` 本家和自部署服务只有受控的假上游。
- **Open Responses 验收**：`tests/manual/model_gateway_open_responses.py` 在本进程起网关（真实上游），对它运行规范自己的验收套件
  （[openresponses/openresponses](https://github.com/openresponses/openresponses)，不入库，按脚本开头的说明取得）。只跑其中的 10 项 HTTP 测试。
  2026-12-03 的结果（套件提交 `dce9ddb`，上游是通义）：
  - 补齐响应对象和压缩路由之前（`qwen3.5-flash`）：10 项里只有 1 项通过（那一项不发请求）；5 项因缺字段不过，2 项因没有压缩路由不过，2 项超时。
  - 之后，`qwen-plus`（当时走透传，2026-12-04 起这个模型走桥）：9 项通过；不过的 1 项是 `compact-response`，原因是通义没有 `/responses/compact`。
  - 之后，`qwen3.5-flash`（默认开启思考）：6 项通过；`compact-response` 同上；`streaming-response` 不过，因为通义把流式的思考文本叫
    `response.reasoning_text.delta` / `.done`（与 OpenAI 的 API 一致），规范里叫 `response.reasoning.delta` / `.done`，
    网关不改名，Codex 和 OpenAI 的 SDK 读的是前一种；另有 2 项因模型思考超过套件给每个请求的 30 秒而超时，与网关无关。
  - 套件里另外 7 项走 WebSocket，网关没有 Responses 的 WebSocket 传输，没有跑。
  - 2026-12-04 对真实运行的数据面（9390，库里的 Key）再跑一遍，`qwen-plus` 同样 10 项过 9 项；那个数据面运行的代码还没有桥，走的是透传。
  - 桥的结果见下一小节末尾。`--scripted` 不需要 Key：上游换成只会说 chat completions 的替身，验的是网关拼出来的形状。
    运行器除了 bun 和 `npx tsx`，也可以直接用 `--runner node`（Node 24 起自己剥离类型，脚本补上解析无扩展名导入的钩子，不用装任何东西）。

### Responses 到 chat completion 的桥

被选中的部署没有可用的 Responses 接口时，`POST /v1/responses`（和 `/codex/v1/responses`）的请求转成 chat completion 发给上游，
上游的整段应答和流式应答转回 Responses 的响应对象和事件流（`api/model_gateway/responses_bridge.py`、`responses_stream.py`）。
任何 OpenAI 协议的对话模型因此都能给 Codex 和默认用 Responses 的 OpenAI SDK 用。分工与 `/v1/messages` 的转换路径相同：
请求方向用 LiteLLM 现成的转换，应答由网关在上游的字节流上自己生成。

**LiteLLM 里用了什么、没用什么**（1.111.1 的 `litellm/responses/litellm_completion_transformation`，2026-12-04 逐项试过）：

- **请求方向直接用**它的 `transform_responses_api_request_to_chat_completion_request`。这是一个静态函数，脱离 LiteLLM 自己的调用链也能用：
  输入项到消息的合并、命名空间和自定义工具的展开、`text.format` 到 `response_format` 都由它做。它不是公开接口，位置只写在
  `responses_bridge.py` 的 `_TRANSFORM_MODULE` 一处；交给它的是固定的中性模型名和 `openai` 厂商，原因同 `/v1/messages`
  （它按名字判断目标是不是 Claude、Bedrock 或 Gemini）。它返回的是给 `litellm.completion` 的参数而不是给上游的请求，所以网关在它之后再清理一遍（见下表）。
- **应答方向没有用**，三个原因。它的流式实现（`streaming_iterator.py`）读的是 LiteLLM 自己的流对象，并靠 `stream_chunk_builder` 重建整段应答，
  而网关手里是上游的字节流。它的整段应答把思考写成 reasoning 项里的 `output_text` 内容，规范和 Codex 都不这样读（Codex 要求 reasoning 项带 `summary`）。
  它还把每个工具调用按 `call_id` 存进一个进程级的缓存（`TOOL_CALLS_CACHE`），下一个请求缺调用时从里面补，而 `call_1` 这样的 id 在不同租户之间会重复。
  所以整段和流式应答由网关的同一个状态机生成（整段应答当作一个块喂进去），两种应答的形状不会不同；单元测试钉住那个缓存始终是空的。

**请求怎样对应。**

| Responses 请求 | chat completion |
|---|---|
| `instructions`，以及对话开头的 `system` / `developer` 消息 | 合并成一条 system 消息放在最前。Codex 把自己的指令写成 `developer` 消息，除 OpenAI 外的服务不认这个角色 |
| 对话中途的 `system` / `developer` 消息 | 原位的 system 消息 |
| `message` 项（`input_text`、`input_image`、`input_file`） | user / assistant 消息。全是文本的内容合成一个字符串（有的服务只收字符串），带图片或文件时是内容部件（`image_url`、`file`） |
| `reasoning` 项 | 它的 `summary`（没有时取 `content`）作为同一轮 assistant 消息的 `reasoning_content`。只有 `encrypted_content` 的项是别的服务加密的思考，读不出来，丢弃 |
| `function_call` | assistant 消息的 `tool_calls`。同一轮的思考、文本和多个调用合并成一条 assistant 消息 |
| `function_call_output` | tool 消息。结果里的图片和文件移到紧随其后的 user 消息，原因同 `/v1/messages` |
| `custom_tool_call` / `custom_tool_call_output` | 同上两行，自由格式的输入包成 `{"content": …}` |
| 函数工具 | `{"type": "function", "function": {name, description, parameters}}`；`strict` 只在为真时发 |
| `tool_choice` | `auto` / `none` / `required` 原样；指定函数时改成 chat 的写法；`allowed_tools` 只保留它的 `mode`；指定的是没有提供的工具时改成 `auto` |
| `max_output_tokens` | `max_tokens`；发给 `OpenAI` 厂商或上游要求时换成 `max_completion_tokens`，上游说出上限时裁到上限，机制同 `/v1/messages` |
| `reasoning.effort` | `reasoning_effort`。`reasoning.summary` 没有对应，不发 |
| `text.format` | `response_format` |
| `temperature`、`top_p`、`presence_penalty`、`frequency_penalty`、`parallel_tool_calls`、`user` | 同名 |
| `stream` | `stream`，并要求上游在流的末尾返回用量（`stream_options.include_usage`） |
| `store`、`include`、`prompt_cache_key`、`metadata`、`service_tier`、`truncation`、`context_management`、`client_metadata` 等 | 不发：chat completion 没有对应，或者只有 OpenAI 认 |

**非函数工具。** 实测 Codex 0.172.0 的每个请求声明 8 个函数工具、一个 `namespace`（`multi_agent_v1`，5 个成员）和 `web_search`：

- `namespace`：成员展开成名为 `<命名空间>__<成员名>` 的函数工具，描述是命名空间的描述加成员自己的描述；模型调用时拆回 `name` 和 `namespace` 两个字段，历史里的调用再按同样的规则合上。
- `custom`（自由格式输入的工具，Codex 对它认识的 GPT 模型这样声明 `apply_patch`）：作为只有一个 `content` 字符串参数的函数提供给模型，
  模型的调用以 `custom_tool_call` 项返回，`input` 是那个字符串。
- 托管工具（`web_search`、`file_search`、`code_interpreter`、`computer_use`、`image_generation`、`mcp`、shell 与 patch 类、`tool_search`）：
  它们由提供 Responses 接口的服务执行，chat completion 带不了，这里也没有服务可以代为执行，所以不提供给模型，模型不搜索、照常作答。
  响应对象的 `tools` 列的是实际提供给模型的工具。历史里这类工具留下的记录项（`web_search_call` 等）同样不发：LiteLLM 会把它写成一行 assistant 文本，模型会把它当成一种搜索的办法来模仿。
  Codex 走桥时因此没有联网搜索（第 11 节）。
  强制使用 `image_generation` 时只选原生 Responses 部署，没有可用部署会拒绝请求。上游拒绝时不会悄悄转成聊天。

**托管出图的计量。** 在原生 Responses 的最终响应中，主模型的 `usage` 与
[`tool_usage.image_gen`](https://developers.openai.com/api/reference/python/resources/responses/methods/retrieve)
分别核算。调用日志的 `usage_details.image_generation` 记录工具模型、调用数、成功图片张数、已上报的 token
及缓存细分、估算美元费用 `cost_usd` 和 `cost_status`。预览不计，完成事件与最终输出按 ID 或输出序号去重。
图像 token 不叠入聊天模型的上下文价格和 TPM。费用用实际部署的厂商与图片模型匹配价格，每个请求只加一次工具总费用。
模型、费率或用量无法确定时，该部分费用为 null，整单和日汇总只包含能计价的部分。上游可能漏报不完整的工具调用，
缺失缓存信息时按未命中估计，不能将金额当作厂商账单。

流式终帧可能含有数 MiB 的图片。超过 1 MiB 的事件原样透传，计量器在有界缓冲中省略长字符串，
不对这种大事件进行兼容字段补齐。即使客户端提前断开，已完成的出图项仍可计数，缺少最终用量时不推测费用。

**应答怎样对应。** 事件和顺序按 Open Responses 规范和 OpenAI 自己的流：`response.created`、`response.in_progress`，然后每个输出项依次是
`response.output_item.added`、它的增量、它的 done 事件、`response.output_item.done`，最后是 `response.completed`（或 `response.incomplete`、`response.failed`）。
`sequence_number` 从 0 连续编号，`output_index` 按输出项出现的顺序从 0 连续编号。

- **文本**（`delta.content`）：`message` 项，一个 `output_text` 部件；事件是 `response.content_part.added`、`response.output_text.delta` / `.done`、`response.content_part.done`。
  `delta.refusal` 是 `refusal` 部件（`response.refusal.delta` / `.done`）。
- **思考**（`delta.reasoning_content`，或 `reasoning`）：`reasoning` 项，文本写在 `summary` 里（`summary_text`），事件是 `response.reasoning_summary_part.added`、
  `response.reasoning_summary_text.delta` / `.done`、`response.reasoning_summary_part.done`。写成 summary 而不是 `content`（`reasoning_text`）有两个原因：
  Codex 显示的是 summary，下一个请求带回来的也只有 summary（实测，见下），需要把思考带回去的上游靠它才拿得到；
  这组事件名规范里有，而上游透传时用的 `response.reasoning_text.*` 规范里没有。LiteLLM 的流式实现也是这样发的。
- **工具调用**（`delta.tool_calls`）：每个调用一个 `function_call` 项，参数增量是 `response.function_call_arguments.delta`。调用项一直开到这一轮结束才发
  `.done` 和 `output_item.done`，所以并行调用的参数可以交错到达（Messages 那一侧同一时刻只能开一个块，交错的参数会被丢弃）。
  上游不带 `index` 时按调用的 `id` 区分；没有 `id` 的调用由网关生成一个；参数为空的调用补成 `{}`。前面的文本在第一个调用开始时结束。
- **结束**：`finish_reason` 是 `length` 时以 `response.incomplete` 结束，`incomplete_details.reason` 为 `max_output_tokens`；`content_filter` 同样，原因是 `content_filter`；
  其余以 `response.completed` 结束。Responses 没有「因工具而停」的状态，上游把带工具调用的一轮写成 `stop` 不影响客户端。
- **流中断**：上游断流、超过总时限，或上游自己在流里报错（`data: {"error": …}`）时，以一条 `response.failed` 结束，响应的 `id` 与开头相同，
  `response.error` 是 `{"code": "server_error", "message": …}`，`output` 里只有已经完成的项。上游的流既没有 `finish_reason` 也没有 `[DONE]` 就结束，同样算失败。
- **用量**：上游的用量块在 `finish_reason` 之后到达，所以最后一个事件在上游的流读完之后才发。`prompt_tokens` 对应 `input_tokens`，
  缓存命中（`prompt_tokens_details.cached_tokens`，或 DeepSeek 的 `prompt_cache_hit_tokens`）对应 `input_tokens_details.cached_tokens`，
  `completion_tokens_details.reasoning_tokens` 对应 `output_tokens_details.reasoning_tokens`；上游没有报用量时 `usage` 是 `null`。调用记录读的是上游的原始用量。
- **响应对象**：`id` 是网关生成的 `resp_…`，`model` 是调用方用的名字，`store` 恒为 `false`，其余必填字段由 `open_responses.complete` 照请求补齐。
- **上游的拒绝**：上游的 4xx 连同它的错误体原样返回（chat completions 的错误信封和 Responses 的相同），「输入过长」照样改成 `context_length_exceeded`。
  请求本身转不了（没有 `input`、引用了存储的状态）时返回 400 `invalid_responses_request`，不调用上游。

**限制。**

- 桥不保存任何东西，也没有压缩接口：引用存储状态的请求和 `/responses/compact` 见上一小节的「有状态的用法受限」和「压缩对话」。
- 发给上游的思考设置只有 `reasoning_effort`。通义的思考开关是 `enable_thinking`，桥不发，所以走桥的通义模型是否思考取决于它的默认值；
  上游返回的思考（`reasoning_content`）照常转回。上游不认 `reasoning_effort` 而以 400 拒绝时，错误原样返回，网关不替调用方去掉它；
  Codex 只在网关的目录说模型支持推理档位时才发这个字段。
- 对话中途的 `system` 消息原位发出；只接受开头一条 system 消息的服务（一些自部署引擎的对话模板）会拒绝这样的请求，没有处理。
  通义的 `qwen-plus` 实测接受，并照那条消息做了。
- `top_logprobs`、`max_tool_calls`、`truncation` 不生效；`service_tier` 不转发。
- 第一次走桥的请求要等 LiteLLM 导入（十几秒，同 `/v1/messages`）；`messages_api_warm_up` 为真时启动后在后台预先加载。
- Anthropic 协议的模型不能走桥（没有把 Responses 请求转成 Messages 请求的方向）。

**已验证（2026-12-04）。**

- **真实的 Codex 0.172.0**（`tests/manual/model_gateway_clients.py --client codex --variant bridge`，`/codex/v1` 入口，脚本上游里唯一没有 Responses 接口的模型
  `chat-only`）：11 个场景里上游收到的每个请求都是 chat completion。
  - 文本：答 pong。
  - 读文件、思考、并行读两个文件、不带 `index` 的并行调用、上游把带调用的一轮写成 `stop`：Codex 都执行了调用并把结果带回，模型据此作答。
    思考显示在 Codex 的输出里，下一个请求的 reasoning 项带着 summary 回来，上游在 assistant 消息上收到 `reasoning_content`；
    两个并行调用回到上游时是一条带两个 `tool_calls` 的 assistant 消息，后面跟两条 tool 消息。
    Codex 报告的用量是输入 2400、其中缓存命中 2000（脚本上游每次报 1200 / 1000），与上游一致。
  - 上下文将满（`full`）：第一个应答报告已用 26 万 token，Codex 在下一个请求之前本地压缩（一个让模型写摘要的请求），再带着摘要答完，三次上游调用都是 chat completion。
  - `toolong`、`overflow`、`overflow-range`：上游的「输入过长」以 `context_length_exceeded` 到达，Codex 提示上下文已满，与透传时相同。
    `cut`：每次都收到 `response.failed`，Codex 重连 5 次后报错，调用记录是 6 行 `upstream_stream_error`，也与透传时相同。
  - 与透传路径一样，脚本里读文件的命令被本机 Codex 的执行策略拒绝（`blocked by policy`），带回来的工具结果是这条拒绝：验证到的是工具往返，不是文件内容。
- **语料与单元测试**：上面这些请求的形状存在 `tests/fixtures/model_gateway/clients/codex-0.172.0/bridge-*.json`，由
  `tests/unit/test_model_gateway_client_corpus.py` 回放；转换、事件流、选部署由 `tests/unit/test_model_gateway_responses_bridge.py` 覆盖。
  真实的 OpenAI SDK 读桥的整段和流式应答由集成测试 `tests/integration/test_model_gateway.py` 覆盖。
- **Open Responses 验收**（套件提交 `dce9ddb`，`tests/manual/model_gateway_open_responses.py --scripted --runner node`，上游是只会说 chat completions 的替身）：
  10 项 HTTP 测试过 9 项，其中 `streaming-response` 把每个事件按规范的 schema 校验，`tool-calling` 要求输出里有 `function_call` 项；
  不过的 1 项是 `compact-response`，原因是桥没有压缩接口。
- **真实上游：通义 `qwen-plus`**（走桥，Key 是本地库里登记的通义连接的；上游每次被调的都是 `…/compatible-mode/v1/chat/completions`）：
  - Open Responses 验收（2026-12-04，`--runner node`）：10 项 HTTP 测试过 9 项，不过的 1 项是 `compact-response`，桥没有压缩接口。
  - 直接请求（2026-12-06，7 个到达模型的请求全部 200）：Codex 那样的流式请求（`developer` 消息、`reasoning.effort: medium`、函数工具加一个 `namespace` 加 `web_search`）
    得到一个 `function_call`；带着它和工具结果的后续请求得到文本作答。这两种正是通义自己的 Responses 接口对这个模型拒绝的请求。
    模型调用命名空间成员时回来的是 `name` 加 `namespace`；`max_output_tokens` 以 `max_tokens` 到达；`text.format` 的 JSON schema 得到 JSON；
    对话中途的 `developer` 消息被接受。带 `input_image` 的请求也是 200，但这个模型不读图（输入只计 17 个 token，把红色方块答成黑色），网关不做预检。
    `previous_response_id` 和 `/responses/compact` 各返回 400（`stored_responses_unavailable`、`compaction_unavailable`），没有调用上游。
    通义没有返回思考（它忽略 `reasoning_effort`，这个模型默认不思考），所以思考的往返在真实上游下没有验证到。
  - 真实的 Codex 0.172.0（2026-12-06，`--live`，`/v1` 和 `/codex/v1` 两个入口）：文本两次都答 pong。读文件和并行读两个文件共三次运行，每次模型先说一句话再发命令，
    Codex 把结果带回，模型换一条命令再试，三到四个来回后作答，13 次上游调用全部 200。三次运行里每条命令都被本机 Codex 的执行策略拒绝（`blocked by policy`），
    模型最后答的是「读不了」：验证到的是真实模型下的多轮工具往返，不是文件内容。读两个文件时模型把它们写进了一条命令，没有发出并行调用。
    通义在 chat completions 上对这个模型有隐式缓存，同一会话的第二个请求起 9259 个输入 token 命中 9088 个，Codex 和调用记录里都看得到。
  - 没有对真实上游跑的：通义的 `qwen-flash`、`qwen-max` 和它转售的模型，其它厂商，以及并行工具调用、思考的往返和上下文将满时的压缩。
- **真实运行的数据面**（2026-12-06，9390 从主干 `0712f4cf` 重启之后；经管理接口建一把只能调 `qwen-plus` 的临时 Key，做完撤销）：
  带 `previous_response_id` 的请求得到 400 `stored_responses_unavailable`（只有桥会这样答）；Codex 那样的流式请求（`reasoning.effort`、函数工具、`namespace`、`web_search`）
  和带工具结果的后续请求都是 200。真实的 Codex 0.172.0 经 `/codex/v1`（有模型目录，所以它发 `reasoning.effort`）答 pong，
  这正是 12-04 在同一个后端上重连 5 次后报错的那个场景；读文件的一次运行 4 个请求全部 200，命令同样被本机的执行策略拒绝。
  调用记录里这把 Key 有 8 行：1 行 400、7 行 200，客户端认作 Codex，费用按价格表算出，同一会话的第二个请求起 8793 个输入 token 命中缓存 8640 个。
  管理接口所在的 8123 没有重启。

### 重排序（`/v1/rerank`）

重排序没有 OpenAI 的标准接口，事实标准是 Cohere 和 Jina 的形状，LiteLLM、Xinference、vLLM、SiliconFlow 都用它：
请求 `{"model", "query", "documents", "top_n", "return_documents"}`，响应 `{"results": [{"index", "relevance_score"}]}`。网关接受的就是这个形状。

- **地址规则与对话不同**（`catalog.py` 的 `_RerankRule`）：各厂商的重排序驱动各自从登记的地址推出请求地址，不共用对话的根地址，所以每条规则复刻一个驱动，
  并由契约测试逐个比对（`tests/unit/test_model_gateway_rerank.py`）：

  | 厂商 | 请求地址 |
  |---|---|
  | `OpenAI-API-Compatible`、`LocalAI`、`SILICONFLOW`、`FuturMix` | 登记的地址后补 `/rerank`（已以它结尾则不补）；后两家留空时用公开地址 |
  | `Xinference` | 去掉末尾的 `/rerank`、补上版本段，再补 `/rerank` |
  | `VLLM` | 登记的地址后加 `/rerank`：驱动把地址交给 Cohere 客户端，客户端把它当作带版本的根地址（契约测试用本地服务实测得到） |
  | `PPIO` | 在登记根地址后补一次 `/rerank`，默认根地址为 `https://api.ppinfra.com/v3/openai` |
  | `NovitaAI` | 登记地址以 `/openai` 或 `/v1` 结尾时补 `/rerank`，其余地址原样使用。留空时用公开重排序地址 |
  | `GiteeAI`、`302.AI`、`Jiekou.AI` | 登记的地址本身就是请求地址；留空时用该厂商的公开重排序地址 |
  | `Tongyi-Qianwen` | DashScope 原生的 `…/api/v1/services/rerank/text-rerank/text-rerank`，主机的换算与驱动一致 |

  `LM-Studio` 的重排序驱动是空实现，不收录。其余厂商没有重排序驱动。
- **通义千问需要转换协议**（`api/model_gateway/rerank.py`）：DashScope 只有 `qwen3-rerank` 有兼容形状的接口，原生接口才覆盖全部重排序模型，
  驱动用的也是原生接口。网关把请求改成 `{"model", "input": {"query", "documents"}, "parameters": {…}}`，把 `output.results` 和 `usage.total_tokens` 改回调用方的形状
  （`usage.total_tokens` 和 `meta.tokens.input_tokens` 都给）；4xx 的 `{"code", "message"}` 放进网关的错误信封。`qwen3-rerank` 不接受 `return_documents`，与驱动一样不发。
  其他厂商的请求和响应原样透传。
- **用量**：先读 `usage`（Jina、DashScope），没有时读 `meta.tokens`（Cohere、SiliconFlow）。只报了 `meta.billed_units.search_units` 的按次计费记为未知，
  这类价格也没有（第 6 节的未做项）。
- 选部署、换部署重试、限额、调用记录与其他端点相同，调用记录的 `endpoint` 是 `rerank`；`/v1/models` 里重排序模型的 `architecture.modality` 是 `text->scores`。
- **健康检查**：一条查询加一篇文档、`top_n: 1`，按上游自己的请求形状发。
- 没有做：Cohere v2 的 `/v2/rerank` 路径；多模态重排序（`qwen3-vl-rerank` 的图片文档）；不在上表的厂商。
- 真实上游：通义千问已跑过（2026-12-01，`gte-rerank-v2` 与 `qwen3-rerank`，登记的是兼容根地址）：都返回 200，把相关文档排在第一，用量来自上游。
  其余厂商只有契约测试和受控的假上游。

### 视觉模型（image2text）

识图不是单独的端点。模型管理里的 `image2text` 是「会读图的对话模型」：`core/llm` 的视觉驱动对它发的就是带图片内容块的
chat completions。所以网关把它当作 `chat` 端点能服务的另一种登记能力，同类网关也都把视觉当作对话模型的能力标记
（LiteLLM 的 `supports_vision`、OpenRouter 的 `input_modalities`）。

- **调用方式**：`/v1/chat/completions` 的 `image_url` 内容块，或 `/v1/messages` 的 `image` 内容块（base64 或 URL，
  由 LiteLLM 适配器转成 `image_url`）。请求体原样透传，网关不解析、不下载、不改写图片。
- **只登记了 `image2text` 的模型**（自部署视觉模型常这样登记）可以调用：解析配置时先按 `chat` 取，取不到再按 `image2text` 取，
  上游路径都是 `chat/completions`。这类模型也接受纯文本请求。选部署、限额、调用记录与其他对话模型相同，`endpoint` 仍是 `chat.completions` 或 `messages`。
- **收录范围**：只有在 `core/llm` 里有视觉驱动、且该驱动在同一根地址上调 chat completions 的厂商，才转发它的 `image2text` 登记：
  五个自部署厂商、`OpenAI`、`Tongyi-Qianwen`、`Moonshot`、`ZHIPU-AI`、`SILICONFLOW`、`StepFun`、`01.AI`、`BaiduYiyan`、`Tencent Hunyuan`、`FuturMix`。
  其余厂商没有视觉驱动，平台自己也用不了它们的纯 `image2text` 登记，目录里显示 `endpoint_not_supported`；它们同时登记为 `chat` 的视觉模型不受影响。
  契约测试逐个比对视觉驱动与网关的地址和模型名。`ZHIPU-AI` 的视觉驱动不理会登记的地址、总是调公开根地址，网关则和对话一样使用登记的地址。
- **不做预检**：网关不检查「非视觉模型收到了图片」，上游的 400 原样返回，与不改写请求参数的原则一致。
- **`/v1/models` 的 `architecture`**：OpenAI 的模型对象不带能力信息，所以按 OpenRouter 的字段给出
  `{"modality": "text+image->text", "input_modalities": ["text", "image"], "output_modalities": ["text"]}`；
  不读图的对话模型是 `text->text`，向量模型是 `text->embeddings`。带 `anthropic-version` 头的 Anthropic 分页形状不变。
- **请求体上限**：图片以 base64 放在请求体里，`max_request_bytes` 默认从 10 MiB 调到 32 MiB，即 Anthropic Messages API 文档记载的上限
  （OpenAI 的图片文档写的是单次请求 512 MB）。请求体整段读入内存，调大前按并发估算占用；上游自己的上限更小时，它的 413 原样返回。
- **费用和用量**：上游把图片折算进 `prompt_tokens`，按 token 的计费直接适用；按张计价的模型没有价格（第 6 节的未做项）。
- **健康检查**：纯 `image2text` 模型用对话探测，纯文本、`max_tokens: 1`，不发图片。
- 没有做：单独的图片描述端点（没有对应的标准协议）；`/v1/responses` 的 `input_image`；
  视频输入（通义的视觉驱动另走 DashScope 原生接口处理视频，网关只透传 OpenAI 兼容接口接受的内容）。
- 真实上游用 `tests/manual/model_gateway_live.py` 的 `MODEL_GATEWAY_LIVE_VISION_MODEL` 手动跑。通义千问已跑过
  （2026-12-01，`qwen3.5-plus` 只登记为 `image2text`，默认地址，OpenAI SDK 经 `/v1/chat/completions` 发一张内联 PNG）：
  返回 200 并答对图片内容，用量来自上游，`prompt_tokens_details.image_tokens` 原样到达调用方。
  `/v1/messages` 的 `image` 块（转换成 `image_url`）也对它跑过（2026-12-02，真实 Anthropic SDK，答对图片内容）。

### 图像生成（`/v1/images/generations`）

生图模型在模型管理里登记为 `image_generation`（`api/db/model_contract.py`）。这个名字是 LiteLLM 价格表的 `mode`，也是 OpenAI 托管工具的名字。
它的位值是 `1 << 16`：RAGFlow 的 Go 实现已把 128、256 分给 `decision`、`scoring`，且没有生图类型，所以放在上游够不到的高位。
它没有租户默认模型，由每次调用指明。

对外是 OpenAI Images API 的形状。同类网关对外都用它（LiteLLM、new-api、Portkey），火山方舟自己的生图接口也是这个形状。
OpenAI 和方舟使用下列透传规则。万相、Gemini 与 FLUX 走[原生图片适配](media.md#原生图片适配)，统一校验参数、参考图与蒙版，整段返回结果。

- **透传**：请求只把 `model` 换成上游模型名，其余参数（`prompt`、`size`、`quality`、`n`、`background`、`output_format`、`moderation`、
  `stream`、`partial_images`，以及厂商自己的扩展参数）原样转发；响应原样返回。网关不解析、不保存、不转存图片：
  上游给 `b64_json` 就是 `b64_json`，给有时效的 `url` 就是那个 `url`，保存是调用方的事。
- 网关只经 `catalog` 读取模型配置。OpenAI 和方舟的请求地址都是根地址下的 `images/generations`。
  平台的生图驱动经 OpenAI SDK 调用同一地址。其他三家共用 `common/image_providers`，网关独立于 `core/llm`。
  目录按提供方和具体型号判断可用能力，未收录的型号不开放调用。
- 方舟的生图默认地址是 `https://ark.cn-beijing.volces.com/api/v3`。视频另走异步任务接口。
  它的对话模型仍不转发：方舟的对话调用可以按凭据里写的接入点而不是模型名寻址，网关不做这层解析。
  方舟连接登记的凭据可能是带接入点的信封，转发前先取出其中的 key（规则的 `credential`，解析器是 `common/volc_auth.py`，
  与平台驱动共用；网关仍不依赖 `core/llm`）；解不出来时这个部署是 `invalid_credential`。
  方舟自己的字段（`image`、`watermark`、`seed`、`optimize_prompt_options`、`layer_decomposition` 及其选项、`safety_identifier` 等）
  放在请求体顶层，随请求原样到达，LiteLLM 和 new-api 的原生路径也是这样；所以带参考图的改图和图层拆分经这个端点就能用；方舟没有 `images/edits`，用它的模型调改图端点会被拒绝（见下面的图像编辑）。
  方舟会静默忽略 `n`，当前的 Seedream 5.5 拒绝 `stream`：网关都不处理（LiteLLM 把 `n` 拆成多次调用，new-api 直接拒绝），原样转发、原样返回。
  应答里的 `url` 是 24 小时过期的签名链接，要长期保存的调用方应请求 `response_format: b64_json` 或自己转存。
- **流式**（`stream: true`）：上游发 `image_generation.partial_image` 和 `image_generation.completed` 事件，没有 `[DONE]`。
  一个事件就是一整张图的 base64，几 MB，所以逐块直接转发，不像对话流那样攒够一行再发（`usage.py` 的 `ImageUsageTap`）；
  用量在 `completed` 事件里，网关只留每个事件开头和结尾各 8 KiB 来读它。网关不往请求里加 `stream_options`：图像请求没有这个参数。
- **用量**（`usage.py` 的 `image_usage_from_payload`）：按 OpenAI SDK 的 `ImagesResponse.usage` 读 `input_tokens`、`output_tokens`、`total_tokens`，
  记入调用记录的三个 token 列。`usage_details` 里保留 `input_tokens_details`、`output_tokens_details`（文本与图像 token 的拆分），
  并记 `generated_images`（张数；字段名取自火山方舟 SDK，上游没报时数 `data` 的条数）、`size`、`quality`、`output_format`。
  方舟另报 `input_images`（读入的参考图张数），并在每张图旁边给出它的 `size`；两者记为 `input_images` 和 `image_sizes`（每张输出图的「宽x高」），
  按张计价靠它们。输出没有拆分时全部算作图像 token（火山方舟如此，LiteLLM 也这样处理）。不报 token 的上游，token 为空、`usage_source` 为 `unavailable`，张数照记。
- **费用**：按 token 计价的模型，图像 token 按价格表里的图像单价计；按张计价的模型（方舟的 Seedream）按读入和生成的张数计，见第 6 节。
- **目录里的价格**：`pricing` 另带 `input_cost_per_image_token`、`output_cost_per_image_token`（LiteLLM 的字段名），
  价格没有单列图像单价时为 `null`，表示图像 token 按文本价计（管理者自定的价格就是这样）。生图模型没有文本输出价，
  只看 `output_cost_per_token` 会读成 0；Web 的价格列对生图模型在输出位显示图像输出 token 价，悬浮列出文本输入、
  图像输入、图像输出三项。按 token 计价的生图模型这样展示，与 OpenRouter、Vercel AI Gateway 的模型列表一致；
  不把 token 价折算成每张价。按张计价的模型，`input_cost_per_token`、`output_cost_per_token` 为 `null`，另带
  `input_cost_per_image`（每张参考图）和 `output_cost_per_image`（`[最低, 最高]`，各档里最便宜和最贵的每张价）；
  Web 显示成「$0.0186 – $0.0329 / 张」，悬浮列出每张输出图和每张参考图的价格。
- **健康检查**：不探测，见下面的后台健康检查。
- `/v1/models` 对支持参考图的生图模型返回 `architecture.modality` 为 `text+image->image`，
  其余是 `text->image`。依据是地址规则（`catalog.py` 的 `reference_images`），不是价格表的读图标记；
  管理目录的 `supports_vision` 说的是对话里读图，只登记为 `image_generation` 的模型不标「视觉」。
- **同名的两个连接**：同一个模型名登记在两个连接上时，它们是这个名字的两个部署（第 3 节的多部署），调用会在两者之间分配；
  用来试验的连接不想接流量就停用它，或在模型设置里关掉。
- 透传调用沿用通用的路由、重试、限额和调用记录。原生适配器发出请求后不会再尝试其他部署。生图调用的 `endpoint` 是 `images.generations`。
  首包超时 `first_response_timeout_seconds`（默认 600 秒）足够高质量大图；非流式的应答整段读入内存。
- **内容标识**：网关不改图，不加水印或元数据标识。经网关取图的调用方自己负责生成内容的标识义务。
- FLUX 在当前请求内轮询。Chat Completions 原生图像输出计量和旧接口 `/v1/images/variations` 尚未覆盖。
- 真实上游用 `tests/manual/model_gateway_live.py` 的 `MODEL_GATEWAY_LIVE_IMAGE_MODEL` 手动跑，对 OpenAI 每次是四张真实计费的图（生成两张，再改图两张，见下面的图像编辑）。OpenAI 已跑过
  （2026-12-14，`gpt-image-2.6-sunburst`，默认地址，OpenAI SDK 2.30.0 经网关整段和流式各要一张 `1024x1024`、`quality: low` 的图）：
  都返回 200 和 PNG；用量来自上游（15 个输入文本 token、824 个输出图像 token），调用记录里每张 0.024795 美元，与价格表的算法一致；
  流式的完成事件约 109 万字符，超过对话流的 1 MiB 行缓冲，用量照常读出。这次请求了 `partial_images: 1`，上游没有发中间图事件
  （生成够快时不发），所以中间图事件只有单元测试覆盖。
- 火山方舟也跑过（2026-12-16，`MODEL_GATEWAY_LIVE_FACTORY=VolcEngine`，`doubao-seedream-5-5-261028`，默认地址，OpenAI SDK 经网关，
  方舟的字段放在 `extra_body`）：生成一张 `1K` 的图、带一张参考图改图、把一张图拆成底图加一个图层，三次都是 200 和 PNG；
  调用记录里用量来自上游（4096、4096、8191 个输出 token），`usage_details` 记下张数、参考图张数和每张图的尺寸，
  费用分别是 0.018571、0.025714、0.044286 美元，即一张 1K 图、一张图加一张参考图、两张图加一张参考图，与价格表的算法一致。
  这三次不是流式（5.5 不支持）。价格来自这次拉到的 LiteLLM 价格表：随依赖安装的 1.111.1 那份没有 Seedream 条目。

### 图像编辑（`/v1/images/edits`）

改图对应 OpenAI SDK 的 `images.edit()`。请求体使用 `multipart/form-data`，图片作为带文件名的分片上传。
下列透传规则适用于 OpenAI。其他厂商的[参数、尺寸和蒙版](media.md#原生图片适配)由原生协议适配器处理。

- **只换模型名，其余原样重发**：分片的名字、顺序、文件名、内容类型和每个字节都照调用方发来的重发，只把 `model` 字段的值换成上游模型名。
  网关不认识的字段也照发，`partial_images`、`markup`、`input_fidelity` 和以后新增的字段都不需要改网关；
  `image` 不改写成 `image[]`（SDK 发一张图用 `image`，多张用 `image[]`）。
  同类网关多是解析后按已知字段重建表单，新字段要等它们跟进：LiteLLM 丢过 `partial_images`（#57474）、把 `markup` 文件当文本发出（#53809），
  new-api 重建时文件名没有转义（#7246）。Portkey 整个表单原样转发，不换模型名也不计费。这里读出分片再原样写回，取两者之间。
- **读取**：用 Starlette 的表单解析器，超过 1 MiB 的文件落临时文件，不留在内存里，请求结束时关闭。
  没有文件名的分片，Starlette 会当文本解码，二进制内容解码再编码就不是原来的字节；这类分片在这里保留原始字节和它的内容类型
  （`multipart.py` 的 `_Parser` 覆盖了解析器的 `on_part_end`，升级 Starlette 时由 `tests/unit/test_model_gateway_multipart.py` 把关）。
  这类分片和文本字段一样留在内存里，单个不超过 1 MiB（Starlette 的 `max_part_size`），超过返回 400；带文件名的文件不受这个限制。
  文件名里的引号、反斜杠和控制字符按 httpx 的写法转义，OpenAI SDK 用的就是它。
- **大小上限**：`max_image_request_bytes`，默认 128 MiB（new-api 的 `MAX_REQUEST_BODY_MB` 同值；OpenAI 文档是最多 16 张、每张 50 MB），
  与 JSON 请求的 `max_request_bytes` 分开。先看 `Content-Length`，没有声明长度的边读边数，超过返回 413 `request_too_large`，不转发。
  每张图的格式和大小是上游的规则，网关不校验，上游的 4xx 原样返回。
- **只接受表单**：JSON 请求体返回 415 `unsupported_media_type`（LiteLLM、new-api 另收 JSON 形状的改图请求，OpenAI SDK 不发，不做）；
  读不出来的表单返回 400 `invalid_multipart`。
- OpenAI 在根地址下的 `images/edits` 接收原始表单。万相、Gemini 和 FLUX 由 `native_images.py` 校验参数并转换。
  火山方舟的参考图放在生成请求里，没有这个端点；用它的模型调这里返回 400 `model_endpoint_mismatch`，错误信息指向 `/v1/images/generations`。
  原生适配器只接受文件上传，不抓取调用方提供的远程图片地址。
- **换部署重试**：一个部署失败后，同一份表单从头重读，换上下一个部署的模型名重发；选部署、重试次数、冷却、限额与其他端点相同。
  请求带 `Content-Length` 发出，不用分块传输。首包超时 `first_response_timeout_seconds` 从开始发送算起，包含上传的时间。
- **流式**（表单字段 `stream` 的值是 `true`）：事件是 `image_edit.partial_image` 和 `image_edit.completed`，处理与图像生成的流相同。
- **用量与费用**：与图像生成是同一套代码。上游把读入的图折算成 `input_tokens_details.image_tokens`，按价格表的图像输入价计。
  上游只报 token、不报读了几张图，所以 `usage_details` 里的 `input_images`（表单里 `image`、`image[]` 文件的个数）和
  `mask: true`（带了蒙版时）取自请求本身，失败的调用也记；它们不参与计价。
- **调用记录**的 `endpoint` 是 `images.edits`；管理目录里 OpenAI 生图模型的 `endpoints` 是 `images.generations` 和 `images.edits`，
  Web 的调用记录显示为「图像编辑」。
- 改图端点不接受 JSON 请求体。
- 真实上游：`tests/manual/model_gateway_live.py` 的 `MODEL_GATEWAY_LIVE_IMAGE_MODEL` 在生成两张图之后改图两次。OpenAI 已跑过
  （2026-12-17，`gpt-image-2.6-sunburst`，默认地址，OpenAI SDK 2.30.0 经网关）：一张图加蒙版，整段返回；两张图（`image[]`），流式返回。
  都是 200 和 PNG，用量来自上游（读入 1024 和 1280 个图像 token，各输出 824 个），`usage_details` 记下 `input_images` 1 和 2 以及 `mask`，
  费用 0.033037 和 0.035135 美元，与价格表的算法一致。流式这次请求了 `partial_images: 1`，上游只发了 `image_edit.completed`，
  中间图事件只有单元测试覆盖。

### 语音转写（`/v1/audio/transcriptions`）

登记能力是 `speech2text`，对应 OpenAI SDK 的 `audio.transcriptions.create()`。OpenAI 目前推荐两个模型，用法不同
（[语音转写指南](https://developers.openai.com/api/docs/guides/speech-to-text)，2026-12-24 核对）：

| 模型 | 端点 | 价格 |
|---|---|---|
| `gpt-transcribe` | 录音；也可以在实时会话里按段转写 | 每分钟 0.0045 美元 |
| `gpt-live-transcribe` | 只有实时会话，边说边出字 | 每分钟 0.017 美元 |

`whisper-1`、`gpt-4o-transcribe` 一系和 `/v1/audio/translations` 由 OpenAI 定在 2027-02-26 停用，所以预置目录不再新增它们，
网关也没有翻译端点。已经登记的 `whisper-1` 在停用前照常可用。

- **只换模型名，其余原样重发**：与图像编辑是同一套表单代码，`prompt`、`keywords`、`languages`、`language`、`include[]`、
  `chunking_strategy` 和以后新增的字段都不需要改网关。应答和流式事件逐字节返回，上游的 4xx 原样返回。
- **一个模型能用哪个端点**看 LiteLLM 价格表的 `supported_endpoints`（`directory.py` 的 `transcription_endpoints`），不写死模型名：
  OpenAI 的 `/v1/models` 不说明这一点。价格表里没有的模型按「只收录音」处理。用错端点返回 400 `model_endpoint_mismatch`，
  错误信息指向另一个端点。目录和 `/v1/models` 的 `endpoints` 按同一规则给出录音、实时或两者。
- **收录范围**：在 `core/llm` 里有语音驱动、且驱动调的就是这个 OpenAI 端点的厂商：`OpenAI`、`ZHIPU-AI`、`StepFun`、`GiteeAI`、
  `CometAPI`、`DeerAPI`、`FuturMix`、`Xinference`，契约测试逐个与驱动比对地址。`SILICONFLOW`、`VLLM`、`OpenAI-API-Compatible`、`LocalAI`
  没有语音驱动（平台内的语音转文字和模型管理里的「验证」不支持它们），按它们自己的文档收录，地址用对话模型的根地址。
  通义的语音识别走 DashScope 自己的协议，目录里显示 `endpoint_not_supported`（第 11 节）。
- **`response_format=text`**：OpenAI 用纯文本应答时不带用量，这次调用就算不出费用。所以网关向上游要 JSON，把其中的 `text`
  加一个换行以 `text/plain` 返回，与 OpenAI 的纯文本应答一致。`srt`、`vtt` 没有对应的 JSON 可取，原样透传，用量记为 `unavailable`，不估算；
  `gpt-transcribe` 本来就不接受这两种格式。
- **伪装成文件的字段**：`model`、`n`、`response_format`、`stream`、`user` 若带文件名（哪怕是空的）就返回 400 `invalid_multipart`，图像编辑也一样。
  Starlette 把带空文件名的分片当文件，用 Go 或 aiohttp 写的服务把它当普通字段：两边会读出不同的模型名，绕过按模型的权限和计价。
- **大小上限**：`max_audio_request_bytes`，默认 128 MiB，超过返回 413 `request_too_large`。OpenAI 自己的上限是 25 MB，由它拒绝；
  留出余量是给自部署服务的。超过 1 MiB 的文件落临时文件，不留在内存里。没有文件名的分片单个不超过 `max_request_bytes`
  （默认 32 MiB；说话人参考音频以 data URL 放在文本字段里）。
- **用量**：上游报时长（`{"type": "duration", "seconds": 8}`）或报 token（`{"type": "tokens", …}`），照它报的记。时长记在
  `usage_details.audio_seconds`，token 列留空，不把秒数折算成 token。没有 `usage` 但有 `duration` 的应答（`verbose_json`）取 `duration`。
  `usage_details.audio_bytes` 是录音文件的大小，取自请求本身，失败的调用也记。
- **流式**（表单字段 `stream` 是 `true`）：用量在 `transcript.text.done` 事件里。OpenAI 在流的末尾发 `data: [DONE]`，它的文档没写，实测有。
- **健康检查**发一秒静音，见下面的「后台健康检查」。
- **换部署重试、冷却和限额**与其他端点相同；按时长计费的调用没有 token，见第 7 节。

### 实时转写（`/v1/realtime`）

`GET /v1/realtime?intent=transcription` 升级为 WebSocket，是 OpenAI Realtime API 的转写会话：调用方边说边发
`input_audio_buffer.append`，文字以 `conversation.item.input_audio_transcription.delta` 陆续返回。OpenAI SDK 的
`realtime.connect(extra_query={"intent": "transcription"})` 改 `base_url` 即可用。实现在 `api/model_gateway/realtime.py`。

- **事件原样转发**，唯一的改动是调用方 `session.update` 里的模型名换成上游模型名。网关读不懂的事件（不是 JSON 对象，或是二进制帧）当场以
  `error` 事件回答，不转给上游：上游不能从里面读出网关没看到的模型名。
- **模型名在会话里，不在地址里**：OpenAI 的转写会话由 `session.update` 的 `session.audio.input.transcription.model` 指定模型。
  所以网关先自己发 `session.created`，留住调用方的事件，读到模型名才去连上游，并去掉上游重复的 `session.created`。
  60 秒内没有说出模型名、或留住的事件超过 1 MiB，以 `missing_model` 结束。地址里带 `model=` 也可以（OpenAI 的 Node SDK 总是带），这时立刻连上游。
- **语音检测**（`turn_detection`）也原样转发，`speech_started`、`speech_stopped` 里的毫秒数是上游给的，网关不改也不修正。
  怎么用、怎么换算成开口和说完的时间，见[语音转写接入指南](speech.md#语音检测)。
- **一个会话一个模型**：中途换模型以 `error` 事件 `session_model_fixed` 拒绝，会话继续。权限、价格和限额是按第一个模型定的。
- **凭据**：`Authorization` 头；浏览器不能给 WebSocket 加头，用 OpenAI 的写法，把 Key 放在子协议 `openai-insecure-api-key.<Key>` 里。
  应答只选 `realtime` 这个子协议，不回送 Key。临时凭据（`client_secrets`）没有做。
- **拒绝的形状**照 OpenAI：先一条 `error` 事件，再关闭连接。Key 不对用 3000，其余的请求问题用 4000，上游或网关的故障用 1011；
  关闭原因是 `<type>.<code>`。
- **用量**：OpenAI 在一段音频提交（`input_audio_buffer.commit`，或开着语音检测时由它判断）之后才报这一段的时长，而实时模型的文字在提交之前就发出来了。
  调用方拿到文字、没有提交就离开时，网关替它提交一次，最多等 5 秒，让上游报出时长。
  有一段始终没有报时长时（上游断线、这一段转写失败、5 秒内没答），已知的部分照样计费，`usage_source` 记为 `unavailable`，表示不完整。
  已知缺口：调用方用 `input_audio_buffer.clear` 清掉的音频，上游不报用量，网关也就不知道。
- **一个会话是一次调用**：开始时检查权限、限额和配额，占一个并发名额直到结束；结束时写一行调用记录，用量是各段之和。
  `endpoint` 是 `realtime`，状态码 200；上游接下会话之前调用方就离开的记 499。`duration_ms` 是会话的时长，取决于人说了多久，所以概览的耗时分位不计入。
  配额在会话中途用完不会切断会话，下一次才拒绝。
- **时长**：`total_timeout_seconds` 也是一个会话的最长时间，到时网关先提交未提交的音频再以 `session_expired` 结束。OpenAI 自己的上限是 60 分钟。
- **不等不动的一方**：上游或调用方超过 `stream_idle_timeout_seconds` 不收数据，会话就结束：上游不收记 `upstream_timeout`，调用方不收按离开处理。
  关闭连接最多等 5 秒，之后直接切断。会话还在打开时调用方离开，网关立刻放弃打开，不等上游。
- **选部署**：打开会话失败（连不上、凭据被拒、上游报错）时换下一个部署；会话打开之后不再换。
- **只做转写会话**：语音对话（`intent` 不是 `transcription`）返回 `unsupported_session`；WebRTC 和 SIP 没有做。
- 反向代理要放行 WebSocket 升级，并把读超时调到会话的长度以上。
- **录音不要整段推进实时会话**：实测把 177 秒录音一次发给 `gpt-live-transcribe`，它只转写了前 34 秒，没有报错。平台内的语音转文字
  （`core/llm/sequence2txt.py`）因此对只收实时音频的模型直接报错并提示换模型；模型管理里的「验证」改为打开一个会话、不发音频，不产生费用。

真实上游（2026-12-24，默认地址，OpenAI Python SDK 经网关，`tests/manual/model_gateway_live.py` 的 `MODEL_GATEWAY_LIVE_SPEECH_MODEL` 和
`MODEL_GATEWAY_LIVE_REALTIME_MODEL`）：7.08 秒的英文录音，`gpt-transcribe` 整段、流式、纯文本三次都返回全文，上游各报 8 秒，费用各 0.0006 美元；
`gpt-live-transcribe` 按说话的速度发送，3.5 秒时出第一段字，全文正确，报 8 秒，费用 0.002267 美元。

### 语音合成（`/v1/audio/speech`）

登记能力是 `tts`，对应 OpenAI SDK 的 `audio.speech.create()`：发一段文字，收到边生成边返回的声音。对外只有这一个端点，
上游分两种，调用方看不出区别：

| 上游 | 怎么走 |
|---|---|
| 有 `audio/speech` 端点的服务（自部署的 vLLM-Omni、Kokoro、Xinference，以及智谱、硅基流动等） | 只换模型名，其余原样转发，声音逐块返回 |
| 只在 Realtime 会话里说话的模型（OpenAI 的 `gpt-realtime-*`） | 网关打开会话让它照读，再按这个端点的样子作答。实现在 `api/model_gateway/speech.py` 和 `common/realtime_speech.py` |

**为什么 OpenAI 要走会话。** 这个端点上的 `tts-1`、`tts-1-hd`、`gpt-4o-mini-tts` 全部在 2027-01-06 停用，OpenAI 指定的替代是
`gpt-realtime-2.1-mini`，它不在 `/v1/audio/speech` 上（[停用列表](https://developers.openai.com/api/docs/deprecations)，2026-12-24 核对，
真实接口同样返回 404）。所以预置目录只列下面两个，不再列旧模型；已经登记的旧模型在停用前照常透传。

| 模型 | 文本输入 | 声音输出 | 约合每分钟声音 |
|---|---|---|---|
| `gpt-realtime-2.1-mini`（推荐） | 每百万 token 0.60 美元 | 每百万 token 20 美元 | 0.024 美元 |
| `gpt-realtime-2.1` | 4 美元 | 64 美元 | 0.077 美元 |

两种上游共同的：

- **应答是文件，不是文字**：中途失败时没有办法在里面写错误，所以网关不发正常的结尾、直接断开，任何 HTTP 客户端都会报「应答不完整」，
  不会把半截声音当成全部。`stream_format` 是 `sse` 时以错误事件结束。
- **用量**：每次调用都记 `usage_details.input_characters`（文字的长度，不记文字本身）。价格表按字符计价的模型用它算费用，不看上游报什么。
  按 token 计价而上游又只返回声音时，应答里没有用量，记为 `unavailable`，不估算；要用量就请求 `stream_format: "sse"`。
- **流式**：声音总是边生成边返回；调用记录里 `stream` 只在请求了事件（`stream_format: "sse"`，或自部署服务用的 `stream: true`）时为真。
- **收录范围**：`core/llm` 里的语音驱动调的就是这个端点的厂商（`OpenAI`、`SILICONFLOW`、`StepFun`、`CometAPI`、`DeerAPI`、`FuturMix`、`Xinference`），
  契约测试逐个与驱动比对地址；`VLLM`、`OpenAI-API-Compatible`、`LocalAI`、`ZHIPU-AI`、`GiteeAI` 没有驱动，按它们自己的文档收录，
  地址与对话模型同根。通义的语音合成走 DashScope 自己的协议，目录里显示 `endpoint_not_supported`。
- 音色、语速和文字长度的规定各家不同，由上游判断，拒绝原样返回。

只属于会话的：

- **照读，不回答**。这些是对话模型，直接给一段文字，它会去回答。网关按 OpenAI 的提示词指南，把文字放进 JSON 的 `response_text`、
  带上 `require_repeat_verbatim`，并在 `session.update` 里说明只读不答。真实接口上 40 段故意刁难的短文（提问、命令、代码、数字、多语言）37 段一字不差，
  其余三段是两段 JSON 和一个网址。
- **仍不保证逐字**，OpenAI 自己也这样说明。网关把上游报告的文字与原文比对（不计标点、大小写和空白），不一致时在
  `usage_details` 记 `verbatim: false`，不重读：声音已经发出去了。网址、符号读成口语也会这样记。要求一字不差的场合应自己核对。
- **长文分段**：一次给 2000 个字符以上，三次里有两次漏掉整句；1200 以内没有漏过。所以按句子切成不超过 1000 字符的段，在同一个会话、
  同一个音色里依次读，`usage` 是各段之和。整行没有句末的（一长串数据），退到逗号、冒号和空格，但不从数字中间切开。
- **一次请求最多 15,000 个字符**，超过返回 400 `string_above_max_length`；OpenAI 自己的端点是 4096 个。OpenAI 的会话最长 60 分钟，
  而边下载边播放的调用方会让会话一直开到播完，这个长度的中文播出来不到一小时。更长的文字分几次请求。
- **没有文字可读的输入**（空白、只有标点）返回 400 `empty_string`，因为模型遇到它会自己编词。
- **`instructions` 只该描述声音**（语气、语速、口音）。网关告诉模型它不能增删文字，实测描述声音的写法两个模型都逐字照读；
  调用方若明说「结尾加个笑话」「只读第一句」，`gpt-realtime-2.1-mini` 会照办，日志里是 `verbatim: false`。
- **音色**是 `alloy`、`ash`、`ballad`、`coral`、`echo`、`sage`、`shimmer`、`verse`、`marin`、`cedar`，OpenAI 推荐最后两个。
  旧端点的 `fable`、`nova`、`onyx` 在会话里没有，返回 400 并列出可用的，不悄悄换成别的。`voice` 不填时由上游决定。`speed` 是 0.25 到 1.5。
- **格式**与端点相同：`mp3`（默认）、`opus`、`aac`、`flac`、`wav`、`pcm`。会话只给 24 kHz 的 PCM，由 PyAV（自带 FFmpeg）边收边编码；
  `wav` 和 `pcm` 不经过编码。
- **先有声音再应答**：第一段声音到了才发 200，之前的拒绝（音色、凭据、限流）都有自己的状态码，也可以换下一个部署。
- **读得比播得快**，约八倍。声音先留在网关里，剩下不到 1 MiB 时才让模型读下一段，
  所以每个请求最多留 1 MiB 加一段的声音。一段在英文里约一分半，中文里三四分钟：`mp3` 四五 MB，`wav` 和 `pcm` 约 12 MB。
  不能让上游等着：实测 50 秒不收，它就断开。
- **最后一个字节到了，应答就结束**，与上游会话的关闭（一次往返，它不理会时最多 5 秒）在后台进行。
- **调用方中途离开**，网关让上游停下（`response.cancel`），最多等 5 秒拿到已读部分的用量，照实计费，状态码 499。
  上游没来得及说某一段用了多少（连接断开、没有回应）时，已知的照常计费，用量记为 `unavailable`，与实时转写一致。
- **健康检查**只打开会话再关上，不说话，不产生费用。
- **请求体里的其他字段**（例如 `stream`）在会话里没有对应，忽略。
- OpenAI 的使用政策要求告诉最终用户，他们听到的是 AI 生成的声音。

平台自己的「朗读」（`core/llm/tts.py`）对这两个模型走同一套代码，音色用 `marin`。其他模型仍是按标点拆开逐句请求；这两个模型改为整段给它，
语气才连贯，拆分由 `LLMBundle.speech_parts` 决定。对话和 Agent 边回答边朗读时还没有整段，这两个模型按整句给，
见[会话语音缓存](../../core/llm/README.md#会话语音缓存)。创作台的逐句配音（`api/db/services/studio_dailies.py`）直接调用本节的 `read_aloud`，
估价和音色见 [P3](../creative-studio/P3.md)。

真实上游（2026-12-24，默认地址，OpenAI Python SDK 经网关）：两个模型和六种格式都能解码，长度正确，录音再用 `gpt-transcribe` 转写与原文一致；
从发出请求到第一段声音约 2.8 秒，其中约 2 秒是从本机到 OpenAI 建立连接，同一时刻 `gpt-4o-mini-tts` 是 2.0 秒。53 个字符、约 5 秒的声音，
`gpt-realtime-2.1-mini` 约 0.0022 美元，`gpt-realtime-2.1` 约 0.0095 美元。可用 `tests/manual/model_gateway_live.py` 的
`MODEL_GATEWAY_LIVE_VOICE_MODEL` 重跑。

### `/v1/messages`：Anthropic 协议入口

`POST /v1/messages` 接受 Anthropic Messages 请求，由同一批对话模型应答，供只会说 Anthropic 协议的客户端
（Anthropic SDK、Claude Code 等）使用。上游的服务自己提供 Messages 接口时，请求原样发到那里（见「同协议优先」小节）；
本节讲的是其余情况：上游只说 OpenAI 协议，请求转成 chat completion 发出去，响应（整段或流式）
转回 Messages 格式。请求和整段响应的转换用 LiteLLM 的适配器
（1.111.1 里是 `litellm/llms/anthropic/messages/adapters`），`api/model_gateway/anthropic.py` 负责喂数据、清理和组帧。

**LiteLLM 的版本。** 依赖精确固定在 `litellm==1.111.1`（2026-12-02 从 1.82.5 升上来），只人工升级：它的小版本有过回归，
而且这个适配器不是公开接口，1.82 时在 `…/experimental_pass_through/adapters`，之后搬过家。网关里对 `litellm` 的导入各在所属模块的
`_load()`（`anthropic.py` 的适配器、`responses_bridge.py` 的 Responses 转换、`web_search.py` 的搜索接口），两处非公开模块的位置各是一个常量
（`_ADAPTER_MODULE`、`_TRANSFORM_MODULE`），再搬家时只改那一处。升级步骤：改 `pyproject.toml` 的版本、
`uv lock`、跑 `tests/unit/test_model_gateway_*.py` 和 `tests/unit/test_llm_*.py`，再对一个真实上游跑两个手动脚本：
`tests/manual/litellm_live.py`（`core/llm` 的驱动经真实的 LiteLLM：对话、流式、工具、思考、图片；单测把 `litellm.acompletion` 换成了桩，
证明不了发出去的请求没变）和带 `MODEL_GATEWAY_LIVE_MESSAGES=1` 的 `tests/manual/model_gateway_live.py`（本节的转换路径）。
`test_model_gateway_messages.py` 钉住了转换结果的形状，适配器行为变了会在那里失败；桥用的 Responses 转换由
`test_model_gateway_responses_bridge.py` 和客户端语料的回放同样钉住。
升级到 1.111.1 时两个脚本都对通义千问跑过（2026-12-02，`qwen-flash` 与 `qwen3.5-plus`，均为 `result: OK`）；其余厂商的驱动没有对真实上游验证。

2026-11-26 对照 Anthropic 官方文档、Claude Code 的网关兼容要求、LiteLLM 主干、new-api 和 Bifrost 复查了一遍，按它们的做法改了这些：

- **流式事件由 `anthropic_stream.py` 生成，不用 LiteLLM 的 `AnthropicStreamWrapper`。** 1.82 那一版的事件队列是类级共享的
  （并发的两条流会互相收到对方的事件），切换内容块时丢掉触发块（工具名和首段参数同块到达时参数丢失），
  `reasoning_content` 被放进 text 块。这里的规则照 LiteLLM 主干和 new-api 的
  `to_claude_messages_resp`：同一时刻只开一个块，某类内容第一次出现时开块，每个工具调用开一个 `tool_use` 块并带上同块到达的参数，
  `reasoning_content` 进 `thinking` 块。1.111.1 带着重写后的实现（`adapters/streaming_iterator.py`），升级时没有换回，也没有评估：
  它接收的是 LiteLLM 自己的流对象，网关手里是上游的字节流（第 11 节）。
- **上游沉默时每 10 秒发一条 `ping`**（new-api 的 `StartStreamKeepAlive` 同样是 10 秒）。长思考时这可能是流上唯一的字节。
- **用量按 Anthropic 的口径报告**：`input_tokens` 不含缓存命中，`cache_read_input_tokens`、`cache_creation_input_tokens` 单列，流式和整段一致。
- **整段响应**：`id` 是 `msg_…`，`model` 是调用方用的名字，`content_filter` 映射为 `refusal`，不输出空的 text 块和 LiteLLM 的私有字段。
  适配器给每个响应带上 `stop_details`（平时为 null）；上游消息带 `refusal` 字段时，拒答文字作为 text 块返回，
  `stop_reason` 是 `refusal`，`stop_details` 里有 `type: refusal` 和这段文字。流式路径不处理 `refusal` 字段。
- **请求清理**：`messages` 里的 `system` 条目并入 `system`（Claude Code 对不认识的模型名会这样发）；`stop_sequences` 转成 `stop`，
  只保留前四个字符串（OpenAI 协议的上限）；`metadata.user_id` 记为调用记录的终端用户（Claude Code 发的是一段 JSON，
  里面有安装标识、账号和每次运行都变的会话号：取账号，没有账号时取安装标识，否则每次运行都会成为一个新的终端用户）；纯文本 `document` 转成文本，
  PDF 转成 chat completions 的 `file` 部件；OpenAI 协议上游不认识的字段（`top_k`、`thinking`、`output_config`、`context_management`、
  `service_tier` 等）、工具上的 `eager_input_streaming` 和只能在 Anthropic 侧执行的托管工具（bash、web search 等）不发给上游。
  Claude Code 放在 `system` 第一块的归因信息（`x-anthropic-billing-header: …`）只对 Anthropic 的计费有用，不转发。
  `metadata.user_id` 是一段 JSON（Claude Code 在里面放设备和会话标识）或超过 64 个字符时，发给上游的 `user` 换成它的摘要
  （`u_` 加 30 位十六进制）：仍能区分调用者，但不带设备标识；调用记录里保留原值。
- **适配器不知道调用名**。适配器按模型名判断目标是不是 Claude、Bedrock 或 Gemini，是的话原样保留 `thinking` 和 `cache_control`。
  调用名是调用方或管理者起的（Claude Code 不配置时用的就是 Claude 的名字），说明不了上游是谁，所以交给适配器的是一个固定的中性名字。
- **工具返回的图片和文件**放进紧随工具结果之后的 user 消息（同一轮里用户还写了字时，放在那段文字前面），工具消息里留一句说明。
  chat completions 只在 user 消息里接受图片；留在工具消息里，有的上游拒绝请求，有的把图片当文字读，模型看不到图就会反复再读
  （2026-12-02 用 Claude Code 对通义实测，读图的一轮一直重复到轮数用完）。
- **适配器自己做的换算**（1.111.1，`test_model_gateway_messages.py` 和 2026-12-02 的逐项对比为准）：`thinking` 换成 `reasoning_effort`，
  `enabled` 按预算分档、`adaptive` 取 `output_config.effort`（没有时为 `medium`）、`disabled` 为 `none`；`output_config.format` 换成
  `response_format`；历史消息里的 thinking 块作为 `reasoning_content` 发回上游；`tool_choice` 的 `none` 可用；工具的 `strict` 放进
  `function.strict`；`tool_result` 里的图片和 PDF 成为内容部件（随后由网关移到 user 消息，见上）。相对 1.82，后五项是新增的，`enabled` 的分档阈值也变了
  （预算 4000 从 `low` 变成 `medium`）。上游不接受 `reasoning_effort` 时会以 400 拒绝，网关不替调用方去掉它。
- **流式工具调用**：上游不带 `index` 时（有的服务这样发），按调用的 `id` 区分：新的 `id` 是新的调用，不带 `id` 的片段接在最近一个调用后面。
  一轮里发过工具调用而上游把结束原因写成 `stop` 时，`stop_reason` 仍是 `tool_use`，Messages 客户端据此才去执行工具。
- **`POST /v1/messages/count_tokens`**：用 LiteLLM 的 `token_counter` 在本机估算，返回 `{"input_tokens": n}`；校验 Key 和模型权限，
  不调用上游，不写调用记录。这是估算值，不是上游分词器的结果。固定用 cl100k_base 计数，不看模型名：调用名是管理者起的，
  说明不了上游用什么分词器，而 LiteLLM 按名字选分词器时会去下载它没有随包带的那些（Llama、Cohere、OpenAI 的旧编码）。
  内联（base64）图片按它自己的尺寸计；请求里有按 URL 给的图片时，所有图片都按默认尺寸计，不去取图。编码表优先用平台自带的那份（项目目录下的 `9b5ad71b…`，镜像里已放好），没有时用 LiteLLM 随包的那份；
  整个过程不联网，由单测钉住。
- **`GET /v1/models`** 在请求带 `anthropic-version` 头时返回 Anthropic 的分页形状（`data[].type=model`、`display_name`、`created_at`、
  `has_more`、`first_id`、`last_id`），new-api 用同样的判断。
- **错误**：错误体带 `request_id`，响应同时带 `request-id` 头（Anthropic SDK 读这个名字）；504 的类型是 `timeout_error`；
  `/v1/messages` 下未知路径的 404/405 也用 Anthropic 的信封。

- 认证：除 `Authorization: Bearer` 外也接受 `x-api-key`（三个端点都接受）。
- 选部署、换部署重试、限额、调用记录、费用与 `/v1/chat/completions` 完全相同；调用记录的 `endpoint` 是 `messages`。
- 错误用 Anthropic 的信封 `{"type":"error","error":{"type","message"}}`，`type` 按状态码取
  （401 `authentication_error`、403 `permission_error`、404 `not_found_error`、429 `rate_limit_error`、5xx `api_error` 等）；
  上游的 4xx 保留它的 `message`。流到一半失败时以一条 `error` 事件结束。
- 流式时网关总是让上游返回用量，因为 Messages 格式在最后的 `message_delta` 里报告用量。
- `litellm` 导入要十几秒（1.111.1 在开发机上约 11–13 秒，1.82.5 约 7 秒；装好后第一次导入还要编译字节码，更久），
  所以按需加载，不在数据面导入时加载；`messages_api_warm_up` 为真时启动后在后台预先加载。加载时设置
  `litellm.suppress_debug_info`：适配器会拿调用名去查 LiteLLM 的厂商表，查不到就往标准输出打一行红色的「Provider List」，
  而这里的调用名大多是管理者自己起的。
- **输出上限的参数名**：Messages 协议必带 `max_tokens`，而 OpenAI 已改用 `max_completion_tokens`，它的新模型拒绝旧名字。转换后的请求发给 `OpenAI` 厂商时直接用新名字；其他上游（例如经中转站登记的 GPT 模型）以 400 / 422 指出这一点时，网关换成新名字对同一个部署重发一次，并在本进程内记住这个部署。调用方自己发到 `/v1/chat/completions` 的请求不改写。`temperature` 等调用方自己的参数被上游拒绝时，上游的错误原样返回。
- **工具与推理不能同时用的模型**：OpenAI 的部分模型在 chat completions 上拒绝「函数工具 + `reasoning_effort`」，要求改走 Responses API 或把 `reasoning_effort` 设为 `none`。上游这样拒绝转换后的请求时，网关对带工具的请求把 `reasoning_effort` 设为 `none` 重发一次，并在本进程内记住这个部署：保住工具，放弃思考。不带工具的请求仍然带着调用方的思考设置。要让这类模型同时用上工具和推理，需要把 Messages 请求转换成 Responses 请求，还没有做（第 11 节）。
- 上面的转换只用于 OpenAI 协议的上游。上游本身说 Anthropic 协议时原样透传，见下面的小节。
- 还没有做的（都只涉及转换路径）：`tool_result.is_error` 不会传给上游；
  多个工具调用的参数交错到达时，后到的那段会被丢弃并记一条警告（OpenAI 协议的上游实际按顺序发）；
  `message_start` 里的输入用量是 0，真实用量在最后的 `message_delta`；会话中途的 `system` 条目并到最前面，会改动上游的缓存前缀。
- 真实上游：升级到 LiteLLM 1.111.1 后对通义千问跑过转换路径（2026-12-02，`qwen-flash`，看图用 `qwen3.5-plus`，默认地址，真实 Anthropic SDK，
  `MODEL_GATEWAY_LIVE_MESSAGES=1`）：整段、流式、工具调用与结果回传、流式工具调用、三种 `thinking` 设置、`count_tokens`、`image` 块都返回 200，
  用量来自上游。DashScope 接受 `reasoning_effort`（包括 `none`），但不据此开启思考：`thinking: enabled` 和 `adaptive` 的请求都没有带回 thinking 块
  （它的开关是 `enable_thinking`，转换路径不发）。通义现在走自己的 Messages 接口，不经过这条路径；其余上游只有受控的假上游。
  真实的 Claude Code 对这条路径用脚本上游跑过全部场景，见「编程客户端的入口」小节。

### Anthropic 协议的上游：原样透传

`Anthropic` 厂商下登记的模型（Anthropic 本家，以及智谱 `/api/anthropic`、百炼 `/apps/anthropic` 这类 Anthropic 兼容端点）说的是 Messages 协议。
对它们，`/v1/messages` 的请求不经过任何转换，做法与 new-api 的 Claude 渠道、Bifrost 的 Anthropic 透传、LiteLLM 主干的 native handler 相同：

- **请求**：请求体只改 `model`，`cache_control`、`thinking`（含带签名的思考块）、托管工具、`metadata` 等全部原样到达上游。
  上游地址是登记的根地址去掉末尾的 `/v1` 再加 `/v1/messages`，留空时为 `https://api.anthropic.com`，与驱动一致（契约测试钉住）。
- **请求头**：上游凭据放在 `x-api-key`，不发 `Authorization`；`anthropic-version` 用调用方的，没有时为 `2023-06-01`；调用方的 `anthropic-beta` 原样转发。
- **响应**：整段和流式都逐字节返回。流式不注入 `stream_options`，以 `message_stop` 事件为完成标志；流中失败以 Anthropic 的 `error` 事件结束。
- **用量**：整段读响应的 `usage`，流式读 `message_start` 和 `message_delta`（后到的值覆盖先到的）。Anthropic 把缓存命中和缓存写入与 `input_tokens` 分开报，
  记入调用记录时合并：`prompt_tokens` = 三者之和，`cache_read_input_tokens` 是命中部分，写入部分在 `usage_details.cache_creation_input_tokens`。
  费用里缓存写入按 `cache_creation_input_token_cost` 计（第 6 节）。
- **错误**：上游的 4xx 连同它的错误体原样返回，调用记录的 `error_code` 取上游的 `error.type`；401 / 403 仍然是网关的 502。
- **只在 `/v1/messages` 上可调用**。网关没有把 chat completion 转成 Messages 请求的方向，所以这些模型在 `/v1/chat/completions` 上返回 400
  `model_endpoint_mismatch`，提示改用 `/v1/messages`。管理目录的 `protocol` 字段标出 `anthropic`，其余模型是 `openai`。
- **同一个名字下混有两种协议的部署**时（例如一个别名下既有 Anthropic 部署又有 OpenAI 协议的部署），`/v1/messages` 的请求对每个部署各取所需：
  Anthropic 部署收到原始请求，其余部署收到转换后的请求；`/v1/chat/completions` 只在 OpenAI 协议的部署之间选。
- **视觉**：`image` 内容块属于请求体，原样透传；`Anthropic` 厂商的 `image2text` 登记同样由这个端点服务。
- **健康检查**：发一条 `max_tokens: 1` 的 Messages 请求，带上述请求头；被 400 / 422 拒绝时不做 OpenAI 推理模型那种重试。
- 没有做：`/v1/messages/count_tokens` 仍是本地估算，不转给上游；`/v1/messages/batches` 和 Files API。
- 真实上游：百炼的 Anthropic 兼容端点已跑过（2026-12-01，`qwen-flash` 登记在 `Anthropic` 厂商下，地址 `https://dashscope.aliyuncs.com/apps/anthropic`，
  真实 Anthropic SDK）：整段和流式都返回 200，用量来自上游。Anthropic 本家、缓存写入和带签名的思考块没有对真实上游跑过。

### 同协议优先：上游自己的 Messages 接口

上面两个小节是两个极端：只说 OpenAI 协议的上游（转换），和登记在 `Anthropic` 厂商下的上游（透传）。很多服务两种协议都提供。
转发规则里给厂商写上 `messages`（由对话根地址推出 Messages 根地址的函数）后，这家的对话模型在 `/v1/messages` 上就走它自己的 Messages 接口，
与 `Anthropic` 厂商的透传是同一条路径：请求体只改 `model`，凭据放 `x-api-key`，`anthropic-version` 和 `anthropic-beta` 照转。
思考、缓存标记、工具结果里的图片、托管工具都由上游自己处理，不经过转换，也不加载 LiteLLM。同一个模型在 `/v1/chat/completions`
和 `/v1/responses` 上不受影响。LiteLLM、new-api、Bifrost、Higress 都是这个取向：入站是什么协议就优先打上游的同协议接口，转换只做兜底。

- **目前开放的厂商**：只有 `Tongyi-Qianwen`。地址是兼容根地址同一主机下的 `/apps/anthropic`，只认阿里云自己的两个主机
  （`dashscope.aliyuncs.com`、`dashscope-intl.aliyuncs.com`）；登记的是私有代理地址时不推导，仍走转换。
  已对真实服务核对（2026-12-02）：`qwen3.5-flash`、`qwen3.5-plus`、`qwen-flash`、`qwen-plus`、`qwen-max`、`qwen3.5-122b-a10b` 都返回 200，
  `/v1/messages/count_tokens` 可用，`/v1/models` 是 404。其余厂商（DeepSeek、Moonshot、智谱、MiniMax、火山等文档里都有 Anthropic 兼容地址）
  和自部署引擎（vLLM、Ollama、LM Studio 新版都有 `/v1/messages`）在对它们的真实服务核对之前不开放，按惯例一家一家加。
- **上游其实没有这个接口**：它以 404 / 405 回答时，网关对同一个部署改发转换后的请求，并在本进程内记住，之后不再试。
  这次改道不算部署的故障，调用记录里也只有一次尝试。
- **输出上限**。客户端按自己的默认值要输出长度，不看模型：Claude Code 对配置了名字的模型发 `max_tokens: 32000`，不配置时发 128000，
  而通义的模型最多接受 65536。上游以 400 / 422 拒绝并说出上限时（「Range of max_tokens should be [1, 65536]」「supports at most 16384 completion tokens」
  「max_tokens: 128000 > 64000」这几种措辞），网关把 `max_tokens`（以及 `max_completion_tokens`、`max_output_tokens`）裁到这个上限重发一次，
  并在本进程内记住这个部署，之后直接按上限发。透传和转换两条路径都这样做；进程重启后每个部署会再被拒绝一次。
- **上游的拒绝不是 Anthropic 的形状时**改写成 Anthropic 的错误信封，保留它的 `message`。DashScope 的 Messages 接口用 HTTP 400 加一段
  SSE 文本（`event:error`，数据是 `{"code","message","request_id"}`）回答，Claude Code 会把这段文本原样显示出来。

### 编程客户端的入口：Claude Code 与 Codex

两个客户端各有一个专用的地址前缀，接口与 `/v1` 相同，多出来的是按这个客户端的规矩给的模型列表：

| 客户端 | 配置 | 多出来的 |
|---|---|---|
| Claude Code | `ANTHROPIC_BASE_URL=http://<网关地址>/claude-code`，`ANTHROPIC_AUTH_TOKEN=<Key>`，要模型选择器时加 `CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY=1` | `GET /claude-code/v1/models` |
| Codex | provider 的 `base_url = "http://<网关地址>/codex/v1"`，`wire_api = "responses"`，`env_key`，`model_catalog_url = "http://<网关地址>/codex/v1/models"` | `GET /codex/v1/models` |

- **Claude Code 的模型发现**。它启动时请求 `GET /v1/models?limit=1000`，只保留 `id` 里含 `claude` 或 `anthropic` 的条目
  （[官方说明](https://code.claude.com/docs/en/llm-gateway-protocol)）。所以 `/claude-code/v1/models` 把每个对话模型列成
  `claude-code/<调用名>`，`display_name` 是调用名，`description` 是模型的描述或「厂商、上下文长度」；上下文达到一百万 token 的加后缀 `[1m]`
  （Claude Code 自己的记号，没有它时按 20 万规划）。调用时 `/claude-code/v1/messages` 把前缀和后缀去掉再路由，直接写调用名也可以。
  这是 Vercel AI Gateway 的做法。`/v1/models` 不变。
- **不配置模型名也能用**：Claude Code 这时用它自己的 Claude 模型名来调用（2.1.334 是 `claude-opus-5-5`）。租户设置里的模型名映射规则
  （第 3 节的 `model_routes`）说明这类名字由哪个模型应答，例如 `claude-opus*` → 最强的模型、`claude-*` → 便宜的模型；
  DeepSeek 在它自己的服务端做的是同一件事。调用记录里 `model` 保留调用方用的名字，`upstream_model_name` 是实际应答的模型。
  没有规则匹配时照旧返回「模型不存在」。Codex 不配置 `model` 时用的 GPT 名字同理。
- **Codex 的模型目录**。provider 配了 `model_catalog_url` 时，Codex 启动时请求 `GET <该地址>?client_version=<它的版本>`，
  之后只认这份目录；其中任何一个条目不带模型的基础指令，整份目录就解码失败（`codex-rs/protocol/src/openai_models.rs`）。
  没有目录时它对不认识的模型按兜底值运行，并提示找不到模型元数据。网关的目录（`api/model_gateway/codex.py`）用的是发起请求的那个
  Codex 版本自己发布的东西，做法取自 LiteLLM 的代理：
  - Codex 自己认识的模型（目前只对 `OpenAI` 厂商按上游模型名匹配）沿用它在 `models.json` 里的条目，只改名字、顺序和可见性；
  - 其余模型用它的默认指令（`prompt.md`），加上网关知道的事实：上下文长度、是否读图、是否支持推理档位（来自价格表，不知道的不写）。
  这两个文件按版本从 `openai/codex` 的发布标签读取（Apache-2.0），每个版本读一次，只放在内存里，仓库里不存它们的内容；
  读取请求不带调用方的任何信息。地址由 `codex_release_files_url` 配置（`{version}`、`{file}` 会被替换），可以指向内部镜像或本机目录，留空关闭。
  读不到时（没有外网、开发版没有标签）`/codex/v1/models` 返回 404，Codex 回到兜底值，照常工作；失败的版本一小时内不再读，
  每分钟最多为 6 个新版本发起读取。目录不超过 1 MB（旧版本的 Codex 会悄悄丢弃更大的目录），模型太多时只列前面的。
  目录列的是 OpenAI 协议的对话模型：它们在 `/codex/v1/responses` 上都答得了（透传或走桥）；Anthropic 协议的模型答不了，不列。
- **一条命令安装**（`api/model_gateway/installers/`）。数据面给两个客户端各提供 sh 和 PowerShell 两个脚本：`GET /claude-code/install.sh`、`/claude-code/install.ps1`、`/codex/install.sh`、`/codex/install.ps1`。
  脚本里没有任何密钥，取脚本不需要认证；Key 通过环境变量交给脚本，不进网址（网址会留在访问日志里）：

  ```
  curl -fsSL <网关地址>/claude-code/install.sh | GATEWAY_API_KEY=sk-... sh
  $env:GATEWAY_API_KEY = 'sk-...'; irm <网关地址>/claude-code/install.ps1 | iex
  ```

  - 查询参数 `model`、`fast_model`（Claude Code 的后台模型）、`name`（Codex 里显示的提供方名字）会写进脚本，
    只接受不可能截断引号的字符，否则返回 400。脚本里的网关地址取 `public_base_url`，没配时取请求进来的地址。
  - 脚本先用 `/v1/usage` 核对 Key，被拒（401）就停下，什么都不写；然后照接入指引的写法改客户端自己的配置文件，并留一份原样的备份。
  - Claude Code：合并进 `settings.json` 的 `env`，其他设置不动；原有的 `ANTHROPIC_API_KEY` 会被拿掉（留着它会代替令牌被发出去）。
    sh 版用 python3 或 node 合并，两者都没有时只在文件不存在的情况下直接写，否则打印要加的内容并退出。
  - Codex：`config.toml` 顶部写 `model_provider` 和 `model`（原来的这两行和 `profile` 去掉），末尾加 `[model_providers.gateway]` 表，
    Key 写在表里的 `experimental_bearer_token`，不用在每个终端导出环境变量。其余内容逐行保留，重复运行得到同一份文件。
  - PowerShell 版用 `irm | iex` 在调用者的会话里执行，出错时自己返回，不关闭会话。
  - 2026-12-03 实际跑过：sh（Git 自带的 sh，分别走 python3、node、两者都没有三条路）、PowerShell 7.6、Windows PowerShell 5.1；
    真实的 Claude Code 2.1.335 和 Codex 0.172.0 只凭脚本写出的配置完成了调用（Codex 没有设任何环境变量）。
    macOS 和 Linux 的机器上没有实际跑过；`tests/unit/test_model_gateway_installers.py` 会在有 sh 的机器上真实执行脚本。
- **真实客户端的验收**。`tests/manual/model_gateway_clients.py` 在本进程起网关，启动本机安装的 Claude Code 和 Codex
  （各用独立的空配置目录，不继承开发者会话的环境变量和标准输入），默认用按脚本应答的假上游，`--live` 换成真实上游。
  客户端发出的请求只留形状（不含提示词、路径、凭据）存进 `tests/fixtures/model_gateway/clients`，由
  `tests/unit/test_model_gateway_client_corpus.py` 回放；客户端升级后带 `--corpus` 重跑一次即可更新。
  2026-12-02 用 Claude Code 2.1.334 和 Codex 0.172.0 跑过：
  - 脚本上游：两个客户端的全部场景（文本、读文件、思考、并行工具调用、不带 `index` 的工具调用、读图、上下文超限的两种措辞、流中断、模型发现、目录）。
  - 通义 `qwen3.5-flash`（Claude Code 走它的 Messages 接口）：文本、读文件、并行读两个文件、读图、不配置模型名（128000 被裁到 65536）、
    专用入口加模型发现，八个场景全部通过。
  - 通义 `qwen3.5-flash`（Codex 走它的 Responses 接口）：文本通过；目录用 0.172.0 的真实文件组出并被 Codex 解码，不再提示缺少元数据。
    读文件的场景里模型发出了命令，但被本机 Codex 的执行策略拒绝，所以真实上游下的工具往返没有验证到；脚本上游下验证过。
  2026-12-03 用 Claude Code 2.1.335 和 Codex 0.172.0 补了对话过长的两个场景（脚本上游）：
  - `full`（第一个应答报告上下文已用 26 万 token）：Codex 在下一个请求之前本地压缩，发一个不带工具的 `/responses` 请求让模型写交接摘要，
    再带着摘要继续，没有调用 `/responses/compact`；它凭目录里的 `context_window` 判断何时压缩，所以要用 `/codex/v1` 入口。
    Claude Code 在无界面的单轮里不提前压缩，用量放在 `message_start` 还是 `message_delta`、模型名它认不认识都一样。
  - `toolong`（上游在第一个工具结果之后以「输入过长」拒绝）：Claude Code 自己发摘要请求、带着摘要重新开始并答完；
    DashScope、OpenAI、Moonshot、Gemini 四种措辞它都认得，所以 Messages 入口上的拒绝保持上游原话，不改写。
    Codex 收到 `context_length_exceeded` 后不压缩，告诉用户上下文已满、请开新会话。
  2026-12-04 用 Codex 0.172.0 跑了 `bridge` 变体（脚本上游里没有 Responses 接口的模型，经桥应答）：11 个场景的结果见上面
  「Responses 到 chat completion 的桥」小节末尾。
- 这些运行里观察到、与网关无关的客户端行为：Claude Code 把上游的两种「输入过长」措辞都识别成提示过长；流中断后它改用非流式重试一次；
  上游把带工具调用的一轮写成 `stop` 时它照样执行工具；Codex 对不认识的错误码一律重连，最多 5 次。

### 联网搜索：由网关代为执行

Anthropic 的 Messages API 有一个服务端工具 `web_search`（`{"type": "web_search_20250305", "name": "web_search", "max_uses": 8}`）：
模型要搜索时由 Anthropic 自己去搜，结果以 `server_tool_use`、`web_search_tool_result` 两种内容块放在同一条消息里。
Claude Code 的 WebSearch 用的就是它：模型调用 WebSearch 后，Claude Code 另发一个只带这个工具的请求
（提示是「Perform a web search for the query: …」），把返回的链接和摘要交回主对话。

别的模型服务不执行这个工具，而且不报错。2026-12-03 量过两条路：转成 chat completions 时，网关以前直接把这个工具丢掉；
通义自己的 Messages 接口（`/apps/anthropic`）原样收下请求、悄悄忽略它（输入 token 数里没有它）。两种情况下模型都凭记忆写一段
「我搜到了……」，内容是编的。

所以对不是 Anthropic 自己的上游，这个工具由网关接手（`api/model_gateway/web_search.py`），做法取自 LiteLLM 的
web search interception：

- **请求**。声明里的服务端工具换成同名的函数工具（一个 `query` 参数）发给模型；历史消息里以前的搜索
  （`server_tool_use` 加 `web_search_tool_result`）改写成普通的工具调用和工具结果，一条助手消息在结果处拆开；文本块上的 `citations` 去掉。
- **循环**。模型调用这个函数时，网关用租户配置的搜索服务搜一次，把结果作为工具结果交回，再请求上游，直到模型作答。
  调用方看到的是一条消息：模型的搜索调用显示为 `server_tool_use`，结果显示为 `web_search_tool_result`
  （标题、地址、`page_age`；摘要封在 `encrypted_content` 里，下一轮带回来时网关能还原），随后是模型的文本；
  最后一个事件的 `usage` 是各次上游应答之和，另带 `server_tool_use.web_search_requests`。
- **流式**。每一次上游应答都边到边转给调用方，内容块连续编号，`message_start` 和 `message_stop` 各一次。
  LiteLLM 是把整轮改成非流式、跑完再拼回事件流；那样的话声明了搜索工具却没有去搜的普通回答也要等到全部生成完才出字。
  调用方不要流式时，网关照样向上游要流式，读完拼成一条完整的消息。
- **上限**。一轮里最多执行 `max_uses` 次搜索（声明里没写取 5，写得再大也只到 10），超出的调用得到 `max_uses_exceeded`；
  同一轮里重复的查询直接用上一次的结果；查询为空是 `invalid_tool_input`，超过 1000 个字符是 `query_too_long`。
  搜索服务失败时结果块是 `web_search_tool_result_error`（`unavailable`，被限流时 `too_many_requests`），模型被明确告知不要猜测，这一轮照常继续。
- **没有配置搜索服务时**同样接手，搜索一律以 `unavailable` 失败：模型会说它搜不了，而不是编造结果。代价是模型发起搜索的那一轮多一次上游调用。
- **同时调用了调用方自己的工具**：搜索先执行、结果先给出，这一轮以 `stop_reason: tool_use` 交还调用方；下一个请求带着它的工具结果回来，
  历史里的搜索按上面的规则改写。强制调用（`tool_choice` 指定这个工具或 `any`）只管第一次，之后改成 `auto`，否则模型永远答不出来。
- **Anthropic 的上游**不接手：`Anthropic` 厂商的模型照旧原样透传，由 Anthropic 执行。一个名字下的部署里只要有一个不是 Anthropic，就由网关执行。
- **计量**。一个请求记一行调用记录，token 是各次上游应答之和，`usage_details.web_search_requests` 是执行的搜索次数；
  Key 的限额只准入一次、按总 token 结算，模型级的每分钟请求数按每次上游调用计。同一个部署的几次应答不算换部署：
  尝试记录里只留失败的尝试和最后一次应答。第二次及以后的上游应答失败时，流里以 `error` 事件结束，
  调用记录的 `error_code` 是 `upstream_stream_error`；非流式调用方得到 502。

搜索走 LiteLLM 的搜索接口（`litellm.asearch`），第一次用到时才导入。提供的服务（`web_search.PROVIDERS`，也是管理接口接受的取值）：
Tavily、Brave、Exa、Serper、Perplexity、Firecrawl、Linkup 需要 API Key；SearXNG 自部署，需要地址。LiteLLM 里名为 DuckDuckGo 的那一个没有收：
它调的是即时答案接口，不是网页搜索，2026-12-03 实际用一条普通查询试过，返回 0 条。
调用方声明的 `allowed_domains` 交给搜索服务并在结果上再过滤一次，`blocked_domains` 在结果上过滤，`user_location.country` 交给搜索服务。

已验证（2026-12-03）：真实的 Claude Code 2.1.335 经脚本上游走完 ToolSearch、WebSearch、嵌套的搜索请求和回到主对话的全过程，
它交回主对话的工具结果里有网关给的链接；通义 `qwen3.5-flash`（走它的 Messages 接口）自己发起搜索，回答里用上了搜索结果里才有的事实并附了来源。
两次用的都是测试里的替身搜索服务；`tests/manual/model_gateway_clients.py` 的 `search` 场景可以重跑（加 `--live` 用真实模型）。

同一天在本机的真实后端（迁移后的库、9390 的数据面、8123 的管理接口、管理页面）上又走了一遍：页面里把搜索服务设成 SearXNG，
地址指向本机一个按 SearXNG 接口应答的替身，「试搜」经 LiteLLM 真实发出请求并列出结果；保存后真实的 Claude Code 经通义
`qwen3.5-flash` 搜索，回答的是只有搜索结果里才有的代号并附了来源，调用详情里记着网关代搜 1 次。没有配置搜索服务时，
同一个问题两次得到的都是「搜索不可用，无法回答」，没有编造。

Codex 的搜索是 Responses 协议里的托管工具，网关原样透传：上游自己支持就能用（OpenAI、通义的 qwen3.5 系列），不支持或走桥时就没有，见第 11 节。

### 为什么透传而不是经过模型驱动

对同协议的上游，网关转发原始请求体，只改三处：把 `model` 换成上游模型名，把
`Authorization` 换成上游凭据，流式聊天请求注入 `stream_options.include_usage`。

- 协议细节由上游决定，网关不重新序列化，因此不会丢字段，也不需要逐个字段保证兼容。
- 完全不依赖 `core/llm`。那是跟进 RAGFlow 的同步区
  （见 [RAGFLOW_PORTING_MAP](../enterprise-identity-mcp/RAGFLOW_PORTING_MAP.md)），
  它的返回形态也不适合标准协议（见第 2 节）。

代价是网关需要知道每个厂商的上游地址规则（`api/model_gateway/catalog.py` 的规则表）。目前收录：

| 厂商 | 上游根地址 |
|---|---|
| `VLLM`、`OpenAI-API-Compatible`、`Xinference`、`LocalAI`、`LM-Studio` | 登记的地址经 `common/url_utils.py` 的 `ensure_api_version()` 补上版本段 |
| `OpenAI` | 登记的地址没有版本段时补上 `/v1`，与它的对话、视觉和向量驱动一致；只有图像模型原样使用登记的地址。留空时为 `https://api.openai.com/v1` |
| `Tongyi-Qianwen` | DashScope 的 OpenAI 兼容根地址，聊天和向量都走它：留空时为 `https://dashscope.aliyuncs.com/compatible-mode/v1`；阿里云主机（`*.aliyuncs.com`）上的原生地址（裸主机或 `/api/v1`）换成同一主机的 `/compatible-mode/v1`；其他地址原样使用，纯视觉登记没有版本段时补上 `/v1`；其他主机上的 `/api/v1` 只支持原生协议，网关不能服务 |
| `DeepSeek`、`Moonshot`、`ZHIPU-AI`、`SILICONFLOW`、`StepFun`、`01.AI`、`BaiduYiyan`、`Tencent Hunyuan`、`PPIO`、`NovitaAI`、`GiteeAI`、`302.AI`、`Jiekou.AI`、`LongCat`、`n1n`、`Avian` | 转发对话，有视觉驱动的也转发视觉登记。对话原样使用登记的地址（`n1n` 和 `Avian` 补上版本段），视觉登记补上版本段（`ZHIPU-AI` 不补）；留空时为该厂商的公开根地址，与 `core.llm.FACTORY_DEFAULT_BASE_URL` 和驱动构造函数的默认值逐个一致。这些厂商的向量驱动登记的是另一种地址形态，网关不转发其向量模型（`endpoint_not_supported`） |
| `CometAPI`、`DeerAPI`、`PerfXCloud`、`Upstage`、`Astraflow`、`Astraflow-CN`、`FuturMix` | 对话和向量都转发：向量驱动是同一根地址上的 OpenAI 协议。向量和视觉补上版本段；对话在 `Astraflow`、`Astraflow-CN`、`FuturMix` 上补，其余原样使用。留空时的规则同上一行 |

| `Anthropic` | Messages 协议，只在 `/v1/messages` 上原样透传，见上面的「Anthropic 协议的上游」。登记的地址去掉末尾的 `/v1`；留空时为 `https://api.anthropic.com` |

尚未收录但驱动走 OpenAI 协议的厂商：`OpenRouter`、`MiniMax`、`VolcEngine` 的对话模型（它的生图模型已收录，见上面的图像生成；
对话调用按凭据里的接入点寻址，需要先解析）、
`xAI`、`Groq`、`TogetherAI`、`DeepInfra`、`NVIDIA`（驱动把地址交给 LiteLLM 内置表，本仓库没有可对照的默认值）。

- 同一家厂商的各个驱动不一定都补版本段，所以规则按能力声明（`_AddressRule.verbatim` 列出原样使用地址的能力），不是一家一个开关。
- 上游模型名去掉登记时追加的 `___` 后缀。
- 这些规则与 `core/llm` 里对应驱动的现有行为一致，用契约测试钉住
  （`tests/unit/test_model_gateway_catalog.py`）：同一条模型配置，网关算出的地址和模型名必须与驱动一致。
  通义千问的驱动本身分两条路：聊天驱动在兼容根地址上走 OpenAI 协议，地址与网关逐字一致；
  向量驱动和原生地址上的聊天驱动走 DashScope 原生接口，契约测试钉住的是同一主机和同一模型名。
- 网关不改写请求参数。驱动为某些模型做的参数裁剪（例如去掉不被支持的采样参数）不会发生在网关里；
  上游拒绝时，它的错误原样返回给调用方。
- rerank 的上游地址各厂商不一致，按驱动逐个收录，见上面的重排序。
- 目录里标出不在收录范围的厂商（`provider_not_supported`），派发前再校验一次。

其余不走 OpenAI 协议的厂商（以及把 chat completion 发给 Anthropic 协议上游的方向）以后直接调用已依赖的 `litellm` SDK 做协议转换，同样不经过 `core/llm`。

### 多部署：顺序、权重、冷却和换部署重试

实现在 `api/model_gateway/router.py`，规则和默认值取自 LiteLLM 的路由器
（`litellm/router_utils/cooldown_handlers.py`、`litellm/router_strategy/simple_shuffle.py`、`litellm/constants.py`），
所以 LiteLLM 的文档可以直接对照。

- **顺序（`order`）**：先用数字最小的一级，这一级失败或在冷却时才用下一级；没有设顺序的部署排在最后。
- **权重（`weight`）**：同一级里按权重随机选，默认都是 1，即均分。
- **换部署重试**：上游返回 401、403、404、408、409、429、5xx，或者连不上、等响应头超时，并且还有别的部署时，
  换下一个。一次请求最多调用 `1 + num_retries` 个部署（默认 3 个）。其他 4xx 是上游对请求本身的判定，
  原样返回，不换部署。流式请求只在状态行发出之前换，流到一半失败不换。
- **最后一个部署的结果就是请求的结果**，返回方式与单部署完全相同；调用记录、费用和按日汇总都记在它名下。
- **冷却**：部署失败后暂停 `cooldown_time_seconds` 秒（默认 5，设 0 关闭），期间排到所有健康部署之后。
  触发条件照 LiteLLM：429 立即冷却；401、404 立即冷却；其余失败在当前这一分钟失败率超过 50% 且至少 5 次调用时冷却。
  名字只有一个部署时，429 和失败率都不触发冷却，除非一分钟内 1000 次以上调用全部失败。
- **部署自己的限额**：达到模型级限额（第 7 节）的部署直接跳过，不调用上游，也不占重试次数；
  所有部署都在限额上时返回 429。Key 的限额在选部署之前检查一次。
- **会话粘性**（`api/model_gateway/affinity.py`）：上游的提示缓存建在应答过这段对话的那个部署上，换一个部署就是冷启动。
  所以同一个会话的请求优先交给上次应答它的部署，在最后一次应答之后记 `session_affinity_seconds` 秒（默认 3600，设 0 关闭）。
  会话按下面的顺序识别，取请求里有的第一个：客户端自己的会话标识（Claude Code、Codex 的请求头，同调用记录的 `session_id`）；
  请求体里的 `prompt_cache_key`（OpenAI 给「共享前缀的请求」起的名字，Codex 每个会话一个）；都没有时，对已经有来有回的对话，
  按它的开头（指令加第一轮）识别，这是 OpenRouter 让一段对话留在同一个提供方的做法。只有一条消息、又没有会话标识的请求
  不属于任何会话，所以单次请求的流量仍按权重分配。粘性只代替同一级里的那次随机选择：部署在冷却、被健康检查判为异常，
  或者有更靠前的一级可用时，照常规则走，对话留在后备部署上时，前一级恢复后会回去。部署失败换到别处应答后，会话就留在新的部署上。
  会话到部署的对应关系在进程内存里（最多十万个），`state_store: redis` 时同时写进 Redis，其他数据面进程读得到；
  Redis 不可用只是让别的进程不知道，不影响请求。

与 LiteLLM 不同的三处：一次请求不会两次调用同一个部署，所以只有一个部署的名字不重试（LiteLLM 会对同一个部署
重试，而调用方的 SDK 通常也重试，叠加起来放大上游压力）；所有部署都在冷却时照常依次尝试，而不是直接拒绝请求
（对健康状况判断错了也不至于让一个名字整体不可用）；连不上上游按 503 计入失败率（LiteLLM 不把它自己的
`APIConnectionError` 计入，因为那个类型还包含本地错误）。

失败计数在数据面进程的内存里。`state_store: redis` 时冷却本身是共享的：一个进程让某个部署冷却，会在 Redis 里写一个
带过期时间的标记，其他进程选部署前读到它就同样让这个部署靠后（`api/model_gateway/redis_state.py` 的 `RedisCooldowns`）。
什么时候该冷却仍由各进程按自己看到的调用判断，和多个 LiteLLM 实例一样。管理面看不到某个部署是否在冷却。

### 后台健康检查

`api/model_gateway/health.py`，`health_check_interval_seconds` 大于 0 时开启，默认 300 秒（LiteLLM 的默认间隔；LiteLLM 的
`background_health_checks` 本身默认关，这里按产品要求默认开），设为 0 关闭。每一轮查清「有可用 Key 的租户」的每个可调用模型
上游能不能用，不能用时说明原因。规则取自三个项目，不是自己定的：

- **探测请求**（LiteLLM、new-api）：最小的真实请求。对话模型是一条用户消息加 `max_tokens: 1`，向量模型是一段短输入；
  超时 `health_check_timeout_seconds`（默认 60）。OpenAI 的推理模型不接受 `max_tokens`，一个 token 也答不出来，所以对话探测被
  400/422 拒绝时改用 `max_completion_tokens: 16` 再发一次，16 是 new-api 渠道测试给推理模型用的值。
  仍然返回 400/422 记为健康：上游在线、凭据有效，只是探测请求不适合这个模型（路由同样不把这两个状态码算作部署的故障）。
- **失败分类**（Bifrost 的 `failureclass.go`），存进 `failure_class`：

  | `failure_class` | 判定 | 状态 |
  |---|---|---|
  | `rate_limit` | 429 | `rate_limited` |
  | `quota` | 402，或响应里有余额/额度用完的字样 | `unhealthy` |
  | `credential` | 401、403 | `unhealthy` |
  | `model_gone` | 404 | `unhealthy` |
  | `transient` | 其余 4xx、5xx | `unhealthy` |
  | `timeout` | 408，或没有在限定时间内响应 | `unhealthy` |
  | `unreachable` | 连不上 | `unhealthy` |

  额度字样用的是 new-api 默认的 `AutomaticDisableKeywords`（另加 OpenAI 的错误码 `insufficient_quota`），先于状态码判断，
  因为厂商把余额用完报成 429 或 403 的情况和 402 一样常见。
- **被限流不算故障**（new-api 默认只因 401 和额度字样禁用渠道；Portkey 熔断默认只计大于 500 的状态码；Envoy 离群检测只计 5xx）。
  限流是账号的状态，会自己恢复，所以单独记为 `rate_limited`，在页面上用警告色显示，**不改变它在路由里的位置**；
  真实调用遇到 429 时由上面的冷却处理。只有 `unhealthy` 的部署被路由排到最后，直到之后某一轮发现它恢复；
  一个名字的部署全都不健康时照常尝试。
- **尽量少占上游的额度**：
  - 上一个间隔内有真实调用成功的模型不探测，直接记为健康，`source` 为 `traffic`（Bifrost 只靠真实流量判断健康，完全不主动探测）。
    这个判断用的是本进程里的调用，多个数据面进程时，没接到这个模型流量的进程仍会探测。
  - 被限流的模型至少跳过下一轮；上游给了 `Retry-After` 就按它等，最长一小时。跳过期间保留上一次的结果。
- 结果写入 `t_ai_gateway_model_health`，每个模型一行，每轮覆盖，不留历史；管理面的模型目录带出 `health`
  （状态、失败分类、来源、状态码、错误信息、耗时、检查时间）。检查关闭时，或结果比三轮更旧时，`health` 为空。
- 探测是真实的、会计费的上游调用，但不写调用记录，不计入任何限额。每个数据面进程各跑各的检查。
- **语音转写模型**：收录音的发一秒静音（LiteLLM 的健康检查同样是发一段短录音），按 `gpt-transcribe` 的价格每次 0.000075 美元；
  只收实时音频的打开一个会话、报出模型名就关闭，不发音频，不产生费用。
- **语音合成模型**：让它读一个词（`test`；只对 OpenAI 带音色 `alloy`，因为 Xinference 对不认识的音色回 500，会把好的模型判成坏的），按字符或 token 计费。必须指定音色的服务会回 400，
  这也说明它在。在会话里说话的模型只打开会话，不产生费用。
- **图片和视频模型跳过后台健康探测**。主动生成会消耗额度，健康检查不提交生成请求。
  需要验证真实图片调用时，按[厂商冒烟说明](../../tests/manual/README.md)逐家启用。
  这是和两家不一样的取舍。要改成真实探测，去掉 `store.py` 的 `health_targets()` 里的跳过，并给 `health.py` 的 `probe_body` 加上图像请求。
- 没有做：按探测结果自动关闭模型（new-api 的自动禁用）。现在只调整路由顺序和显示，开关仍由管理者决定。

### 请求流程

1. 认证 Key，得到 `key_id`、`tenant_id` 和模型范围（第 5 节）。
2. 只解析请求体里的 `model`、`stream`、`user`，其余字段交给上游校验。请求体有大小上限。
3. 在租户目录里按名字找到它的部署，依次去掉已关闭的（一个不剩返回 404）、不在 Key 范围内的（403）、
   能力与端点不符的（400），再用 `resolve_config()` 取每个部署的上游地址、凭据和模型名，都不能服务时返回 503。
   Key 的范围对每个部署都生效，所以换部署不会把调用带到 Key 没被授权的连接上。
   请求带着 `x-multirag-gateway-visited` 进来时，再去掉这次调用已经经过的部署（一个不剩返回 508，见第 0 节）。
4. 按上面的多部署规则选一个部署，改写请求并转发；失败且还没有向调用方发出任何内容时换下一个。认证和解析用的数据库会话在此之前关闭，流式期间不持有会话或事务。
5. 把上游响应原样返回，同时读取用量。
6. 请求结束后写一行调用记录，包括失败和客户端中途断开的情况。

约定：

- **流式用量**：强制让上游返回用量尾块。客户端自己没有要求时，仅含用量的尾块由网关消费，不转发给客户端。
- **响应里的 `model`**：首期原样返回上游值（见第 11 节的未决事项）。
- **只有一个部署的名字**：一次请求对应一次上游调用，不重试。
- **客户端断开**：关闭上游连接，调用记录的状态码记 499、`error_type` 为 `client_closed`；断开前没有收到用量时，用量为 `unavailable`。
- **流的完成**：结束标记 `data: [DONE]` 送达即视为完成，网关不再读上游。SDK 读到结束标记就会立刻关连接，
  而有些上游会保持连接，所以在这之后的断开不算"客户端断开"。
- **流中失败**：状态码已经发出，所以以一条 `data: {"error": ...}` 事件结束流；调用记录保留已发出的状态码，
  `error_type` 为 `upstream_error`。
- **超时**：连接、首响应、流空闲和总时长分别配置。

### 错误约定

错误体统一为 `{"error": {"message", "type", "param", "code"}}`，每个响应都带 `x-request-id`。
配额用尽的错误另带 `resets_at`（Unix 秒），`type` 是 `usage_limit_reached` 而 `code` 仍是 `insufficient_quota`，原因见下面的实测。

| 情况 | 状态码 | `code` |
|---|---|---|
| Key 格式错误、不存在或秘密不匹配 | 401 | `invalid_api_key` |
| Key 已停用或撤销；Key 已过期 | 401 | `api_key_disabled`；`api_key_expired`（仅在秘密校验通过后才区分原因） |
| 请求体不是 JSON 对象；缺少 `model` | 400 | `invalid_json`；`missing_model` |
| 模型的能力与端点不符 | 400 | `model_endpoint_mismatch` |
| Responses 请求转不成 chat completion（没有 `input` 等）；引用了存储的状态而模型走桥 | 400 | `invalid_responses_request`；`stored_responses_unavailable`（第 4 节的桥） |
| Key 无权访问该模型 | 403 | `model_not_allowed` |
| 模型名不存在，或模型已关闭 | 404 | `model_not_found` |
| 请求体超过上限 | 413 | `request_too_large` |
| 触发限流、并发上限或配额 | 429 | `rate_limit_exceeded`；`concurrency_limit_exceeded`；`insufficient_quota`（第 7 节） |
| 上游返回 401 / 403 | 502 | `upstream_auth_error`，避免调用方误以为是自己的 Key 有问题 |
| 上游返回其他 4xx | 原样返回 | 上游的错误体，保留 `Retry-After` |
| 上游 5xx；连接失败 | 502 | `upstream_error`；`upstream_unreachable` |
| 开放的模型当前不能服务（在模型管理里停用、厂商不在收录范围） | 404 | `model_unavailable`。这是设置上的状态，不是负载：用 503 的话客户端会当成过载一直重试 |
| 数据面进程的调用方连接数到了上限（第 0 节） | 503 | `gateway_overloaded`，带 `Retry-After: 1`；在读取请求之前发出，没有 `x-request-id`，也不写调用记录 |
| 上游超时 | 504 | `upstream_timeout` |
| 调用经指回网关自身的连接又进来，且这个名字没有别的部署（第 0 节） | 508 | `loop_detected` |

**重试无益的拒绝带 `x-should-retry: false`。** 这是 OpenAI 和 Anthropic 的 SDK 自己认的响应头，优先于它们按状态码决定是否重试的规则。
带它的是只有改请求、改 Key 或改网关设置才能解决的拒绝：三种 401、400、413、`model_not_allowed`、`model_not_found`、`model_unavailable`、
`upstream_auth_error`、`insufficient_quota`，以及未知路径和方法。可能自己过去的不带：限流和并发上限（带 `retry-after`）、上游 5xx、连不上、超时。
配额用尽的错误信息里写明是哪一项配额、哪个窗口、多久之后重新开始以及那个时刻（UTC），例如
「This API key has used its quota of 2000000 tokens every 5 hours. The quota starts over in 2 h 17 min, at 2026-12-03 15:00 UTC.」，花费预算写成「its quota of $50.00 for the current month」；`model_not_found`、`model_not_allowed` 提示用 `GET /v1/models` 看这把 Key 能调用什么；
`upstream_auth_error` 说明被拒的是网关自己在上游的凭据，调用方的 Key 没有问题。

这样定是量出来的（2026-12-03，Claude Code 2.1.335、Codex 0.172.0，`tests/manual/model_gateway_clients.py` 的那套假上游）：

| 拒绝 | Claude Code，改之前 | Claude Code，改之后 | Codex |
|---|---|---|---|
| 无效 Key（401） | 重试 10 次，两分半后仍没有结果 | 1 次请求，约 3 秒，显示网关的原话 | 重连 5 次约 25 秒，然后显示原话 |
| 配额用尽（429，`code` 是 `insufficient_quota`） | 重试 10 次，两分半 | 1 次，显示原话（含还要等多久） | `type` 是 `insufficient_quota` 时 1 次，显示它自己的「Quota exceeded. Check your plan and billing details.」；改成 `usage_limit_reached` 并带 `resets_at` 后 1 次，显示「You've hit your usage limit. Try again at 8:32 PM.」 |
| 上游拒绝网关的凭据（502） | 重试 10 次，两分半 | 1 次，显示原话 | 30 次请求约 25 秒，然后显示原话 |
| 模型不能服务 | 503 时重试 10 次，带不带这个头都一样 | 改成 404 后 2 次请求约 3 秒，提示换模型 | 重连 5 次约 9 秒，然后显示原话 |
| 模型不存在（404） | 2 次，提示换模型 | 同左 | 1 次，显示原话 |
| Key 无权调用该模型（403） | 1 次，显示原话 | 同左 | 重连 5 次约 7 秒，然后显示原话 |

Codex 不认这个响应头，它按错误的 `type` 和 `code` 而不是状态码决定：认得 `model_not_found`、`insufficient_quota` 和
`usage_limit_reached`，这三种立刻停下；`usage_limit_reached` 排在前面，所以 `type` 用它、`code` 留给看 OpenAI 错误码的调用方，两边都照顾到；
其余的（401、403、502，以及错误码是 `model_unavailable` 的 404）都要重连 5 次才显示，这由客户端决定，网关改不了。

## 5. 认证与授权

- 调用方用 `Authorization: Bearer <key>`。服务端按 `key_id` 查行，用常量时间比较校验
  `secret_hash`，再检查状态和有效期。首期每个请求直接读库，撤销和范围收窄对新请求立即生效；
  进行中的流不被中断。
- 已迁入的 Key 通过唯一的摘要索引定位同一张 Key 表，再走上述校验；摘要索引单独命中不会授权。
- `GET /v1/models` 和实际调用使用同一个授权判断函数。
- 调用方只能提交目录里的模型名（第 3 节）。请求里不能指定上游地址、上游凭据或内部模型 ID。
- 三类凭据互不通用：网关 Key 只能调用数据面；既有 RAG SDK 令牌和登录态不能调用数据面；
  网关 Key 不能调用管理接口和既有 RAG 接口。
- 管理接口要求登录态。来源为 `AuthenticationSource.SDK_API_TOKEN` 的身份
  （`api/identity/principal.py`）被拒绝，并要求与模型管理（`provider_api.py`）相同的租户权限。
- `created_by` 只记录管理操作人。调用按 `key_id` 归属，不用创建者的权限替代。

## 6. 调用记录与用量

模型目录、Key 允许列表和调用记录使用同一个注册模型 ID。
旧库通过 [模型身份迁移](../../api/db/services/MODEL_PROVIDERS.md#existing-installations)
统一转换这三处引用，保留原有 Key 范围、别名、注册顺序和历史用量。
OpenAI 兼容端点继续接收目录中的调用名称。

- 每个请求在结束后写一行。写入失败不影响已经返回的响应，但要记错误日志和指标。
- 用量优先取上游返回值。取不到时标 `unavailable`，数值留空；失败或被取消的请求同样可能消耗了资源。
- 网关不更新 `TenantModel.used_tokens`。该累计值仍只由 `LLMBundle` 写入，避免两处计数。
- 查询按 Key、模型、时间范围、状态、`end_user`、客户端和会话筛选。`/usage` 仍直接对调用记录分组；
  概览的 7 / 30 天窗口、Key 的配额已用量读按日汇总表，24 小时窗口按小时分桶，仍读调用记录。
- **Key 持有者自查**：数据面的 `GET /v1/usage` 用调用方自己的 Key 认证，返回这把 Key 的名字、限额（`rpm`、`tpm`、`max_parallel`，没有的为 null，设有图片速率时另有 `ipm`）、
  配额 `quotas`（每项：`window`、`unit`、`limit`、`used`、`remaining`、`resets_at`，窗口短的在前，同一窗口里 token 在花费之前；
  `unit` 是 `usd` 或 `image_usd` 时三个数字是美元，精确到百万分之一；没有配额时是空数组；
  还没有被调用打开的 5 小时窗口 `used` 为 0、`resets_at` 为 null）以及今天和本月（UTC）的请求数、各类 token 和费用，
  自然周期的数字来自按日汇总表，5 小时窗口的已用量从窗口起点读调用记录。查询不会打开窗口。它不是一次调用：不写调用记录，不计入限额。用途是客户端自己的状态栏和余额显示（例如 CC Switch 的用量查询脚本）。
- **网关代搜的次数**记在调用记录的 `usage_details.web_search_requests` 里（第 4 节「联网搜索」），没有搜索的调用没有这一项。
- **保留与清理**（`api/model_gateway/retention.py`）：`log_retention_days` 大于 0 时，数据面进程每隔
  `log_cleanup_interval_seconds`（默认一天）删除早于保留期的调用记录，每批 1000 行，单次最多运行 300 秒，
  连续 3 批失败就结束本次、等下一次；做法取自 LiteLLM 的 `SpendLogCleanup`。多个数据面进程同时清理互不影响。
  保留期最少 62 天：概览的错误码分布、首字时延和 24 小时窗口仍读调用记录。停用、撤销 Key 不删除它的历史记录。

### 费用

- **价格来源**（`api/model_gateway/pricing.py`）：直接读随 `litellm` 依赖安装的价格表
  `model_prices_and_context_window_backup.json`（LiteLLM 代理拉不到远端时用的同一份），不导入 `litellm` 本身，
  也不维护自己的价格数据。按「厂商 → LiteLLM `litellm_provider`」的对照表加上游模型名查找；自部署和转售类
  厂商不在对照表里，没有价格，除非管理者在模型上填了价格。升级 `litellm` 依赖即更新价格。
- **算法**与 LiteLLM 的 `generic_cost_per_token` 对文本 token 的处理一致：缓存命中的输入 token 从输入里扣出、
  按 `cache_read_input_token_cost` 计（没有该价格时按输入价）；输入超过 `_above_<n>k_tokens` 阈值或落在
  `tiered_pricing` 某一档时，整次调用按那一档的价格计。
- **记账时机**：调用结束写调用记录时，按当时的价格算出 `cost` 存下来，之后改价不改写历史。
  模型没有价格或用量未知时 `cost` 为空，汇总里不计入。迁移之前的调用记录没有费用。
- 单位是美元 / token；管理页面按「美元 / 每百万 token」显示和输入。
- **定时拉取价格表**（`api/model_gateway/price_refresh.py`）：`price_map_refresh_hours` 大于 0 时（默认 24，设为 0 关闭），每隔这么久从
  `price_map_url` 拉一次 LiteLLM 的价格表（留空即 LiteLLM 仓库里的 `model_prices_and_context_window.json`，
  也可以是内部镜像地址或本机文件路径）。这是 LiteLLM 自己的做法：运行时拉远端，包里那份是兜底。这样新模型的价格
  不必等 `litellm` 依赖升级，依赖版本可以一直固定着。拉到的内容按 LiteLLM 的校验规则检查（至少 50 个模型、
  不少于当前在用条目数的一半），通过才替换；拉取失败或校验不过时继续用上一次成功的结果，从没成功过就用包里那份。
  数据面有定时循环。主 API 在打开网关模型目录、图库出现火山方舟作品、调用火山生图模型或查询缺价用量时按需触发。
  同一进程内复用正在进行的下载。两个进程各自持有一份价表，可能短暂不一致。
  它是一个对外网络请求，访问不了时只会记一条警告、继续用现有价格。已经存进调用记录的费用不受影响。
  默认地址在 `raw.githubusercontent.com`，连不上它的环境不必为了新模型的价格升级 `litellm`，把 `price_map_url` 换成
  能连上的同一份文件即可：内部镜像、本机文件，或 jsDelivr 对该仓库的镜像
  `https://cdn.jsdelivr.net/gh/BerriAI/litellm@main/model_prices_and_context_window.json`（2026-12-17 实测能拉到并通过校验；
  它是第三方 CDN，内容比仓库晚若干小时）。
- **缓存写入**：Anthropic 协议的上游单独报告写入缓存的输入 token，按价格表的 `cache_creation_input_token_cost` 计；没有该价格时按输入价。
  管理者自定的价格没有这一项，写入部分按其输入价计。
- **图像 token**：生图模型读入和生成的图像 token 有自己的单价（价格表的 `input_cost_per_image_token`、`output_cost_per_image_token`），
  文本 token 仍按 `input_cost_per_token`。算法与 LiteLLM 的 `calculate_image_response_cost_from_usage` 一致：按用量里的拆分分别计价，
  没有图像单价的模型（包括管理者自定价格的模型）图像 token 按文本价计。这些模型的条目没有文本输出价，不单独计图像 token 的话，
  生成的图会被记成 0 元。
- **按张计价**：价格表里没有 token 输入价、但有 `output_cost_per_image` 的条目（方舟的 Seedream）按张计：
  每张生成的图一份输出价，每张读入的参考图一份 `input_cost_per_image`，不看它报的 token。算法照 LiteLLM 的
  `litellm/cost/image/providers/volcengine`（2026-12-16 起的三档）：方舟的条目按一张图的像素分档，边长各放宽 5%，
  不超过 1536x1536 用 `output_cost_per_image_1K`，不超过 2048x2048 用 `output_cost_per_image_2K`，更大的用
  `output_cost_per_image_4K`，没有这一项时退回 `_2K`。每一档先读条目里 `provider_specific_entry.volcengine_image` 下的同名项，
  再读条目本身；某一档没有价格、或应答没说尺寸的图按 `output_cost_per_image`。图层拆分的每个图层都是一张图。
  张数未知时费用为空。已知的差距：最贵一档的价格 LiteLLM 目前只给国际站（BytePlus）的 `dola-seedream-5-5-*` 条目定了，
  国内站的 `doubao-seedream-5-5-*` 还没有，约 462 万像素以上的图仍按 `_2K` 价记，比方舟的账单低；LiteLLM 补上后随价格表
  生效，不用再改代码。同一处的 `free_input_images` 从本次输入张数中扣除，最低按零张收费。
  网关应答含正整数 `z_index` 时，底图和每个图层优先读取 `layer_output_cost_per_image_<档>`，没有独立层价时回用普通分档。
  平台生图已有明确的拆层操作标记，直接使用该标记。两处的价格计算共用同一实现。
  这些条目只在拉到的新价格表里（随依赖安装的 1.111.1 那份没有），访问不了外网的环境要把 `price_map_url` 指向内部镜像或本机文件，
  否则 Seedream 的调用可能缺少美元费用。[平台生图用量](../references/image-usage.md) 对部分缺价记录单列公开价估算，不回写费用或参与网关预算。
  管理者自定的价格仍是按 token 的，不能填每张价；给这类模型填了自定价格，它就改按 token 计。
- **语音转写**：按时长计价的模型用价格表的 `input_cost_per_second`（只读 `mode` 为 `audio_transcription` 的条目，别处同名字段是机器时间或视频秒数），
  乘以上游报的秒数；按 token 计价的模型，音频 token 按 `input_cost_per_audio_token`、其余按文本价。两种价格都有时，上游报了 token 就按 token，
  否则按秒，不相加，规则同 LiteLLM。目录的 `pricing` 用 `cost_per_second` 和 `input_cost_per_audio_token` 给出，按时长计价的模型不显示 token 价。
  管理者自定的价格仍是按 token 的，给按时长计价的模型填了自定价格，它的调用就算不出费用。
- **语音合成**：价格表里 `mode` 为 `audio_speech` 且有 `input_cost_per_character` 的，按文字的长度计；其余按 token，声音部分按
  `output_cost_per_audio_token`、文字部分按文本价。目录的 `pricing` 用 `input_cost_per_character` 和 `output_cost_per_audio_token` 给出。
- 尚未做：按次计费等其余非 token 价格；按服务层级（batch / flex）区分价格；按缓存时长（5 分钟 / 1 小时）区分写入价。

## 7. 限额

限额都是可选的，留空表示不限。没有配置任何限额的请求不经过限额器。

| 维度 | 字段 | 说明 |
|---|---|---|
| 单个 Key | `rpm_limit`、`tpm_limit`、`max_parallel_requests` | 每分钟请求数、每分钟 token 数、并发上限 |
| 单个 Key | `ipm_limit`、每日 `image_usd` | 每分钟按最大出图张数准入，按 UTC 自然日统计图像费用，两项可独立设置 |
| 单个 Key | `quotas` | 配额，按 token 数或按花费（美元），一个窗口每种至多一项，各自计数：`5h` 是滚动窗口，`day`、`week`、`month` 按 UTC 自然日、自然周（周一起）、自然月重置 |
| 单个模型 | `rpm_limit`、`tpm_limit`、`max_parallel_requests` | 存在模型设置行上，该模型所有 Key 合计，保护上游容量；多建 Key 不能绕过，换用别名或带前缀的名字也不能绕过 |

### 图像限额

在控制台的 Key 用量限制中填写每分钟出图张数和图像每日预算。也可在创建或更新 Key 时提交下列字段。
修改时 `quotas` 整表替换，请一起保留需要的其他配额。将 `ipm_limit` 设为 null 可单独取消速率限制。

```json
{
  "ipm_limit": 5,
  "quotas": [
    {"window": "day", "unit": "usd", "limit": 50},
    {"window": "day", "unit": "image_usd", "limit": 10}
  ]
}
```

**每分钟出图张数**（IPM）在转发前按请求上限整批计入固定分钟窗口，和同一 Key 的其他速率限制一起原子检查。
5 张额度下并发两单各 3 张，只有一单能通过。被拒绝的一单返回 429，`retry-after` 提示窗口重置秒数，
`x-ratelimit-remaining-images` 提示还可请求的张数。已准入的请求即使失败、断线或少出图，也不退还该分钟额度。
参考图、蒙版和中间预览不计入张数。同一网关请求换部署只占一次 Key 的张数。未设置 IPM 的 Key 不要求补充以下字段。

- 生图 JSON 和改图表单按 `n` 计，缺省 1。改图只接受单个同名文本值。方舟拆层按 `layer_decomposition_options.max_images` 计，含底图，缺省 30，范围 2 到 100。未支持的连续组图模式不能在限速 Key 上启用。
- Responses 和 Codex 的请求显式启用托管出图工具时，请传正整数 [max_tool_calls](https://developers.openai.com/api/reference/python/resources/responses/methods/create)。它是所有内置工具的调用次数上限，按每次调用可能生成一张图预扣，即使最后没有调用也占用本分钟额度。缺少上限或数量无效返回 400 `invalid_image_count`。限额仅覆盖网关可识别的协议字段，厂商须遵守上限。
- 共享计数使用 Redis，Redis 不可用时需要共享 IPM 的图片请求返回 503 `image_limit_unavailable`，普通请求保留原降级策略。显式配置 memory 时，每个进程独立计数。

**图像每日预算**使用请求开始时所在的 UTC 日期。每次可能出图的请求都从数据库读取这个 Key 已经结算的 `image_spend`。
Images 按整单费用统计，Responses 仅统计托管出图工具费用。总预算包含这些费用且只算一次。达到预算后新的这类请求返回
429 `insufficient_quota`，纯文字请求仍受原有限额管理。费用事后结算，执行中的并发请求可能超支，价格或用量未知的部分无法计入。
需要控制此风险时应同时配置 IPM 和并发上限。管理端 Key 详情与 `GET /v1/usage` 的 `quotas` 都能看到已用、剩余和重置时间。

升级前备份网关 Key、调用记录和日汇总。先由主 API 运行迁移 `a63f1c2d9e80`，再更新所有数据面实例，最后启用限额。
独立 Images 的既有费用从日汇总回填，托管出图仅能回填仍保留的日志中已计价的部分。降级前需要显式清除图片限额或恢复备份。
降级会丢失新增的图像费用拆分列，原来的总费用仍保留。

### 常规限额

实现在 `api/model_gateway/limits.py`：

- **准入**：请求解析出模型后、转发前检查。先看配额，再看 token 速率、请求速率和并发。
  任何一项拒绝都不消耗其他项的额度。
- **token 和花费事后结算**：用量在调用结束时才知道，花费由用量和价格算出，所以越线的那次调用会完成，下一次被拒绝。
  不做预留和对账。用量未知的调用不计入 token 速率和配额。
  按时长计费的语音转写、按字符计费的语音合成没有 token，不计入 TPM 和 token 配额；要限制它们的用量，用花费预算、RPM 和并发上限。
- **花费预算**按每次调用的已知美元费用计量。单位为 `usd` 时，先合并本次模型和托管工具费用，
  再按 `ROUND_HALF_UP` 四舍五入到整数纳美元（十亿分之一美元），最后累加。低于半纳美元的费用计为 0，未知费用不计入。
  Redis 和进程内计数器、调用日志及日汇总的 `budget_nano_usd` 使用同一规则。自然周期从日汇总累加，
  5 小时窗口从调用日志逐笔累加。`/v1/usage` 和管理页面的配额用量也按此计算。
  费用报表保留原有的 `cost`、`spend` 精度，合计可能与预算用量略有差异。独立的 `image_usd` 仍按当日 `image_spend` 检查。
  接口上的金额是美元，精确到百万分之一，上限一百万美元。同一个窗口的 token 配额和花费预算各记各的，5 小时窗口是同一个窗口，一起打开一起关闭。
- **升级到 [`fa7298cbe416`](../../configs/alembic/versions/fa7298cbe416_gateway_budget_nano_usd.py)** 前应排空网关请求并停止旧版写入，
  完成数据库升级后统一启动新版。迁移会扫描留存的计价日志并更新日汇总，请为锁等待和回填预留时间。
  旧日志按已保存的 10 位小数美元逐笔换算，已清理的部分只剩日汇总时，按每个汇总行扣除留存明细后的差额舍入一次。
  无法还原已丢失的逐笔精度。新版 Redis 只为 `usd` 配额启用 `:v2` 后缀，首次访问从数据库恢复，其他计数器不变。
  降级会丢弃新增的预算计量列，原始费用保留。回退必须让旧版从数据库重建受影响的美元计数，避免读到切换前的旧值。
- **花费预算的真实后端验收**（2026-12-04，本地库迁到 `9f6a3c1d7e2b`，原有的一把带配额的 Key 两项配额都改成了带单位的形状）：
  在管理页面建一把 Key，5 小时 $0.01、每周 500 万 token、每月 $1。真实的 Claude Code 2.1.335 用 `qwen3.5-plus` 调两次共花 $0.011575，
  越线的那次完成，第三次 1.3 秒内被拒，显示「This API key has used its quota of $0.01 every 5 hours. The quota starts over in 5 h, at …」；
  真实的 Codex 0.172.0 显示「You've hit your usage limit. Try again at …」，应答头里 5 小时窗口 100%、月窗口 1.2%。
  页面详情显示「5 小时 $0.0116 / $0.01」「本月 $0.0116 / $1.00」，在页面把 5 小时预算改成 $1 后立刻放行；数据面重启后已花金额和窗口终点不变。
  `qwen3.5-flash` 在价格表里没有价格，它的调用显示「未计费」、不计入预算。
- **速率窗口**：固定的一分钟窗口。
- **配额**：每个窗口第一次用到时读出已用量作为起点（自然周期读按日汇总，5 小时窗口从它的起点读调用记录），之后在计数器上累加，
  所以重启后配额依然有效。这是软配额：并发请求和落库时机可能带来一两次调用的偏差。一把 Key 有几项配额时，任何一项用完都拒绝。
- **5 小时窗口**是编程套餐的算法（Claude、Codex 的订阅，以及 claude-relay-service 这类中转的时间窗口都这样）：
  窗口由这把 Key 的一次调用打开，满 5 小时关闭；关闭之后的下一次调用打开新的窗口，新窗口从那次调用算起，不接着上一个窗口的钟点。
  这样持有者得到的是一个确切的时刻：到那时整份额度都回来。固定钟点的 5 小时格子（0 点、5 点、10 点……）没有理由，
  按调用逐笔过期的滑动窗口给不出这个时刻。窗口的起点存在 Key 这一行的 `quota_windows` 里，打开时锁行，两个进程不会各开一个；
  窗口还开着的时候进程只记在内存里，不再读库。调用结束时窗口已经关了的，它的 token 不算进新窗口。
  从调用记录回读一个窗口的用量时（重启后的起点、`/v1/usage`、管理页面），算的是在窗口里**结束**的调用：token 在调用结束时计入，
  而打开窗口的那次调用比窗口早到几毫秒，按开始时刻算会把它漏掉（2026-12-03 在真实后端验收时发现的就是这个：实时计数正确，
  回读的数少了第一次调用）。
- **并发**：准入时占位，调用结束时释放，包括上游失败、流中断和客户端断开。

拒绝一律返回 429，并写调用记录：

| 情况 | `type` | `code` | 响应头 |
|---|---|---|---|
| 请求速率 | `requests` | `rate_limit_exceeded` | `Retry-After`、`x-ratelimit-limit-requests`、`x-ratelimit-remaining-requests` |
| token 速率 | `tokens` | `rate_limit_exceeded` | `Retry-After`、`x-ratelimit-limit-tokens`、`x-ratelimit-remaining-tokens` |
| 并发 | `requests` | `concurrency_limit_exceeded` | `Retry-After: 1` |
| 配额用完 | `usage_limit_reached` | `insufficient_quota` | `x-should-retry: false`，没有 `Retry-After`；错误体带 `resets_at`（第 4 节「错误约定」） |

**让客户端自己显示用量。** Codex 从任何 provider 的应答头里读两个窗口的用量，显示在它的状态栏和 `/status` 里；网关在给 Codex 的每个应答
（按 User-Agent 认出，含被配额拒绝的那一个）上带 `x-codex-primary-used-percent`、`x-codex-primary-window-minutes`、
`x-codex-primary-reset-at` 和对应的 `secondary` 三个头：`primary` 是较短的窗口，`secondary` 是较长的，Codex 按分钟数给它们起名
（300 是它的「5h limit」，10080 是「weekly limit」）。一个窗口既有 token 配额又有花费预算时，报其中更接近用完的那一项；
窗口多于两个时报最接近用完的两个。数字是这次调用之前的用量。
2026-12-03 用 Codex 0.172.0 量过：它把这两个窗口记进了会话记录的 `rate_limits`（`used_percent`、`window_minutes`、`resets_at`）。
Claude Code 没有对应的显示：经网关接入时它不读 Anthropic 订阅的那组 `anthropic-ratelimit-unified-*` 头（同一天量过，带上也没有任何反应），
它能看到的是被拒绝时的那句原话；要常驻显示可以让状态栏脚本读 `GET /v1/usage`。

限制：

- **计数放在哪里由 `state_store` 决定**，默认 `redis`。`memory`：在数据面进程内，多个进程各自计数，重启后每分钟窗口清空。
  `redis`（`api/model_gateway/redis_state.py` 的 `RedisLimiter`）：常规限额和 IPM 放在 Redis，图像日预算直接读数据库，多个进程合并计数，重启不清空。
  做法照 LiteLLM 的 v3 限流器（`parallel_request_limiter_v3.py`）：一个 Lua 脚本先检查所有维度、全部通过才计数，
  所以无论多少进程并发，被拒绝的请求都不消耗任何额度；窗口仍是固定的一分钟。并发槽位带过期时间，进程崩溃留下的槽位
  在 `total_timeout_seconds` 加一分钟后自动释放。**Redis 不可用时除共享 IPM 保护的出图请求外，默认放行并退回本进程计数**（LiteLLM 也是这样），
  恢复后自动切回；期间的计数不会补记到 Redis。
- Redis 客户端在应答超时后会把同一条命令再发一次。准入脚本因此不把这个请求自己上一次占下的并发槽位算作别人的
  （机器繁忙时出现过：第一次已经占位，重发的那次看到槽位已满而拒绝了自己）；每分钟请求数在这种重发下仍会多记一次。
- 配额按 token 或按花费计，没有按请求数的；一周只有自然周，没有从第一次调用算起的 7 天。
- 花费预算用完即拒绝，没有只告警不拒绝的软预算，也没有主动通知（第 11 节「预算告警」）；预算是一把 Key 的，没有按租户或按最终用户的预算。
- 推理服务本身的并发上限仍由推理服务保证；网关限制的是准入。
- 严格预算（不可超支）需要预留、幂等结算和崩溃恢复，属于单独的扩展。

## 8. 管理面

管理接口挂在主 API 下，文件为 `api/apps/restful_apis/model_gateway_api.py`，由现有的路由自动注册加载，
响应沿用主 API 的信封。handler 用 `async def` 加 `Depends(get_async_db)`。

| 路由 | 用途 |
|---|---|
| `GET /api/v1/model-gateway/catalog` | 全部已登记模型的目录（第 3 节的属性，含 `supports_vision`、近 7 天请求数、生效价格 `pricing` 及其来源、管理者定的 `custom_pricing`、价格表里的上下文长度），以及全部连接和租户默认值 |
| `PATCH /api/v1/model-gateway/catalog/models/{model_id}` | 开放或关闭模型，设置别名、首选、多部署的权重和顺序（`weight`、`order`）、说明、模型级限额和价格（三个价格字段，传 `null` 回到价格表；只填输出价或缓存价而没有输入价返回 422）；别名已被另一个模型使用时返回 409 |
| `PATCH /api/v1/model-gateway/catalog/instances/{instance_id}` | 开放或关闭一个连接下的全部模型 |
| `PATCH /api/v1/model-gateway/settings` | 设置新登记模型的默认开放状态（`new_models_enabled`）、模型名映射规则（`model_routes`，整表替换，空数组清空）和联网搜索的搜索服务（`web_search`：`provider`、`api_key`、`api_base`、`max_results`；传 `null` 关闭）；三项各自可省略，省略的不变。规则指向不存在的调用名、搜索服务缺它需要的 Key 或地址时返回 400。`api_key` 省略时沿用同一个服务已存的 Key；目录里的 `web_search` 只有 `provider`、`api_base`、`max_results`、`has_api_key` |
| `POST /api/v1/model-gateway/settings/web-search/test` | 用请求体里的搜索服务（已保存或尚未保存，字段同上，另可带 `query`）搜一次，不保存：返回 `ok`、结果（标题、地址、摘要、日期）、耗时；失败时返回 `error_code` 和搜索服务的原话 `detail`（其中的 Key 已抹掉） |
| `GET` / `POST /api/v1/model-gateway/keys`，`PATCH .../keys/{id}`，`POST .../keys/{id}/revoke` | 创建、修改元数据和可调用范围、启停、撤销 Key |
| `POST /api/v1/model-gateway/keys/import/preview`，`POST .../keys/import/apply` | 平台管理员预览或原子导入当前租户的摘要清单，见[迁移已有调用方 Key](#迁移已有调用方-key) |
| `POST /api/v1/model-gateway/keys/{key_id}/rotate` | 轮换：换新密钥并只在本次响应返回；请求体可带 `grace_period_seconds`（0 到 30 天，默认 0），旧密钥在这段时间内仍可用 |
| `GET /api/v1/model-gateway/overview` | 接入地址、数据面健康状态、计数，以及最近 1 / 7 / 30 天的请求、失败、token、首字时延中位数、时间序列（每个时间桶的请求数、失败数、`total_tokens`、`prompt_tokens`、`completion_tokens` 和 `spend`；`models` 按窗口内最忙的 5 个模型拆分请求数、token 和费用，其余合并在 `other` 下，键的顺序见 `series_models`；`latency` 是该桶内成功调用的耗时 P50、P95 和首字中位数，没有成功调用时为 `null`），`totals` 另有成功调用的 `duration_p50_ms` / `duration_p95_ms`（耗时分位只能从调用记录算，按日汇总表里没有，所以回看范围受调用记录保留期限制；失败的调用不计入，拒绝在几毫秒内返回会把慢的上游算快）、Top 模型与 Key（含 `spend`）、最近失败；`totals.spend` 是窗口内的美元费用 |
| `GET /api/v1/model-gateway/logs` | 查询调用记录；`status_code` 按确切的状态码筛选，可与 `outcome` 同用；`client`、`session_id` 按客户端和会话筛选 |
| `GET /api/v1/model-gateway/sessions` | 按客户端会话汇总调用记录，最近活动的在前：每个会话的客户端和版本、Key、首末次调用时间、调用和失败次数、各类 token（含缓存命中）、费用、调用耗时之和、应答过的模型。只统计带会话标识的调用；可按 `key_id`、`client`、时间范围筛选并分页。一个会话是一个客户端用一把 Key 的一次运行，窗口内有调用就算在窗口里，数字只含窗口内的调用 |
| `GET /api/v1/model-gateway/usage` | 按 Key、模型、日期或 `end_user` 汇总用量 |

Key 的范围在创建和修改时校验：模型 ID 必须是本租户登记的模型，连接 ID 必须是本租户的连接。
限额字段在创建和修改时都可以带；修改时显式传 `null` 表示取消该项限额。配额是 `quotas` 列表（`window`、`unit`、`limit`；`unit` 省略时是 `tokens`，`usd` 和 `image_usd` 的 `limit` 是美元），修改时整表替换，
省略则不变，空数组取消全部配额；一个窗口的配额全部去掉时，5 小时窗口的起点一并清掉。Key 列表里每项配额带当前窗口的 `used`、`remaining` 和
`resets_at`（还没有被调用打开的 5 小时窗口为 `null`）。
调用记录按页查询（每页最多 100 条），用量汇总默认取最近 7 天，日期按 UTC 划分。
汇总里的 token 只累计用量已知的调用，`usage_unknown` 给出未计入的调用数。概览的时间桶也按 UTC 划分，
空桶补零；`base_url` 在监听通配地址且未配置 `public_base_url` 时为空，页面按当前主机名补全。
Web 管理页面在独立 Web 仓库的 `src/pages/settings/model-gateway/`，入口是设置里的「模型网关」：
概览、模型、API Key（明文只在创建后的弹窗里显示一次）、调用记录四个分区。
网关未启用时，页面显示「未启用」而不是错误。

编程客户端在页面上的入口（Web 仓库的 `client-setup.ts`、`model-routes.ts` 及其组件）：

- **接入指引**：概览里的「编程工具」列出 Claude Code 和 Codex 各自最近一次调用，「接入」按步骤给出配置：
  选模型、写配置、运行后等第一次调用出现（每 10 秒按 `client` 查一次调用记录）。写配置这一步先给一条安装命令
  （macOS / Linux 和 Windows 各一条，取的是第 4 节的安装脚本，模型写在脚本地址里，Key 在命令的环境变量里），
  手动的写法放在第三个页签：Claude Code 是 `settings.json` 的 `env`，三档模型别名都写成选中的模型；Codex 是
  `config.toml` 里的 provider，这种写法 Key 走环境变量 `GATEWAY_API_KEY`。
  创建 Key 后的弹窗里是同一份指引，配置里带着这把 Key，并且只把这把 Key 的调用算作接通。
- **CC Switch 一键导入**：只在手里有明文 Key 时出现，点击时才按 CC Switch 的 `ccswitch://v1/import` 协议拼出链接。
  网关地址是 HTTPS 时附带一段用量查询脚本，读的是 `GET /v1/usage`；CC Switch 不对明文 HTTP 地址运行脚本，所以本机地址不带。
- **模型名映射**：模型分区里编辑 `model_routes`，可以调整顺序，并用一个名字试出它会由哪个模型应答；
  判断规则与服务端一致（`*`、不分大小写、开放的模型的名字优先），以服务端为准。
- **配额窗口**：Key 的表单里「Token 配额」和「花费预算（美元）」各一行，每行四个窗口各一个输入框（每 5 小时、每天、每周、每月），留空即不设。Key 列表显示最接近用完的那一项并注明还有几项，
  详情里逐项列出已用量和多久后重置（5 小时窗口还没打开时写「下一次调用起开始计时」）。CC Switch 的用量脚本把每项配额报成一个套餐。
- **联网搜索**：模型分区里的按钮显示当前用的搜索服务，点开选服务、填 Key 或地址和每次返回条数；已保存的 Key 不回显，留空即不改。
  「试搜」用表单里现在的内容搜一次并列出结果或失败原因，不保存。
- **调用记录**：每行在 Key 下面显示客户端和版本，可以按客户端筛选；详情里有会话标识，可以一键看这个会话的全部调用，
  网关代搜过的调用另有一行搜索次数。
  另有「会话」视图（`GET /sessions`）：带会话标识的调用按会话汇总成一行，显示客户端、Key、应答的模型、调用和失败次数、
  token 和其中缓存命中的比例、费用、持续时间；点开一个会话就是它的全部调用。两个视图共用时间范围、Key 和客户端筛选。

## 9. 与 RAGFlow 跟进的隔离

网关代码放在 `api/model_gateway/`：`catalog`（目录桥）、`directory`（开放状态与命名）、`keys`、`store`（数据面持久化）、
`relay`、`usage`、`limits`、`pricing`（价格与费用）、`retention`（调用记录清理）、`app` 和 `server`（数据面进程）、
`management` 和 `schemas`（管理操作）。
它对现有文件的改动限于下表，全部是追加：

| 文件 | 改动 |
|---|---|
| `api/db/db_models.py` | 末尾追加网关自有表。建表函数只识别这个文件命名空间里的模型类，所以表定义必须在这里 |
| `configs/alembic/versions/` | `2c4e6a8b0d1f` 加健康检查表和 Key 轮换的三列；`3d5f7b9c1e2a` 给健康结果加失败分类和来源，状态多一个 `rate_limited`；`d1f3a5c7e9b2` 建表；`f3b5d7e9a1c2` 以模型目录取代发布（见下）；`0a2c4e6f8b1d` 加费用、模型价格、按日汇总表和清理用的索引，并回填汇总；`1b3d5f7a9c2e` 加权重、顺序和尝试记录，别名索引改为不唯一，并把已标记首选的模型的顺序设为 1（它原来独占共享的名字，升级后仍然排第一，其余同名模型作为后备） |
| `api/db/services/model_provider_service.py` | 新增只读的 `instances_for_owner()`，供目录列出没有模型的连接 |
| `common/app_config.py` | 新增 `model_gateway` 配置段 |
| `api/db/services/model_deletion_policy.py` | 目录取代发布后，网关不再登记删除保护引用 |
| `api/apps/restful_apis/model_gateway_api.py` | 新文件，管理路由 |
| `pyproject.toml` | 新增 import-linter 契约；把 `api/model_gateway` 纳入 mypy 严格检查范围 |
| `tests/support/integration_suites.py` | 登记集成测试文件 |
| [模型配置生命周期](../model-provider-lifecycle.md) | 引用表说明网关不阻止模型删除 |

不修改：`core/llm/*`、`api/db/services/llm_service.py`、`api/db/services/tenant_llm_service.py`、
`api/apps/restful_apis/openai_api.py`、`api/utils/api_utils.py`、`api/apps/__init__.py`，以及 `APIToken`。

依赖规则：

- `api.model_gateway` 不得导入 `core.llm`、`agent`、`api.apps`、`api.db.services.llm_service`、
  `api.db.joint_services`。先按直接导入约束，与仓库里其他契约的做法一致。
- 读取模型配置只通过一个模块（目录桥），它调用 `model_provider_service` 的
  `resolve_config()`、`models_for_owner()` 和 `instances_for_owner()`。网关其余部分不接触模型相关的 ORM。

模型删除不受网关阻止：目录随登记信息变化，被删除的模型从目录里消失；它的设置行留下但不再生效，
Key 范围里的对应 ID 保留，管理页面显示为已失效。

**从发布迁移到目录**（`f3b5d7e9a1c2`）：每个模型取一条发布记录（优先启用的，再按创建时间），公开名与模型名
不同的转为别名，启用状态、说明和限额照搬；对已经用过网关（有发布记录或 Key）的租户，从未发布的模型写成
关闭，保持迁移前的暴露范围；Key 的公开模型 ID 换成已登记模型 ID，找不到的丢弃；最后删除发布表。
同一模型的其余发布名不再可用。降级只在网关没有数据时可做。
`d1f3a5c7e9b2` 校验按模型先建的表时允许多出后续迁移增加的列。

跟进上游提交时，只有三类变更需要复核网关，其余提交与网关无关：

1. 模型配置解析的返回内容（上游地址、凭据、模型名、厂商名）。
2. 已收录厂商的地址归一化和模型名后缀约定。
3. 模型删除流程。

前两类由契约测试暴露，第三类由删除保护的集成测试暴露。

## 10. 阶段与验收

| 阶段 | 内容 | 完成证据 |
|---|---|---|
| P1 最小闭环（**已实现**） | 三张表和迁移；管理接口；数据面的 `/v1/models`、`/v1/chat/completions`、`/v1/embeddings`；调用记录；Key 的有效期和启停；模型删除保护 | 通用性准则第 1、2 条成立；真实 SDK 完成普通和流式调用，并能按 Key 查到记录 |
| P2 管控（**限额已实现**） | 限流、并发和软配额；用量汇总 | 限额按维度生效；多把 Key 不能绕过模型级上限；重启后配额仍然有效 |
| 模型目录（**已实现**） | 去掉发布；目录、开放开关、命名规则、别名与首选；Key 按连接或模型授权；概览；迁移 | 登记即可授权；同名模型名字稳定；迁移保持原暴露范围；按连接授权包含以后开放的模型 |
| 清理、费用与按日汇总（**已实现**） | 调用记录保留期清理；按 LiteLLM 价格表和管理者定价记费用；按日汇总表及回填 | 清理分批且不动汇总；两条引导路径的 schema 一致；费用、汇总与调用记录逐项对得上 |
| 多部署（**已实现**） | 同名或同别名的模型共同承接一个名字；顺序、权重、冷却、换部署重试；调用记录里的尝试记录 | 首选部署失败时由后备部署应答且记在后备名下；Key 的范围对每个部署生效；迁移后原首选模型仍排第一 |
| 共享状态、健康检查、Key 轮换、`/v1/messages`、价格表拉取（**已实现**） | Redis 限额计数与冷却共享；后台健康检查；带宽限期的 Key 轮换；Anthropic 协议入口；定时拉取 LiteLLM 价格表 | 两个限流器共用一个 Redis 时合并计数，Redis 不可用时退回本进程；健康检查结果进目录且不写调用记录；宽限期内新旧密钥都可用；Anthropic SDK 完成普通和流式调用；拉取失败或内容异常时价格不变 |
| 视觉模型（**已实现**） | `image2text` 登记由 `chat` 端点服务；目录和 `/v1/models` 标出读图能力；请求体上限 32 MiB | 只登记 `image2text` 的模型可被 OpenAI SDK 带图调用、被 Anthropic SDK 用 `image` 块调用，图片原样到达上游；视觉驱动与网关的地址一致 |
| 重排序（**已实现**） | `/v1/rerank`；按驱动收录的地址规则；DashScope 原生接口的协议转换；`meta.tokens` 用量 | 每个厂商的请求地址与驱动一致；通义的请求和响应双向转换后调用方看到的是同一形状；真实上游排序正确 |
| Anthropic 协议上游（**已实现**） | `Anthropic` 厂商的模型在 `/v1/messages` 上原样透传；`anthropic-version` / `anthropic-beta` 转发；Messages 用量解析；缓存写入价 | 真实 Anthropic SDK 的请求原样到达上游，流式逐字节返回；调用记录里的用量把缓存部分并入输入；混合协议的部署各收到自己协议的请求 |
| Responses（**原生透传已实现**） | `/v1/responses` 透传给提供该接口的上游；Responses 用量解析；目录的 `endpoints` | 真实 OpenAI SDK 的 `responses.create` 整段和流式调用成功且带图片的输入原样到达上游；404 不触发冷却 |
| Responses 到 chat completion 的桥（**已实现**） | 没有 Responses 接口的模型在 `/v1/responses` 上由 chat completion 应答；请求转换（LiteLLM）与清理；响应对象和事件流；按模型判断哪些走透传；同名部署里透传优先 | 真实的 Codex 0.172.0 经网关用一个只有 chat completions 的模型完成文本、工具往返、并行工具调用、思考、上下文将满时的本地压缩；规范的验收套件对桥的 HTTP 测试除压缩一项外全部通过；真实 OpenAI SDK 读得懂桥的整段和流式应答；通义 `qwen-plus` 经桥通过同一套验收，真实的 Codex 用它完成文本和多轮工具往返 |
| Open Responses 验收（**已实现**） | 响应对象按规范补齐缺的字段；`/v1/responses/compact` 透传；对规范的验收套件运行的脚本；对话过长的两个真实客户端场景 | 套件的 HTTP 测试在通义 `qwen-plus` 上 10 项过 9 项，不过的一项是上游没有压缩接口；什么都不缺的应答仍逐字节返回；真实的 Claude Code 在上游以输入过长拒绝后压缩并答完，真实的 Codex 在上下文将满时本地压缩 |
| 上游执行的联网搜索（**已实现**） | Responses 请求里的 `web_search` 托管工具原样转发；上游不认它时去掉重发并记住；上游执行的搜索次数记进调用记录 | 真实的 Codex 经网关接通义 `qwen3.5-flash` 搜索并作答，调用记录记到搜索次数；上游在流的开头拒绝这个工具时调用方只看到重发后的应答 |
| 花费预算（**已实现**） | 配额带单位：token 数或花费（美元）；花费按调用的费用计数，Redis 和进程内两套计数器都认；迁移把已有的配额改成带单位的形状 | 花费预算在越线的那次调用之后拒绝，错误信息写明金额；没有定价的模型不计入；重启后的进程从按日汇总（自然周期）和调用记录（5 小时窗口）读回同一个已花金额；迁移可重复执行、可回退 |
| 配额窗口与联网搜索（**已实现**） | 一把 Key 每个窗口一项 token 配额，含从第一次调用起算的 5 小时窗口；给 Codex 的用量响应头和 `usage_limit_reached`；Messages 请求里的 `web_search` 服务端工具由网关执行；搜索服务的设置与试搜 | 5 小时窗口的起点两个进程一致、重启后仍在；配额拒绝时 Codex 显示重置时刻、Claude Code 显示原话；真实 Claude Code 的 WebSearch 拿到网关给的链接；Anthropic 的 SDK 把网关拼出的消息当作 Anthropic 的来读 |
| 图像生成（**已实现**） | 模型能力 `image_generation`；`/v1/images/generations` 透传，含流式；图像用量与图像 token 计价；生图模型不做后台探测；火山方舟的生图模型（凭据信封、按张用量与按张计价）；改图 `/v1/images/edits`（表单逐片原样重发，独立的大小上限，OpenAI） | 真实 OpenAI SDK 经网关取到 `gpt-image-2.6-sunburst` 的图，整段和流式的用量、张数和费用都记进调用记录；经网关对方舟 `doubao-seedream-5-5-261028` 生成、改图、拆图层，张数、尺寸和按张的费用都记进调用记录；经网关对 `gpt-image-2.6-sunburst` 改图（带蒙版、两张图流式），读入的图像 token、张数和费用都记进调用记录；对话模型不能在这个端点上调用，反之亦然 |
| 原生图片适配与视频任务 | 万相、Gemini、FLUX；方舟及 Google Cloud 视频，逐 Key 隔离、独立结算、断点下载 | `test_model_gateway_native_images.py` 使用受控 HTTP 响应。`test_model_gateway_videos.py` 使用两个网关实例、隔离 PostgreSQL、MinIO 和受控厂商 |
| 语音转写（**已实现**） | 模型能力 `speech2text`；`/v1/audio/transcriptions` 透传，含流式；`/v1/realtime` 的转写会话；按时长和按音频 token 计价；录音与实时两种健康探测 | 真实 OpenAI SDK 经网关对 `gpt-transcribe` 完成整段、流式和纯文本，对 `gpt-live-transcribe` 边发边收；文字正确，时长和费用都记进调用记录；`test_model_gateway_realtime.py` 用真实的 WebSocket 服务和 SDK 覆盖拒绝、换部署、中断、超时和未提交就离开 |
| 语音合成（**已实现**） | 模型能力 `tts`；`/v1/audio/speech` 透传，含 SSE；只在 Realtime 会话里说话的模型由网关打开会话照读，六种格式边收边编码；按字符和按音频 token 计价 | 真实 OpenAI SDK 经网关对 `gpt-realtime-2.1-mini` 和 `gpt-realtime-2.1` 取到声音，转写回来与原文一致，用量和费用都记进调用记录；`test_model_gateway_speech.py` 用真实的 WebSocket 服务覆盖拒绝、换部署、中断、超时、分段和中途离开 |
| P3 按需 | 其余非 OpenAI 协议厂商；Messages 到 Responses 的转换；按花费的预算与告警；正文日志（手动开启）；管理审计；严格预算 | 每项单独立项和验收 |

验证按 [AGENTS.md 的验证表](../../AGENTS.md#验证) 执行：

- **单元**：Key 的生成、解析和校验；授权判断；命名与开放规则；流式用量解析（客户端是否要求用量两种情况）；
  错误映射；概览的地址推导和数据面探测。上游用受控的假服务，不依赖真实模型。
- **集成**：scratch 库上两条引导路径的建表和迁移；发布数据迁移到目录；目录、Key 范围和调用记录独立读回；网关不阻止模型删除；概览汇总。
- **契约**：同一条模型配置，网关与 `core/llm` 驱动算出的上游地址和模型名一致。
- **消费者**：集成测试用真实的 OpenAI Python SDK 调用网关。该 SDK 的 embeddings 默认请求 base64 编码，
  已覆盖。
- **真实上游**：`tests/manual/model_gateway_live.py` 在 scratch 库里登记环境变量给出的模型，经网关做一次
  普通调用和一次流式调用，并读回调用记录。它不随测试套件运行；每接入一类新的上游，手动跑一次。
  `MODEL_GATEWAY_LIVE_MESSAGES=1` 时再用 Anthropic SDK 调同一个对话模型，覆盖 `/v1/messages` 的转换路径
  （整段、流式、工具调用与结果、三种 `thinking` 设置、`count_tokens`，登记了视觉模型时加一张图）；升级 LiteLLM 后跑这一项。
  通义千问已跑过（2026-11-17，qwen-plus 与 text-embedding-v4，默认地址）：普通、流式和向量调用都返回 200，
  用量都来自上游，调用方没有收到多余的用量尾块；DashScope 兼容接口直接支持 base64 编码的向量。

对应的测试文件：`tests/unit/test_model_gateway_*.py`（Key、用量、目录契约、命名与开放、数据面、管理路由、概览）和
`tests/integration/test_model_gateway.py`（迁移两条引导路径、发布数据迁移、SQL 持久化、Key 生命周期、用量汇总与概览）。

通用性验收单列：说明和标签为空时照常调用和统计；改名不改写历史；标签不能改变授权和路由；
撤销 Key 后历史仍可查；全程不需要创建组织、应用或项目记录，也不需要发布模型。

## 11. 未决事项

**LiteLLM 升级之后还开着的（2026-12-02 记录）。** 依赖已从 1.82.5 升到精确固定的 1.111.1（第 4 节），留下三件事：

- 流式转换是否换回 LiteLLM 重写后的 `AnthropicStreamWrapper` 没有评估；现在仍用 `anthropic_stream.py`。请求清理仍然需要：
  1.111.1 的适配器照样原样带过它不认识的 Anthropic 字段。
- 1.111.1 的 Windows wheel 把随包的三份 tiktoken 编码表打成了 CRLF 换行，校验和对不上，tiktoken 会删掉它再去下载
  （Linux x86_64 的 wheel 实测正常）。网关的 `count_tokens` 不受影响（第 4 节），但 Windows 开发机上 LiteLLM 自己内部的计数
  第一次会联网。没有向上游报告。
- 1.111.1 安装后约 150 MB（1.82.5 约 52 MB），带一个按平台编译的原生模块，wheel 不再是纯 Python；镜像构建和 arm64 没有验证。

**编程客户端直接接入还开着的（2026-12-02 记录）。** 已做的见第 4 节「同协议优先」和「编程客户端的入口」。

- 其余厂商和自部署引擎的 Messages 接口、其余托管厂商的 Responses 接口：要对它们的真实服务核对后再开放，手头只有通义的 Key。
- 管理页面的接入指引、模型名映射、配额窗口、联网搜索和调用记录里的客户端、会话见第 8 节。一条命令的安装脚本见第 4 节，还没有在 macOS 和 Linux 的机器上实际跑过；
  CC Switch 的导入链接没有在装了 CC Switch 的机器上点过，只核对了它的协议文档。
- 提示缓存的实测（2026-12-03，通义 `qwen3.5-flash`）：Claude Code 同一会话的第二个请求经通义的 Messages 接口命中了全部
  一万四千多个前缀 token，调用记录里的缓存读写数字与上游一致；此前记的「命中都是 0」是因为那几次每个会话只有一个请求。
  通义对这个模型只做显式缓存：带 `cache_control` 的 Messages 和 chat completions 请求命中，不带标记的不缓存，
  Responses 接口不缓存，所以 Codex 走通义的 Responses 接口时没有缓存可用，这是上游的行为。走桥的模型不同：2026-12-06 实测 `qwen-plus`，
  通义在 chat completions 上给了它隐式缓存，Codex 同一会话的第二个请求起命中了绝大部分前缀（第 4 节的桥）。还开着的三处：
  转换路径（Messages 转 chat completions）会丢掉 `cache_control`，对认这个标记的 OpenAI 协议上游（通义的 chat completions 实测认）就没有缓存；
  Responses 的 `previous_response_id` 指向的应答只存在于生成它的那个账号上，现在的粘性不按应答 ID 找部署；
  转给 OpenAI 的请求没有替调用方补 `prompt_cache_key`。
- Responses 到 chat completion 的桥已做（2026-12-04，第 4 节），任何 OpenAI 协议的对话模型都能给 Codex 用。还开着的：
  真实上游只对通义的 `qwen-plus` 跑过（第 4 节）；`qwen-flash`、`qwen-max`、通义转售的模型和其它厂商没有跑，并行工具调用、思考的往返和上下文将满时的压缩也只在脚本上游下验证过；
  真实的 Codex 在这台机器上读不到文件内容（它自己的执行策略拒绝每一条命令），工具往返验证到了，文件内容没有；
  走桥时没有联网搜索，也没有压缩接口；思考只发 `reasoning_effort`，通义的 `enable_thinking` 不发；对话中途的 system 消息原位发出，只收开头一条的服务会拒绝；
  Codex 的自由格式工具（`apply_patch`）走桥时包成函数，只有单元测试，没有用认识这个工具的 GPT 模型实测；
  Anthropic 协议的模型在这个端点上仍然不可用。
- 转换路径上通义的思考开关是 `enable_thinking`，适配器发的是 `reasoning_effort`；通义走了自己的 Messages 接口后只影响登记了私有代理地址的情况。
- Codex 的目录依赖数据面能读到 `openai/codex` 的发布文件；访问不了 GitHub 的部署要给 `codex_release_files_url` 配镜像或本机目录。
- Open Responses 的验收已跑（第 4 节 Responses 末尾），还开着的三处：上游没有 `/responses/compact` 时网关不代为压缩（两个客户端都不用这个接口）；
  没有 Responses 的 WebSocket 传输；透传时流式思考文本的事件名随上游（OpenAI 的叫法），与规范不同（桥发的是规范里有的 summary 事件）。
- 第一次 `/v1/messages` 转换要等 LiteLLM 导入；`messages_api_warm_up` 关着时，这次导入发生在请求路径上。

**配额窗口与联网搜索还开着的（2026-12-03 记录）。** 已做的见第 4 节「联网搜索」和第 7 节。

- Responses 协议（Codex）的 `web_search` 托管工具不由网关执行：上游有这个工具时由上游搜索（通义 qwen3.5 系列实测可用，第 4 节 Responses），
  上游不认它时网关去掉它重发，走桥时根本不提供它，Codex 就没有搜索。要让网关接手，得在 Responses 的事件流上做同样的循环；
  桥已经在生成这条事件流，接手的位置就在那里。
- 哪些模型有 Responses 接口现在按模型判断（第 4 节 Responses），没有的走桥，Codex 的模型目录里不再有选了才知道不行的模型。
  名单是写在转发规则里的，依据是 2026-12-03 对通义的实测：通义给别的模型开放这个接口之后，它们仍然走桥，直到重新实测并改名单；
  自部署服务靠 404 / 405 学到，结论只在进程内，重启后每个部署再试一次；上游用别的方式表示「这个模型没有这个接口」（例如 400 加一句话）时学不到，原样返回。
  管理目录没有标出一个模型在这个端点上走的是透传还是桥。
- 搜索服务只有 LiteLLM 搜索接口里的那几个，没有国内的（博查、智谱的搜索 API 等），也没有不需要 Key 的托管服务；
  LiteLLM 的 SearXNG 这条路用本机的替身服务实际走过（第 4 节），其余七个托管服务没有实际调用过（手头没有它们的 Key），
  `web_search.search` 到 LiteLLM 的参数和失败映射由单元测试覆盖。上线前用「试搜」对选定的服务验证一次。
- 网关给的文本块没有 `citations`（Anthropic 会把引用位置标在文本上）；来源只在 `web_search_tool_result` 里。
- Anthropic 的其它服务端工具（`web_fetch`、代码执行等）仍然不执行；转换路径上照旧丢掉。
- 搜索服务的 Key 明文存在租户设置里，与模型厂商的 Key 同等对待。
- Claude Code 经网关接入时没有常驻的用量显示（第 7 节）；没有给它的状态栏脚本。
- 自然周之外没有「从第一次调用起 7 天」的窗口；配额不按请求数计（按花费的已做，见第 7 节）。

**语音转写还开着的（2026-12-24 记录）。** 已做的见第 4 节「语音转写」和「实时转写」。

- 通义的语音识别（`qwen3-asr-flash` 等）走 DashScope 自己的协议，需要一个转换器，网关暂时不能服务它。
- Realtime 的临时凭据（`/v1/realtime/client_secrets`）、WebRTC 和语音对话会话没有做；浏览器直连要把网关 Key 交给页面，只适合内部工具。
- 自定价格仍只有按 token 的，不能给模型填每秒的价格。
- 除 OpenAI 外的厂商只核对了地址，没有用真实的 Key 调用过。
- 说话人区分：OpenAI 当前推荐的模型没有这个能力，`gpt-4o-transcribe-diarize` 随旧模型一起停用。

**语音合成还开着的（2026-12-24 记录）。** 已做的见第 4 节「语音合成」。

- 音色列表：自部署的几家有 `GET /v1/audio/voices`，OpenAI 没有。网关没有提供，管理页面也不能试听。
- 时间戳、多说话人、声音克隆等各家自己的字段在透传时照样可用，会话里没有对应。
- 通义、火山、MiniMax、ElevenLabs 等不是 OpenAI 形状的服务各需一个转换器。
- OpenAI 以外的厂商只核对了地址，没有用真实的 Key 调用过。
- `/v1/realtime` 仍只做转写会话，语音对话没有做。

**待做：Messages 到 Responses 的转换（2026-12-01 记录）。** `/v1/messages` 的请求现在一律转成 chat completion。OpenAI 的新模型把一部分能力只放在 Responses API 上（例如 `gpt-6.1-terra` 在 chat completions 上不允许函数工具与推理同时使用），目前的处理是带工具时关闭推理（第 4 节）。对提供 Responses 的上游，应当把 Messages 请求转成 Responses 请求，流式事件逐类对应；反方向的「Responses 到 chat completion」已经做了（第 4 节），事件的对应关系可以照它反过来写。

**待做：预算告警（2026-11-25 记录，有需求时再做）。** 按花费（美元）的预算已经有了（2026-12-03，第 7 节），和 token 配额一样用完即拒绝；
管理页面上配额条超过 80% 变成警告色，没有任何主动通知。还要补的内容和可以照搬的设计：

- 告警阈值：LiteLLM 的 `soft_budget`（越线只告警、不拒绝），以及在预算的固定比例（如 80%）时提醒。
- 通知渠道还没定（Webhook、邮件或站内通知），这是开工前唯一需要先决定的事；LiteLLM 用的是 Slack / 通用 Webhook。
- 需要一次迁移（"本周期已告警过"的标记，避免重复通知）。

1. 响应里的 `model` 是否改写为调用名。改写流式响应需要逐块解析和重新序列化，与原样转发冲突。
2. （已定）多个数据面进程通过 Redis 共享限额计数；Redis 不可用时放行并退回本进程计数，见第 7 节。
3. 调用记录写入失败时，是否需要「拒绝新请求」的严格模式。
4. 管理接口是否需要自动化凭据（独立于登录态的管理 Key）。
5. embeddings 的 base64 编码依赖上游支持。上游不支持时，由网关转换还是原样返回上游错误。
6. 数据面是否提供挂载到主 API 的部署方式，作为独立进程之外的选项。

## 12. 参考与取舍

以下是 2026-11-15 与 2026-11-17 核对的同类实现，链接指向各项目默认分支，括号内是核对时的提交。
它们用于说明取舍，不表示这些项目策略相同，也不表示本设计复刻其存储结构。

| 取舍 | 参考 |
|---|---|
| 承接调用方已有 Key，复用 Key 管理和轮换。管理员通过摘要清单导入 | [LiteLLM v1.111.0 自定义凭据校验](https://github.com/BerriAI/litellm/blob/e3370c9d6152cc4407a55e06c101e3c7dd4168ab/litellm/proxy/management_endpoints/key_management_endpoints.py#L1842-L1859)、[Unkey SDK 的 MigrateKeys](https://pkg.go.dev/github.com/unkeyed/sdks/api/go/v3#Keys.MigrateKeys)（2026-11-27 核对） |
| 迁移 CLI 逐条报告未映射约束。MultiRAG 遇到未解决项时阻止整批写入 | [Bifrost 迁移 CLI 的归属、预算与未映射字段](https://github.com/maximhq/bifrost/blob/172617bb045c6f43d697843c115e64f0155ed143/scripts/bifrost-migration-cli/virtualkey.go#L18-L107)（2026-11-27 核对） |
| 限额计数放 Redis，一个 Lua 脚本先查后记，固定一分钟窗口，Redis 不可用时退回进程内 | [LiteLLM `parallel_request_limiter_v3.py`](https://github.com/BerriAI/litellm/blob/main/litellm/proxy/hooks/parallel_request_limiter_v3.py)（随依赖安装的版本，2026-11-25 核对） |
| 探测是 `max_tokens: 1` 的真实请求，结果落表 | [LiteLLM `health_check.py`](https://github.com/BerriAI/litellm/blob/main/litellm/proxy/health_check.py)、`LiteLLM_HealthCheckTable`（同上） |
| 推理模型的探测用 `max_completion_tokens: 16`；被限流不算故障，只有 401 和额度字样才算账号问题 | [new-api `channel-test.go`](https://github.com/QuantumNous/new-api/blob/main/controller/channel-test.go)、[`operation_setting.go`](https://github.com/QuantumNous/new-api/blob/main/setting/operation_setting/operation_setting.go)（2026-11-25 核对） |
| 失败按限流、凭据、额度、模型不存在、瞬时错误、超时分类；健康可以只从真实流量得出 | [Bifrost `failureclass.go`](https://github.com/maximhq/bifrost/blob/main/core/failureclass.go)（2026-11-25 核对） |
| 429 默认不计入熔断或离群 | [Portkey Circuit Breaker](https://portkey.ai/docs/product/ai-gateway/circuit-breaker)、[Envoy Outlier Detection](https://www.envoyproxy.io/docs/envoy/latest/intro/arch_overview/upstream/outlier) |
| 轮换保留 Key 本身，旧密钥有宽限期 | LiteLLM `/key/{key}/regenerate` 的 `grace_period`（同上） |
| Anthropic 协议入口的请求和整段响应用现成的转换器；流式事件、ping、模型列表形状照 LiteLLM 主干、new-api、Bifrost 和 [Claude Code 网关要求](https://code.claude.com/docs/en/llm-gateway-protocol) | LiteLLM 的 Anthropic 适配器 `litellm/llms/anthropic/messages/adapters`（随依赖安装的 1.111.1，2026-12-02 核对；1.82 时在 `…/experimental_pass_through/adapters`）；[new-api `relay-router.go`](https://github.com/QuantumNous/new-api/blob/main/router/relay-router.go) 同样在 OpenAI 协议渠道前提供 `/v1/messages` |
| 运行时拉取价格表，包里那份做兜底，校验后才替换 | [LiteLLM `get_model_cost_map.py`](https://github.com/BerriAI/litellm/blob/main/litellm/litellm_core_utils/get_model_cost_map.py)（同上） |
| 同一个名字下的多个模型是它的部署；`order` 先低后高、`weight` 加权随机；失败后冷却 5 秒，条件按状态码和一分钟失败率 | [LiteLLM `cooldown_handlers.py`](https://github.com/BerriAI/litellm/blob/main/litellm/router_utils/cooldown_handlers.py)、[`simple_shuffle.py`](https://github.com/BerriAI/litellm/blob/main/litellm/router_strategy/simple_shuffle.py)（随依赖安装的版本，2026-11-25 核对）；[new-api 渠道优先级与权重](https://github.com/QuantumNous/new-api) |
| 调用记录里保留每一次尝试 | [Bifrost 日志的 `attempt_trail`](https://github.com/maximhq/bifrost) |
| Key 除名称外的字段全部可选；归属层级可空 | [LiteLLM `schema.prisma`](https://github.com/BerriAI/litellm/blob/main/litellm/proxy/schema.prisma)（`09ce4f50`）、[GPUStack `api_keys.py`](https://github.com/gpustack/gpustack/blob/main/gpustack/schemas/api_keys.py)（`aba5c665`） |
| Key 为「公开标识 + 秘密」两段，只存摘要，明文只返回一次 | 同上 GPUStack；[TensorZero 认证文档](https://github.com/tensorzero/tensorzero/blob/main/docs/operations/set-up-auth-for-tensorzero.mdx) |
| 同协议上游走 HTTP 转发，强制上游返回流式用量 | [new-api `relay-router.go`](https://github.com/QuantumNous/new-api/blob/main/router/relay-router.go)（`b388140a`）、[GPUStack `routes/openai.py`](https://github.com/gpustack/gpustack/blob/main/gpustack/routes/openai.py) |
| 调用记录在请求结束后写一行，默认不存正文 | [LiteLLM `schema.prisma`](https://github.com/BerriAI/litellm/blob/main/litellm/proxy/schema.prisma) 的 SpendLogs、[new-api `log.go`](https://github.com/QuantumNous/new-api/blob/main/model/log.go)、[GPUStack `model_usage_details.py`](https://github.com/gpustack/gpustack/blob/main/gpustack/schemas/model_usage_details.py) |
| token 限额事后扣减 | [Higress `ai-token-ratelimit`](https://github.com/higress-group/higress/blob/main/plugins/wasm-go/extensions/ai-token-ratelimit/README_EN.md)（`0316bc90`）、[Bifrost `budget.go`](https://github.com/maximhq/bifrost/blob/dev/framework/configstore/tables/budget.go)（`a3cd2b5b`） |
| 不设发布步骤，已配置的模型即可授权；按提供商整组授权包含以后的模型 | [new-api `model/ability.go`、`controller/model.go`](https://github.com/QuantumNous/new-api)（`669d7749`）、[LiteLLM `auth_checks.py`](https://github.com/BerriAI/litellm/blob/main/litellm/proxy/auth/auth_checks.py)（`0cc072c9`）、[Bifrost `account.go`](https://github.com/maximhq/bifrost/blob/dev/core/schemas/account.go)（`09edfa35`） |
| 规范名带提供商前缀，避免同名冲突 | [Portkey Model Catalog](https://portkey.ai/docs/product/model-catalog)、[GPUStack `model_routes.py`](https://github.com/gpustack/gpustack/blob/main/gpustack/schemas/model_routes.py)（`8e252645`） |
| 上层开关是上限，Key 在上限内收窄；建 Key 时选「全部 / 自定义」 | [百炼 API Key](https://help.aliyun.com/zh/model-studio/get-api-key)、[方舟 API Key](https://docs.volcengine.com/docs/82379/1361424) |
| 默认资源范围内即可签发 Key；部门和成本中心用标签承载 | [OpenAI 项目 API Key](https://developers.openai.com/api/reference/resources/organization/subresources/projects/subresources/api_keys)、[百炼业务空间](https://help.aliyun.com/zh/model-studio/use-workspace)、[方舟 API Key](https://docs.volcengine.com/docs/82379/1541594) |
| 费用用 LiteLLM 的价格表、字段名和算法，不自建价格数据 | [LiteLLM `model_prices_and_context_window.json`](https://github.com/BerriAI/litellm/blob/main/model_prices_and_context_window.json)、[`llm_cost_calc/utils.py`](https://github.com/BerriAI/litellm/blob/main/litellm/litellm_core_utils/llm_cost_calc/utils.py)（`85ba26ff`） |
| 按日汇总表的列名和 upsert 累加；调用记录分批清理 | [LiteLLM `schema.prisma` 的 DailyUserSpend、`daily_spend_bulk_upsert.py`、`spend_log_cleanup.py`](https://github.com/BerriAI/litellm/tree/main/litellm/proxy/db)（`85ba26ff`） |
| 视觉是对话模型的能力标记，不是单独的端点；模型列表用 `architecture.input_modalities` 说明能不能读图 | LiteLLM 价格表的 `supports_vision`（随依赖安装的版本）、[OpenRouter 模型列表](https://openrouter.ai/docs/api/api-reference/models/get-models.md)（2026-12-01 核对） |
| 生图的登记能力叫 `image_generation`；对外是 OpenAI Images API 的形状，OpenAI 透传路径只换模型名 | LiteLLM 价格表的 `mode` 与 `supported_endpoints`（随依赖安装的 1.111.1）、[new-api `relay-router.go`](https://github.com/QuantumNous/new-api/blob/main/router/relay-router.go)、[OpenAI SDK 的 `ImagesResponse`](https://github.com/openai/openai-python/blob/main/src/openai/types/images_response.py)（2026-12-14 核对） |
| 图像用量的字段、流式事件的名字和张数字段 | [OpenAI SDK `images_response.py`](https://github.com/openai/openai-python/blob/main/src/openai/types/images_response.py)、[`image_gen_completed_event.py`](https://github.com/openai/openai-python/blob/main/src/openai/types/image_gen_completed_event.py)、[火山方舟 SDK `images.py` 的 `generated_images`](https://github.com/volcengine/volcengine-python-sdk/blob/master/volcenginesdkarkruntime/types/images/images.py)（2026-12-14 核对） |
| 图像 token 单独计价，输出没有拆分时算作图像 token | LiteLLM `litellm_core_utils/llm_cost_calc/utils.py` 的 `calculate_image_response_cost_from_usage`（随依赖安装的 1.111.1，2026-12-14 核对） |
| 方舟的生图字段放在请求体顶层原样转发；按张计价、按像素分档、参考图另计 | [LiteLLM `cost/image/providers/volcengine`](https://github.com/BerriAI/litellm/tree/main/litellm/cost/image/providers) 与价格表的 `doubao-seedream-5-5-*` 条目、[new-api 的火山渠道](https://github.com/QuantumNous/new-api/tree/main/relay/channel/volcengine)、[火山方舟 SDK `images.py`](https://github.com/volcengine/volcengine-python-sdk/blob/master/volcenginesdkarkruntime/types/images/images.py)（2026-12-16 核对） |
| 生图模型不做后台探测（与参考实现不同） | LiteLLM `litellm_core_utils/health_check_helpers.py`、[new-api `channel-test.go`](https://github.com/QuantumNous/new-api/blob/main/controller/channel-test.go)：两家的探测都是真实生成一张图，LiteLLM 的后台检查默认关（2026-12-14 核对） |
| 支持参考图的模型在模型列表里是 `text+image->image` | [OpenRouter 模型列表](https://openrouter.ai/docs/api/api-reference/models/get-models.md) 的 `output_modalities`（2026-12-14 核对） |
| 录音转写只换模型名；一个模型能用哪些端点看价格表的 `supported_endpoints`；价格按时长或按 token、不相加 | [OpenAI 语音转写指南](https://developers.openai.com/api/docs/guides/speech-to-text)、[OpenAI SDK 的 `transcription.py`](https://github.com/openai/openai-python/blob/main/src/openai/types/audio/transcription.py)；LiteLLM 价格表和 `cost_calculator`（随依赖安装的 1.111.1）。Bifrost 按 token 计价，时长计费的模型会记成 0；new-api 不读 `duration` 用量（2026-12-24 核对） |
| `response_format=text` 时向上游要 JSON | OpenAI 的纯文本应答没有用量（2026-12-24 对真实接口实测） |
| 实时转写是 WebSocket 转发，模型名取自 `session.update`，拒绝用 `error` 事件加 3000 / 4000 关闭 | [OpenAI 实时转写指南](https://developers.openai.com/api/docs/guides/realtime-transcription)、[OpenAI SDK 的 `realtime.py`](https://github.com/openai/openai-python/blob/main/src/openai/resources/realtime/realtime.py)；事件顺序、关闭码和未提交时没有用量由真实接口实测（2026-12-24） |
| 语音合成的端点是 `/v1/audio/speech`，声音原样转发，按字符或按 token 计价 | [OpenAI API 参考](https://developers.openai.com/api/reference/resources/audio/subresources/speech/methods/create)、[LiteLLM `cost/speech/calculator.py`](https://github.com/BerriAI/litellm/blob/main/litellm/cost/speech/calculator.py)、[vLLM-Omni](https://github.com/vllm-project/vllm-omni) 与 [Kokoro-FastAPI](https://github.com/remsky/Kokoro-FastAPI) 的同名端点（2026-12-24 核对） |
| 会话里照读：文字作为用户消息、指令说明只读不答，`response.done` 才算完成 | [openai-node 的 `examples/realtime/speech.ts`](https://github.com/openai/openai-node/blob/master/examples/realtime/speech.ts)、[openai-fm 的 `src/lib/realtime.ts`](https://github.com/openai/openai-fm/blob/main/src/lib/realtime.ts)。分段、`require_repeat_verbatim`、`reasoning.effort: minimal` 和「指令放在 `session.update`」由真实接口实测决定（2026-12-24） |
| 模型列表里是 `text->speech` | [OpenRouter 的语音合成说明](https://openrouter.ai/docs/guides/overview/multimodal/tts)（2026-12-24 核对） |
| 语音模型在模型列表里是 `audio->transcription` | [OpenRouter 模型列表](https://openrouter.ai/docs/api/api-reference/models/get-models.md)（2026-12-24 核对） |
| 请求体上限 32 MiB | [Anthropic API 错误说明](https://platform.claude.com/docs/en/api/errors)（标准端点 32 MB）、[OpenAI 图片与视觉指南](https://developers.openai.com/api/docs/guides/images-vision)（单次请求 512 MB）（2026-12-01 核对，经搜索结果摘要，未逐页打开） |
| 重排序接受 Cohere / Jina 形状，不同协议的上游由网关转换 | [LiteLLM `/rerank`](https://docs.litellm.ai/docs/rerank)（凭已有了解，未重新核对）；[DashScope 文本排序 API](https://help.aliyun.com/zh/model-studio/text-rerank-api)（2026-12-01 经搜索结果摘要核对兼容接口只覆盖 `qwen3-rerank`，原生请求和响应形状由真实调用确认） |
| 上游说 Anthropic 协议时原样透传，凭据放 `x-api-key`，版本缺省 `2023-06-01`，转发 `anthropic-beta` | new-api `relay/channel/claude/adaptor.go`、Bifrost `integrations/anthropic.go`、LiteLLM 主干 `messages/native/handler.py`（2026-11-26 记录时核对，2026-12-01 实现时未重新核对）；[Anthropic Messages 流式事件](https://platform.claude.com/docs/en/api/messages-streaming)（凭已有了解，由真实 SDK 的集成测试印证） |
| Responses 透传给原生提供它的上游，其余上游走 chat completion 的桥；请求方向用现成的转换，应答和流式自己生成 | [OpenAI Responses API](https://developers.openai.com/api/reference/resources/responses)（凭已有了解，事件和用量字段由真实 OpenAI SDK 的集成测试和对 DashScope 的真实调用印证）；[Open Responses 规范](https://www.openresponses.org) 的事件 schema 和验收套件（提交 `dce9ddb`，2026-12-04 对桥运行）；LiteLLM 的 `litellm/responses/litellm_completion_transformation`（随依赖安装的 1.111.1，2026-12-04 逐项试过，取舍见第 4 节） |
| 限流响应头和 `x-request-id` | [OpenAI 限流说明](https://developers.openai.com/api/docs/guides/rate-limits) |

更细的第三方源码对照不在仓库文档里维护，分层规则见
[CHN-ADR-05](../channel-program/DECISIONS.md#chn-adr-05--文档分层入库讲我们的代码本地讲别人的代码)。
