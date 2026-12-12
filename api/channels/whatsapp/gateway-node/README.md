# MultiRAG WhatsApp Gateway

这是独立的 Node 进程。Python supervisor 管理进程，worker 使用 HTTP 和 WebSocket 收发文本，API 在用户获准查看配对信息时读取当前状态。浏览器不直连网关。

## 安装和配置

在本目录用 Node.js 22.18+ 和 npm 执行以下命令。开发验证使用 Node.js 24.4.1。

    npm ci --no-audit --no-fund
    npm test

生产入口为 `node index.js`（也可用 npm start）。只在准备好连接真实服务后启动。由 supervisor 管理时不要重复启动第二份进程。网关不自动安装依赖。

| 环境变量 | 含义 |
|---|---|
| WHATSAPP_GATEWAY_TOKEN | 必填。由 API 和 supervisor 的秘密配置提供随机主密钥，至少 32 个非空白可打印 ASCII 字符。禁止放入 URL、Web 配置、命令行参数或日志。 |
| WHATSAPP_GATEWAY_HOST | 仅接受回环地址，默认 127.0.0.1，也支持 ::1。 |
| WHATSAPP_GATEWAY_PORT | 默认 3005。测试可设 0 由系统分配。 |
| WHATSAPP_GATEWAY_DATA_DIR | 默认 ~/.multirag/whatsapp-gateway。为单个网关进程准备专用持久目录，POSIX 下由运行用户拥有，权限 0700。 |

会话文件包含登录密钥。目录不得与其他服务共用，不应纳入版本管理或常规日志归档。使用受保护的存储，限制备份和运维账号的访问。一个目录只能由一个进程写入。停用、重绑后由运营方按保留策略清理确认不再使用的旧代次目录。普通停机不会删除这些文件。损坏的凭据会阻止启动该会话，先离线检查并隔离受损目录，再由获授权的用户重新扫码。

## 服务端接口

GET /health 仅返回进程存活状态。以下路径相对于 /whatsapp/{K}/。K 是 Python 根据租户、渠道、绑定和代次生成的 64 位小写十六进制摘要。HTTP 和 WS 握手都要求 Authorization 头，值为 Bearer 加空格和 HMAC-SHA256(主密钥, K) 的小写十六进制编码。worker 仅需当前会话的派生令牌。

| 请求 | 行为 |
|---|---|
| POST start | 空对象。幂等启动，返回快照。 |
| GET status | 返回快照，缺失会话返回 404。 |
| GET events/ws?after=0 | WebSocket 先发 snapshot，再发 seq 大于已处理游标的 event 和后续增量，支持 ping/pong。 |
| POST send | 提交 chat_id、text 和可选 reply_to_message_id。仅连接后可发，引用须来自同会话、同聊天的在存消息。 |
| POST stop | 空对象。取消定时重连，关闭订阅和连接，等候凭据写入，释放内存。 |

HTTP 成功信封为 {"code":0,"message":"","data":...}，发送和停止成功时 data 为 true。错误返回非零 code 和通用错误消息。参数错误 400、未授权 401、状态或引用冲突 409、上游发送失败 502。发送超时或断连时不能假定未投递，不自动重发。

快照状态包括 connecting、qr、connected、disconnected、expired、error、stopped。qr_data_url 只在二维码有效时提供，qr_updated_at 和 qr_expires_at 为 Unix 秒，单码有效期至多 20 秒。登录成功、过期、断线或停机会清除二维码。临时掉线约 3 秒后重连，收到退出登录事件则清理失效凭据并再次发起配对。SIGINT 和 SIGTERM 都会触发停机。

只转发已连接时的私聊和群聊文本，包含支持的消息说明文字。事件字段为 seq、kind、message_id、chat_id、chat_type、sender_id 和 text。按聊天和消息 ID 在内存去重，超过 1000 条时保留最近 500 条。以实际处理的 seq 推进 after。快照 event_cursor 是最新序号，不能作为消费确认。队列和引用缓存在进程重启、会话停止或退出登录时清空，跨进程幂等由 worker 负责。

## 本地受控联调

测试入口 test/controlled.js 拦截外部连接，使用合成 socket 和真实 Baileys 文件存储、PNG 生成、HTTP 与 WebSocket。仅用于独立临时目录和随机测试密钥。npm test 会自动创建和清理这些资源。

如需手动联调，创建专属的 WHATSAPP_GATEWAY_DATA_DIR 并选用独占端口。与 Python 共用测试密钥和端口，在独立运行 Node 时关闭 supervisor 自动拉起网关。执行 node test/controlled.js，等 Python 发出 start 且状态到达 qr 后，向临时目录下的 peer-in.jsonl 追加一行一个 JSON 对象。

```jsonl
{"op":"open"}
{"op":"message","id":"abc","chat":"10000000001@s.whatsapp.net","text":"hi"}
{"op":"disconnect"}
{"op":"logout"}
```

多个会话同时活动时指定 key。failSend 让下一次发送失败。peer-out.jsonl 仅记录测试动作和发送内容摘要。两个文件在受控进程启动时清空。结束后停止该进程并移除自有临时目录。此联调不验证真实配对、供应商可用性或最终投递。
