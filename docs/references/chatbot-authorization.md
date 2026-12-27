# 嵌入式 Chatbot 授权

`GET /api/v1/chatbots/{dialog_id}/info` 与
`POST /api/v1/chatbots/{dialog_id}/completions` 使用 `Authorization: Bearer <beta>`。
Beta token 必须唯一匹配 `APIToken.beta`，并绑定有效 tenant。
Dialog 必须属于该 tenant 且 `status=1`；同租户的其他 dialog、失效和不存在的
资源不能代替目标 dialog。

补全请求可传 `session_id` 续聊。会话必须同时满足
`dialog_id == 路径 dialog_id` 和 `user_id == token tenant_id`。
新会话的 `user_id` 由鉴权结果写入；请求中的 `user_id`、`tenant_id` 不参与授权。
历史空 owner 或其他 owner 的会话不会自动认领，需要重新建会话。
这条策略仅针对嵌入式 chatbot，不改变 Agent 会话中的外部用户标识合同。

授权在构造 SSE 响应前完成，同步与异步补全 service 在执行前重复校验。
无效 token 按统一 SDK 鉴权返回 HTTP 401、`retcode=109`；无权访问的 dialog/session
返回 JSON `code=109`，不创建 SSE、会话或调用模型。拒绝日志仅包含
鉴权 tenant 与资源 ID，不记录 token、问题或请求声称的用户身份。

## 发送和续聊

首个请求只创建会话、返回开场白和 `session_id`。即使已经传入 `question`，也不会检索或调用模型。
生产 Python 的非流式初始响应仍把这条 SSE 字符串放在 `data` 中。
拿到标识后，向同一路径提交 `session_id` 和非空 `question` 即可续聊。

- `quote` 默认关闭。启用时仍需对话本身允许引用。
- `internet` 接受布尔值和数字 0、1。`reasoning` 可为整数 0 至 4，显式 0 关闭本轮深度研究。
  省略时沿用对话配置。旧布尔值保留原来的开启语义。
- `doc_ids` 限定当前对话知识库中的文档，以逗号分隔，去重并去掉两侧空白。
  省略或 null 时沿用对话检索范围。空字符串、空分段和数组均拒绝。
  过滤无结果时不会回退到全库。无法按文档过滤的表格 SQL、目录扩展和知识图谱查询不参与这次检索。

流式续聊中，同一轮的 `id`、`session_id` 保持一致。`final: false` 帧只追加增量，
`start_to_think` 和 `end_to_think` 只标识处理阶段。前端不接收模型的私有推理或系统提示。
引用在 `final: true` 帧发送。若已发出正文增量，此帧的 `answer` 为空，否则携带完整正文。
`data: true` 标志成功结束。出错时检查 `code`，不要把提前断开当作成功。

保存前会重新核对租户、对话、会话归属和来源，在事务中锁定并读回最新会话。
同一会话并发提问按各自成功提交的顺序追加。每轮保存一对同 ID 的问答和一组引用，
不覆盖在此期间已完成的轮次。生成失败或在生成期间断开连接时不追加这一轮。
终帧发送前已提交的回答不会因为随后网络断开而撤回。

验证入口：

- `tests/unit/test_chatbot_access.py`：两个 service 的拒绝、执行前重验。
- `tests/integration/test_chatbot_authorization.py`：真实注册 HTTP 路由、SQL token
  校验、跨租户及会话拒绝、并发追加、生成中撤权和断连、独立连接读回。
- `tests/integration/test_chatbot_model_defaults.py` 覆盖模型选择、文档过滤、终帧引用和同步调用。
  测试使用受控的模型及检索响应。
