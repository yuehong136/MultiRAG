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

- 常规单元测试请写到 `tests/unit/`（纯净、无网络、外部依赖全部 monkeypatch）
- 需要真实服务的自动化测试写到 `tests/integration/` 并打 `@pytest.mark.integration`
