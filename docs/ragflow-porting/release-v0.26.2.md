# RAGFlow v0.26.2 与 MultiRAG 的对应关系

上游 v0.26.2 的发布说明由 `5af798607` 补录，`6d6e32a1d` 将发布日期修正为 2026 年 6 月 29 日。下表按用户任务关联既有跟进记录。版本号和发布日期均属于上游。各项验证范围以所链批次为准。

| 上游事项 | MultiRAG 本地行为和边界 |
| --- | --- |
| WhatsApp 扫码、钉钉与企业微信连接 | [WhatsApp](batch-after-b777e502.md) 支持扫码和代次隔离，[钉钉](batch-after-6beae949.md) 支持 Stream，[企业微信](batch-after-99a25dca.md) 保留回调和 WebSocket 方式。受控平台联调不能证明真实租户上线。 |
| 会话连续性 | [渠道重绑](batch-after-5046626c.md) 按绑定、代次、租户和发送者隔离。相同绑定可重启续接，重新绑定会隔离原会话。 |
| 解析与分块 | [PaddleOCR](batch-after-59aedad5.md) 处理图片和 PP-OCRv6 的 ocrResults 分支。[法规 DOCX](batch-after-6beae949.md) 按正文顺序保留表格。普通 [DOCX 标题及 Markdown 表格](batch-after-5046626c.md) 防止非数字标题异常和重复入块。[Markdown 孤立标题](batch-after-99a25dca.md) 与后文衔接。 |
| 空目录和大库元数据 | [关联文件和元数据扫描](batch-after-5046626c.md) 先核授权再展开叶子。大库按实际归属分页，覆盖超过万条记录的场景。 |
| MCP 发现和文档分页 | [数据集清单](batch-after-99a25dca.md) 使用有效页大小并防止重复无进展。[文档元数据](batch-after-5046626c.md) 保留不足一页的结果，空页停止。 |
| Dataflow 调试、日志和重跑 | [调试链路与历史定义](batch-after-5046626c.md) 覆盖默认值、SSE 终帧和日志详情。上游随后在 `e83c1963d` 撤销中间节点重跑。历史定义可供查看，不能据此承诺从任意节点恢复执行。 |
| Google Cloud 多区域 | [Vertex AI](batch-after-5046626c.md) 聊天与视觉模型将 `eu`、`us` 显式路由到 `aiplatform.eu.rep.googleapis.com`、`aiplatform.us.rep.googleapis.com`，保留单区域和默认域名。真实云端模型的可用性取决于实例权限和供应商。 |
| 本地化和元数据表单 | [韩语覆盖](batch-after-5046626c.md) 与 [渠道和模型词条](batch-after-b777e502.md) 按本地语言集核对，产品无独立法语选项。[元数据新增](batch-after-6beae949.md) 已核表单提交与数据库回读。 |

同一提交对 v0.26.1 的两处改动只调整模型提供商和聊天渠道的栏目名称。
