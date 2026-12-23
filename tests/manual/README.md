# tests/manual —— 手动性能/压测脚本

本目录**不被 pytest 收集**（见 pyproject `addopts --ignore=tests/manual`）。

这些脚本依赖运行中的服务器/真实 LLM/数据库，用于手动性能验证与压测：

```bash
uv run python -m pytest tests/manual/test_db_resilience.py -q          # 需要真实 DB
uv run python -m pytest tests/manual/test_llm_async_performance.py -q  # 需要 LLM 配置
uv run python -m pytest tests/manual/test_upload_concurrent_performance.py -q  # 需要运行中的服务器
```

模型网关的真实上游验证是一个脚本，不经过 pytest（输入见脚本开头的说明）：

```bash
uv run python tests/manual/model_gateway_live.py   # 需要真实模型服务的地址与凭据
```

模型网关对真实编程客户端的验收也是一个脚本：它在本进程起网关和一个按脚本应答的假上游，再启动本机安装的
Claude Code 和 Codex（各用独立的空配置目录），不出网、不计费。`--corpus` 把客户端请求的形状（不含提示词、
路径和凭据）写进 `tests/fixtures/model_gateway/clients`，供 `tests/unit/test_model_gateway_client_corpus.py` 回放；
客户端升级后重跑一次即可更新语料：

```bash
PYTHONPATH=. uv run --no-sync python tests/manual/model_gateway_clients.py --out <目录> --corpus
```

`--scenario search` 走 Claude Code 的联网搜索：脚本里的模型先经 ToolSearch 取出 WebSearch 再调用它，Claude Code 随即发出带
`web_search` 服务端工具的请求，由网关代为执行搜索。搜索服务是脚本里的替身，它的结果里有一个代号，最终回答里出现这个代号才算通过；
加 `--live`（需要 `MODEL_GATEWAY_LIVE_*`）换成真实模型，由模型自己决定去搜。
Codex 的搜索是 Responses API 的托管工具，由上游执行：`--live --scenario search --client codex` 问一个要上网才知道的问题，
以调用记录里记到的搜索次数判断上游确实搜了（通义要用 qwen3.5 系列的模型）。

Codex 另有一个 `bridge` 变体（`--client codex --variant bridge`）：它调用脚本上游里唯一没有 Responses 接口的模型 `chat-only`，
网关把它的 Responses 请求转成 chat completion、把应答转回事件流（`api/model_gateway/responses_bridge.py`）。除了 Codex 的常规场景，
它还跑 chat completions 上游特有的两种情况：不带 `index` 的并行工具调用，和把带工具调用的一轮写成 `stop`。

`--scenario full` 和 `--scenario toolong` 是对话过长的两种情形：前者让脚本里的模型报告上下文快满了，看客户端是否提前压缩；
后者让上游在第一个工具结果之后以「输入过长」拒绝，看客户端能否压缩后答完。实测的客户端行为记在 `docs/model-gateway/README.md` 第 4 节。

`/v1/responses` 对 Open Responses 规范的验收是另一个脚本：在本进程起网关（真实上游，`MODEL_GATEWAY_LIVE_*`），对它运行规范自己的验收套件。
套件不入库，取得方式和运行器（bun、`--runner "npx tsx"`，或 Node 24 起的 `--runner node`，后者不用装任何东西）见脚本开头；
只跑其中的 HTTP 测试，属于上游的结果会单独标出。上游没有 Responses 接口的模型（通义里 qwen3.5 系列之外的都是）自动走桥，
输出的 `upstream_apis` 写明实际调的是上游的哪个接口；`--scripted` 不要 Key，用只会说 chat completions 的替身验桥拼出来的形状：

```bash
PYTHONPATH=. uv run --no-sync python tests/manual/model_gateway_open_responses.py --suite <套件的检出目录>
PYTHONPATH=. uv run --no-sync python tests/manual/model_gateway_open_responses.py --suite <套件的检出目录> --scripted --runner node
```

模型网关数据面的套接字上限也是一个脚本。Windows 上数据面的事件循环用 `select()`，一次最多 512 个套接字，
超过进程就退出（原因和现在的行为见 `docs/model-gateway/README.md` 第 0 节）。脚本通过生产入口
`api.model_gateway.server.serve` 在子进程里起网关（内存存储，空闲端口），本进程扮演调用方和模型服务，
不出网，不需要数据库和 Redis，不碰正在运行的网关：

```bash
PYTHONPATH=. uv run --no-sync python tests/manual/model_gateway_socket_limit.py
```

三个场景各用一个新的网关进程，约一分钟跑完（`--scenario loop|flood|idle` 只跑其中之一）：`loop` 调用一个首选部署
指回网关自身的模型；`flood` 同时发起 `--connections`（默认 600）个调用，模型服务 `--hold` 秒后才应答；`idle` 打开
同样多的连接但什么都不发。每个场景输出一行 JSON，最后一行是 `result: OK` 或 `result: FAILED`。通过的条件是网关进程
始终存活并应答 `/healthz`、`loop` 的调用由真实部署应答且只到达模型服务一次、超出上限的调用方收到 503
`gateway_overloaded`。在 Windows 上的预期是 `flood` 得到 200 个 200 和 400 个 503；没有这些保护的代码在三个场景里
都以 `ValueError: too many file descriptors in select()` 退出。其他平台默认没有连接数上限，`flood` 全部得到 200
（先把 `ulimit -n` 调到 `--connections` 的两倍以上），可以加 `--max-connections 200` 验证上限本身。

