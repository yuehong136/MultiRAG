# H0-05.3 · 试点的配置、工具锁与界面

2026-12-25 · [RUN-ADR-19](DECISIONS.md#run-adr-19--v1-入口照常只锁动作工具) 的合同。取舍依据和实测见 [05.3 方案](HARNESS-05.3.md)。
**默认关闭，没有上线。** 开启要单独批准。

| 子片 | 内容 | 状态 |
|---|---|---|
| 05.3a | [配置](#配置)、[工具锁](#工具锁)、[浏览器请求](#浏览器请求)、[删除 Agent](#删除-agent) | 已实现 |
| 05.3b | [读接口](#读接口)、[事件流](#事件流)、[机器契约](#机器契约) | 已实现 |
| 05.3c | Web 可靠运行页 | 未开始 |
| 05.3d | 两仓组合验收 | 未开始 |

## 配置

主配置的 `run_platform` 一节，API、worker、投递和收尾进程读同一份。字段定义在 [`RunPlatformConfig`](../../common/app_config.py)，
装配在 [`assembly.py`](../../api/run_platform/assembly.py)。含密钥，只放本地覆盖或 `MULTIRAG_CONFIG_OVERLAY_FILE` 指向的文件。

```yaml
run_platform:
  enabled: true                    # 只决定 API 是否挂载 /api/v2/runs
  generation: pilot-1              # 台账的世代，四种进程都要有
  active_key_id: k1
  keyring:
    k1: <32 字节随机数的 base64url>  # 每版一个，加密密钥和摘要密钥由它派生
  agents: [<Agent ID>]             # 谁能发起。留空就停止新受理
  tools:
    - {server_id: <MCP 服务 ID>, url: https://example.internal/mcp, tool: search}   # 没有 action 就是只读
```

- 开启时缺世代、缺密钥，或者当前密钥不在密钥环里，进程拒绝启动。没有默认密钥，也不用会话密钥代替。
- 动作写在工具的 `action` 里，字段见[工具声明](COMMANDS.md#工具声明)，另外必须写 `approval: true`。
  现在没有审批服务，用到动作的图在受理时一律以 `tool_not_declared` 拒绝，所以配置写错也开放不了动作。
- **声明认地址。** 可靠运行在受理、每次开始执行和每次调用前都核对服务现在的地址，与声明不同就不发。
  已经受理的运行以 `run.failed`、`tool_not_declared` 结束。换地址要同时改声明。
- `agents` 只决定谁能用，不承担安全责任。不在名单里，或者要跑的不是已发布版本，返回 422，`details.reason` 为 `not_enabled`。
  已受理请求的重放、读取、填表和取消不受名单影响，重试算新的运行。
- 图必须从 Begin 直接进入一组表单，否则返回 422，`details.reason` 为 `form_required`。这是[受理协议](ADMISSION.md)原有的限制。

先建台账，再起进程。`gate` 由人执行，服务自己不会建台账或换世代：

```powershell
python -m api.run_platform gate open
```

`gate drain` 停止新的受理和执行，取消与收尾照常。换世代要写出旧世代的名字（`gate open --replace <旧世代>`），并且旧世代没有未结束的运行。

## 工具锁

声明为动作的工具，除可靠运行外谁都不能调用。锁在 [`MCPToolCallSession._leave`](../../common/mcp_tool_call_conn.py)，
平台连接外部 MCP 服务的所有工具调用都经过它，由[单测](../../tests/unit/test_run_assembly.py)固定，合并上游时新增一条出口会失败。

- 草稿、探索、OpenAI 兼容接口、分享、Webhook、组件调试、MCP 工具测试、首页和 Channel 都会被拒绝，请求不离开进程，
  模型或页面看到“只能由可靠运行执行”。[集成测试](../../tests/integration/test_run_tool_lock.py)逐个验证接收方收到 0 次。
- **编号或地址任一相同就算同一个服务。** 比较地址时忽略协议、默认端口、大小写、用户信息和查询串。
- 锁与 `enabled` 无关，平台关闭时仍然有效。声明为空时 v1 的行为不变，只读工具不受影响。

**锁管不到的地方，建立试点 MCP 服务之前先处理：**

| 绕开方式 | 处理 |
|---|---|
| HTTP 节点、代码节点或别的系统直接调用同一个业务接口 | 凭据只配在试点的 MCP 服务里 |
| 同一服务的另一个域名或 IP | 同上 |
| 还没有升级的旧进程 | 先让所有进程升到带锁的版本 |
| Go 版 API（[`docker/entrypoint.sh`](../../docker/entrypoint.sh) 可选） | 试点环境不启用 |

## 浏览器请求

- `Sec-Fetch-Site` 是 `same-origin` 就放行。没有这个头时，`Origin` 的主机和端口要与 `Host` 相同。其余一律 400，包括 `null`、同站不同源和重复的头。
  判断方法取自 Go 标准库的 [`CrossOriginProtection`](https://pkg.go.dev/net/http#CrossOriginProtection)，但读取请求也要过这一关。
- 不接受 Cookie，登录只用 `Authorization`。v2 挂在通用跨域中间件之外，任何响应都没有跨域头。

- 反向代理要把浏览器地址栏里的主机和端口原样传给 `Host`。[nginx 配置](../../docker/nginx/multirag.conf)为 `/api/v2/runs` 单独写了一段，
  因为共用的 `proxy.conf` 用 `$host`，会丢掉端口。网站用纯 HTTP 加 IP 访问时，浏览器不发 `Sec-Fetch-Site`，就靠这一项判断。

## 读接口

都只有发起人本人能读，每次重新核权，看不到的一律 404。写接口见[受理协议](ADMISSION.md)。

| 接口 | 返回 |
|---|---|
| `GET /api/v2/runs/targets/{agent_id}` | 能不能运行（`available`）、会用哪个已发布版本（`revision`）、不能时的 `reason` 和 `component_id` |
| `GET /api/v2/runs?agent_id=&before=&limit=` | 我在这个 Agent 发起的运行，新的在前，默认 20 条，最多 100 条。`before` 填上一页最后一个运行的编号，`more` 表示还有 |
| `GET /api/v2/runs/{id}/events?after=&limit=` | 序号大于 `after` 的事件，默认 100 条，最多 200 条，另有 `cursor`、`last_event_seq`、`terminal`（运行已结束） |
| `GET /api/v2/runs/{id}/actions` | 动作的操作名、状态、是否已核发许可、接收方编号，不含参数 |
| `GET /api/v2/runs/{id}/stream?after=` | [事件流](#事件流)，也接受 `Last-Event-ID` |

- `reason` 依次检查：`not_enabled`（不在名单）、`not_published`、`not_accepting`（台账没有开放）、`form_required`，
  以及[图预检](PROGRESS.md#受理前图预检)的各项。它只是提示，受理时会再查一遍。
- 列表里的 `excerpt` 是输入的前 60 个字，只给本人辨认用。历史擦除后没有这一项。翻页期间新增的运行不会让后面的页漏掉或重复。
- 查询参数只认表中列出的，多写、重复或带百分号编码都是 400。`after` 大于最新序号，或与 `Last-Event-ID` 不同，返回 400 `CURSOR_CONFLICT`。

## 事件流

实现在 [`live.py`](../../api/run_platform/live.py)。每个事件一段 `id`、`event`、`data`，`data` 是完整的事件。

- **PostgreSQL 是唯一来源，Valkey 只负责叫醒。** 每个进程只有一个订阅，另外每 5 秒用一条查询检查所有在看的运行。
  没有人在看时两者都停掉。通知全丢、Valkey 停机或不回应时，本机实测都在 7 秒内送达。
- 空闲的流不占数据库连接。每个进程最多同时用 4 个连接读事件，另加 1 个扫描。
- 先登记再读历史，所以两者之间提交的事件不会漏。
- **断开不是取消。** 最后一个事件发完，服务端正常结束，不发 `[DONE]`。

| 时限 | 值 | 到点后 |
|---|---|---|
| 保活注释 | 15 秒没有内容 | 发一行注释，不占序号 |
| 重新核权 | 24 到 30 秒 | 登录失效、停用或失去权限就结束，客户端重连时得到 401 或 404 |
| 一条流的寿命 | 8 到 10 分钟 | 正常结束，客户端带序号重连 |
| 一次发送或一次读库 | 10 秒 | 结束这一条，不影响别人，也不在内存里攒 |
| 同时打开 | 每人 4 条，每个进程 500 条 | 429 `RUN_CAPACITY_EXCEEDED` |

- 进程收到停止信号后，1 秒内结束所有的流。uvicorn 会等未完成的响应，不主动结束就停不下来。
- 只有单个运行的 SSE。[多运行的 WebSocket](CONTRACT.md#73-多-run-websocket-订阅) 和 `slow_consumer` 消息还没有实现，慢客户端直接断开。

## 机器契约

[`client.schema.json`](../../api/run_platform/protocol/generated/client.schema.json) 包含客户端用到的全部请求、响应和已知事件，由
`uv run --no-sync python -m scripts.generate_run_platform_schema` 生成，[单测](../../tests/unit/test_run_platform_schema.py)检查漂移。Web 从它生成类型，不手写第二份。

- 每种事件的 `data` 在写入时就按 [`payloads.py`](../../api/run_platform/payloads.py) 校验，新增种类或字段要先改那里。
- 客户端遇到不认识的事件要跳过内容，但仍要推进序号。

## 删除 Agent

[`DELETE /api/v1/agents/{id}`](../../api/apps/restful_apis/agent_api.py) 在以下情况拒绝，`data` 为 `{"running": 数量, "unsettled": 数量}`，平台关闭时同样检查：

- 有没结束的运行，包括团队成员发起的；
- 有结论为 `unknown` 或 `conflict` 的动作。

最后一次检查和删除在同一个事务里，先锁住 Agent 这一行。受理也要读这一行，所以两者总有先后，不会留下没有来源的运行。
删除账号和后台直接删库不经过这里，不受保护。

## 回退

先清空 `agents`，再等已受理的运行走完，然后依次停 worker、关 `enabled`。**`tools` 一直留着，锁才有效。**
要退到没有锁的旧版本，先撤掉试点 MCP 服务的凭据。已受理的请求不交给 v1。
