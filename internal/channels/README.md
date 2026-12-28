# 独立 Go 服务的 WhatsApp 文本渠道

生产环境由 [Python 渠道管理面和 supervisor](../../docs/channel-program/README.md) 掌管绑定、密钥和租约。本目录用于独立 PostgreSQL 上的 Go API，默认关闭。发现托管表、迁移未完成、所有者无效或目标对话已失效时，Go 停止处理对应账号。启用前先确认数据库和会话目录都独立于 Python 部署。

1. 在 [网关目录](../../api/channels/whatsapp/gateway-node/README.md) 按锁文件安装 Node 依赖。把 `RAG_PROJECT_BASE` 设为包含 `api/channels/whatsapp/gateway-node/index.js` 的绝对项目目录。
2. 给 Go API 设置 `MULTIRAG_WHATSAPP_DATA_DIR`，值为当前服务独占、权限 0700 的绝对目录。不要与其他网关共享。移除这个变量并重启 API 可关闭功能。API 通过 PostgreSQL 会话锁选出一个实例，生成进程内随机令牌并启动回环网关。使用多副本时，配对请求需要送到持锁实例，其他实例返回 waiting。网关退出后按退避时间重新启动。
3. 通过已鉴权的 `/api/v1/chat-channels` 管理账号。指定 `channel=whatsapp`、自己的可用 `chat_id`、名称和 `config={}`。默认只处理私聊。只有明确将 `private_chat_only` 设为 false 才允许群聊。网关地址、令牌和账号信息不从渠道配置读取。配置其他字段的历史记录不会启动。
4. 仅个人租户所有者可以读取 `GET /api/v1/chat-channels/{id}/runtime` 所示的状态、绑定 ID 和代次。同一所有者主动配对时，使用这两个值请求 `GET /api/v1/chat-channels/{id}/pairing?binding_id=…&generation=…`。二维码不可缓存、持久化或记录。PATCH 的 `status` 为 0 时停用，1 时启用。换绑、改消息策略或重新启用后按新代次配对。

每个外部聊天单独保存问答。成功提交的事件重放不会再次调用模型或发送。发送结果不确定时不自动重发，避免重复投递。上游断开、进程崩溃和内存事件队列溢出仍可能丢失尚未落库的消息。退出时等待在途工作取消和网关关闭，保留专用目录中的凭据。旧代次按运维策略离线清理。此接入只执行已绑定的 Dialog 文本对话，生产 Canvas 和其他渠道仍走 Python。

`TestWhatsAppGatewayPairingDeliveryAndShutdown` 在 `whatsapp` 构建标签下使用受控网关，须先安装上面的依赖。`TestChatChannelServiceOnPythonSchema/StandaloneWhatsApp` 在 CI 专用 PostgreSQL 中单独建 schema，验证撤权、并发重送、会话读回和清理。