## 跨进程恢复同一个 Canvas 表单

`agent_resume_ownership` 用三个独立 API 进程验证 `UserFillUp`。第一个请求在合成工具写下收据后等待，另一个进程向同一会话或草稿提交相同或不同的答案。另测任务绑定过期、进程退出后重新提交、跨用户访问和已撤销的发布版本。API 使用真实 HTTP、PostgreSQL 和 Valkey，仅模型与工具使用本地测试替身。

请先准备专用临时服务。将 `MULTIRAG_CONFIG_OVERLAY_FILE` 指向私有 JSON 覆盖文件，完整指定 PostgreSQL、Valkey（配置键 `redis`）、MinIO 和 Milvus 的 `127.0.0.1` 非默认端口。测试账号须能创建临时数据库，指定的 Valkey 数据库须空闲且无数据。仅在确认服务可丢弃后传入 `--disposable`。不要使用业务实例。输出目录必须尚不存在。

```bash
uv run --no-sync python -m tests.manual.agent_resume_ownership --disposable --out /tmp/agent-resume-check
```

每个场景保留合成请求的 HTTP 响应、进程号、工具收据、独立读取的 SQL 历史与草稿副本。`ledger/` 和 `*.database.json` 记录资源回收。若 `summary.json` 的 `violations` 非空，程序以 1 退出。当前运行时允许重复派单，出现 `repeated-tool` 即为失败。没有汇总文件表示检查未完成。单次请求的取消绑定过期只检验终态处理，无法模拟持久化执行权交接。真实外部动作的幂等与结果核对仍需单独验证。

## 真实生图夜间冒烟（默认关闭，启用后产生费用）

[Image provider canary](../../.github/workflows/image-canary.yml) 独立于 PR 和本地模型质量回归。
只有非 fork 仓库的受保护默认分支可以运行，定时为每天北京时间 04:47（前一日 UTC 20:47），也支持手动触发。
仓库总开关 `IMAGE_CANARY_ENABLED` 和对应厂商开关都设为 `1` 才执行。升级前已开总开关的仓库也需逐家选择，
包含原来的 OpenAI 和方舟。作业名带 `disabled` 时所有步骤跳过，不能算作验证通过。

| 厂商、型号 | 单次参数 | 仓库 Actions 变量 | GitHub Environment | 该环境的 Secret |
|---|---|---|---|---|
| OpenAI `gpt-image-2.6-sunburst` | 1024×1024、low | `IMAGE_CANARY_OPENAI_ENABLED` | `image-canary-openai` | `IMAGE_CANARY_OPENAI_KEY` |
| 方舟 `doubao-seedream-5-5-261028` | 1K | `IMAGE_CANARY_ARK_ENABLED` | `image-canary-ark` | `IMAGE_CANARY_ARK_KEY` |
| Gemini `gemini-nano-banana-3` | 1K、仅图像 | `IMAGE_CANARY_GEMINI_ENABLED` | `image-canary-gemini` | `IMAGE_CANARY_GEMINI_KEY` |
| BFL `flux-3.1-image` | 1MP、fast | `IMAGE_CANARY_BFL_ENABLED` | `image-canary-bfl` | `IMAGE_CANARY_BFL_KEY` |
| 通义万相 `wan2.7-image-pro` | 1K、1 张 | `IMAGE_CANARY_WAN_ENABLED` | `image-canary-wan` | `IMAGE_CANARY_WAN_KEY` |

1. 先在厂商侧为测试独立设限，使用仅能调用指定模型的低额度 Key。每个启用的厂商每夜预计一张，
   手动触发或重跑另计。按当前厂商价格预留费用，超时也可能计费。脚本限制请求次数，不提供金额硬上限。
2. 为需要测试的厂商创建表中环境，只允许受保护默认分支部署，分别配置环境密钥。不要使用仓库级同名密钥。
   确认托管 runner 所在地区允许访问对应服务。通义使用北京的 DashScope 地址，方舟使用北京地址。
3. 设置相应厂商的仓库变量，最后开启总开关。在默认分支手动运行一次，核对启用的作业和厂商用量。
   关闭时删除相应变量或设为 `0`。运行中的任务不会因此撤销。开启 Actions 失败通知，并检查最近成功时间，
   [定时任务可能延迟或漏跑](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule)。

[单次探测](image_generation_canary.py) 使用与 [平台手工验收](image_generation_live.py) 相同的生产驱动和最低档探测参数。
每个作业只提交一次生成，不重试，不另做付费连接检查。BFL 在同一时限内轮询已受理任务，BFL 和万相还需下载结果。
核对单张、解码和尺寸。OpenAI、方舟与 Gemini 验证总 token，方舟另验张数。万相检查上游报告的张数，
BFL 检查完成时的 credits，缺失时均报错。日志不写图片、签名链接、提示词、响应正文或异常原文。
配置错误退出 2，厂商、网络或响应异常退出 1。遇到 `http_` 或 `provider_` 前缀的 401、403 先看凭证与地域，
429 查配额，`invalid_response` 查尺寸、用量字段和模型变更。
编辑、拆层、Agent 文件回读和网关计价仍用手工脚本验收。离线回归可运行
`uv run --no-sync pytest tests/unit/test_image_generation_canary.py -q`，该测试用内存 HTTP 替身，不需要凭证。

## 测试归档

- 常规单元测试请写到 `tests/unit/`（纯净、无网络、外部依赖全部 monkeypatch）
- 需要真实服务的自动化测试写到 `tests/integration/` 并打 `@pytest.mark.integration`
