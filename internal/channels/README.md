# 独立 Go 服务的文本渠道

生产环境由 [Python 渠道管理面和 supervisor](../../docs/channel-program/README.md) 掌管绑定、密钥和租约。本目录用于独立 PostgreSQL 上的 Go API，默认关闭。发现托管表、迁移未完成、所有者无效或目标对话已失效时，Go 停止处理对应账号。启用前先确认数据库和会话目录都独立于 Python 部署。

## 授权范围

在已鉴权的 `/api/v1/chat-channels` 创建账号。指定渠道名 `channel`、自己的可用 Dialog ID `chat_id`、名称和 `config={}`。默认只接收私聊。确需在外部群聊或频道公开使用这个 Dialog，且已确认允许向其中所有人提供其检索内容时，才设置 `config={"private_chat_only":false}`。配置其他字段的历史记录不会启动。外部发件人不会取得站内用户身份。

个人租户所有者可从 `GET /api/v1/chat-channels/{id}/runtime` 读取当前 `binding_id`、`generation` 和连接状态。PATCH 的 `status` 为 0 时停用，1 时启用。修改启停状态、目标或配置会推进代次，旧凭据不能自动恢复。停用后即使模型迟到，也会在写入、发送前重新核对权限。已经提交给外部供应商的请求无法撤回。

## 机器人接入

给 Go API 设置 `MULTIRAG_CHANNEL_CREDENTIALS_FILE`。使用独立、不可被其他用户写入的目录和服务账号可读的 0600 普通文件，填绝对路径，禁止软链接，限制 1 MiB。内容为 JSON 数组。每项提供渠道名、租户 ID、上述绑定 ID、目标 Dialog ID、代次和私有凭据。以下为结构示例，替换为独立测试账号后再启用。

```json
[
  {
    "provider": "telegram",
    "tenant_id": "<owner>",
    "channel_id": "<binding_id>",
    "dialog_id": "<chat_id>",
    "generation": 1,
    "credential": {"token": "<bot-token>"}
  }
]
```

| provider | credential 内的字段 | 启用前检查 |
| --- | --- | --- |
| `dingtalk` | `client_id`、`client_secret` | 开启 Stream 机器人事件，按原消息的临时地址回复 |
| `discord` | `token` | 确认 Gateway 的消息内容权限及目标频道的回复权限 |
| `telegram` | `token` | 仅长轮询，已设置 webhook 时拒绝启动，不替用户删除。文字为空时读取媒体说明 |
| `wecom` 机器人 | `connection_type="websocket"`、`bot_id`、`secret` | 机器人订阅和每次发送均需对端确认 |
| `wecom` 应用 | `connection_type="webhook"`、`corp_id`、`agent_id`、`secret`、`token`、`aes_key`，可选 `webhook_port` | 仅监听回环地址，默认 `127.0.0.1:3002`。由受控 HTTPS 代理转发 `/wecom/{binding_id}/callback`，不要记录查询串或请求体 |
| `qqbot` | `app_id`、`client_secret` | 开通对应私聊、群或频道事件。仅接收经认证的 Gateway 消息 |
| `feishu` | `app_id`、`app_secret`，可选 `domain` 和 `timeout_secs` | 自建应用启用长连接，订阅 `im.message.receive_v1`。域名选 `feishu`（默认）或 `lark`。超时范围 1 至 600 秒，默认 30 秒 |
| `line` | `channel_id`、`channel_secret`、`access_token`，可选 `allowed_user_ids`、`webhook_port`、`timeout_secs` | 默认监听 `127.0.0.1:3001`。通过受控 HTTPS 代理原样转发 `POST /line/{binding_id}/webhook` 和签名头 `X-Line-Signature`。代理不得记录请求体或凭据 |

LINE 的外层 `channel_id` 是本站绑定 ID，`credential.channel_id` 是 LINE 应用 ID。同一端口可为不同绑定提供回调。可填最多 1000 个 `allowed_user_ids` 限制发件人，空列表允许所有符合私聊策略的发件人。端口和超时用整数，超时范围 1 至 600 秒，默认 30 秒。回调正文最多 1 MiB，每次最多 100 个事件。队列满时返回 503，可由提供方重投。每次处理只在内存中保留当前消息的回复令牌。发送前令牌缺失或接收已满两分钟时使用 Push。长答案按每组最多五段发送，首组之后使用 Push。请求失败不改用其他方式重投。此独立入口与 Python 的托管回调分别部署，不能共用账号。

文件由持锁的机器人进程在接管时读取。重复登记的绑定或机器人会一起被过滤。缺失或未匹配的授权显示 waiting，单账号配置错误不会阻止其他账号启动。每个供应商账号仅绑定一个 Dialog，也不要在其他系统同时接入。文件修改、凭据轮换或重新绑定后，更新所有副本并重启。移除环境变量后重启可关闭机器人功能。密钥和供应商地址不能通过公开 API 指定。不要将私有文件提交到版本库。

## WhatsApp 配对

1. 在 [网关目录](../../api/channels/whatsapp/gateway-node/README.md) 按锁文件安装 Node 依赖。把 `RAG_PROJECT_BASE` 设为包含 `api/channels/whatsapp/gateway-node/index.js` 的绝对项目目录。
2. 给 Go API 设置 `MULTIRAG_WHATSAPP_DATA_DIR`，值为当前服务独占、权限 0700 的绝对目录。不要与其他网关共享。移除这个变量并重启 API 可关闭功能。API 通过 PostgreSQL 会话锁选出一个实例，生成进程内随机令牌并启动回环网关。使用多副本时，配对请求需要送到持锁实例，其他实例返回 waiting。网关退出后按退避时间重新启动。
3. 按上面的授权范围创建 `channel=whatsapp` 的账号。仅此渠道需要配对，且与机器人文件分开启用。同一所有者主动配对时，用状态里的绑定 ID 和代次请求 `GET /api/v1/chat-channels/{id}/pairing?binding_id=…&generation=…`。二维码不可缓存、持久化或记录。换绑、改消息策略或重新启用后按新代次配对。

## 消息交付和验证

每个绑定代次下的外部聊天单独保存问答。同一聊天内按消息 ID 去重，已处理的 Telegram 消息再编辑不会产生第二份答案。成功提交的事件重放不会再次调用模型或发送。发送结果不确定时不自动重发，避免重复投递。上游断开、进程崩溃和内存事件队列溢出仍可能丢失尚未落库的消息。退出时等待在途工作取消和网关关闭，保留专用目录中的凭据。旧代次按运维策略离线清理。此接入只执行已绑定的 Dialog 文本对话，生产托管渠道、Canvas、身份映射和交互卡片仍由 Python 处理。

`TestWhatsAppGatewayPairingDeliveryAndShutdown` 在 `whatsapp` 构建标签下使用受控网关，须先安装上面的依赖。`TestChatChannelServiceOnPythonSchema/StandaloneWhatsApp` 在 CI 专用 PostgreSQL 中单独建 schema，验证八种渠道的授权、消息重送、会话读回、所有者撤权和清理。其中企业微信和 LINE 用临时回环监听验证真实启动、数据库锁竞争和释放。其他供应商测试使用受控 HTTP、WebSocket 或 SDK 对端，未连接真实租户。
