# H0-05.3 · 试点的配置、工具锁与界面

2026-12-25 · [RUN-ADR-19](DECISIONS.md#run-adr-19--v1-入口照常只锁动作工具) 的合同。取舍依据和实测见 [05.3 方案](HARNESS-05.3.md)。
**默认关闭，没有上线。** 开启要单独批准。

| 子片 | 内容 | 状态 |
|---|---|---|
| 05.3a | [配置](#配置)、[工具锁](#工具锁)、[浏览器请求](#浏览器请求)、[删除 Agent](#删除-agent) | 已实现 |
| 05.3b | 读接口与事件流 | 未开始 |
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

## 删除 Agent

[`DELETE /api/v1/agents/{id}`](../../api/apps/restful_apis/agent_api.py) 在以下情况拒绝，`data` 为 `{"running": 数量, "unsettled": 数量}`，平台关闭时同样检查：

- 有没结束的运行，包括团队成员发起的；
- 有结论为 `unknown` 或 `conflict` 的动作。

最后一次检查和删除在同一个事务里，先锁住 Agent 这一行。受理也要读这一行，所以两者总有先后，不会留下没有来源的运行。
删除账号和后台直接删库不经过这里，不受保护。

## 回退

先清空 `agents`，再等已受理的运行走完，然后依次停 worker、关 `enabled`。**`tools` 一直留着，锁才有效。**
要退到没有锁的旧版本，先撤掉试点 MCP 服务的凭据。已受理的请求不交给 v1。
