# MultiRAG 版本说明

## RAGFlow v0.26.1 对照

上游 RAGFlow v0.26.1 的发布说明记录日期为 **2026 年 6 月 17 日**。
本节记录 MultiRAG 与该上游版本的功能对照。MultiRAG 的 [Python 项目](../pyproject.toml)
和 [Python 管理 CLI](../admin/client/pyproject.toml) 各自使用 `0.9.9`。
容器标签使用 [Docker 部署约定](../docker/README.md#基础运行配置)，数据库使用
[PostgreSQL 的 Alembic revision](database-migration.md#启动会自动做什么)。
Web 源码按[消费者固定版本](../.github/consumer-web.json)核对。Go CLI 发布工作流仍待 GitHub Actions 运行。

| 上游事项 | MultiRAG 当前覆盖 |
| --- | --- |
| 编辑已注册模型的类型 | Web 的模型实例编辑器可以更新已注册模型的能力，包括视觉理解和 OCR。后端的实例模型 `PUT` 接口按模型替换所选能力，保留模型配置与状态。目录声明与实例实际能力分别查询。见[模型供应商生命周期](model-provider-lifecycle.md)、[供应商 API](../api/apps/restful_apis/provider_api.py)和 Web 的 `src/pages/settings/model-providers/components/instance-model-editor.tsx`。 |
| 将助手接入外部消息平台 | Channel 支持将对话或 Assistant 绑定到外部消息平台。当前 Python 注册表包含飞书、Discord、钉钉、Telegram、LINE 和企业微信，Web 按部署暴露的 provider manifests 展示可配置的入口。见 [Channel 文档](../api/channels/README.md)和 [Channel API](../api/apps/restful_apis/chat_channel_api.py)。 |
| Langfuse 按会话聚合多轮观测 | 同步与异步对话入口以及 `LLMBundle` 通过 Langfuse 传播会话属性。会话归属按租户、用户和会话标识生成，观测失败时业务请求仍可继续。本地覆盖采用受控 SDK 验证。见[对话实现](../api/db/services/dialog_service.py)、[会话属性](../api/db/services/tenant_llm_service.py)和[会话测试](../tests/unit/test_langfuse_sessions.py)。 |
| 补齐法国法语界面 | 当前 Web locale registry 提供简体中文、英语和韩语。上游法语增量未纳入这一客户端。见 Web 的 `src/locales/locale-registry.ts`。 |
| Embedding token 用量、输入截断和错误归因 | 已有批次用量累加、适用模型的输入截断，以及供应商错误分类与诊断信息脱敏。覆盖以各供应商实现和回归用例为准。见 [Embedding 实现](../core/llm/embedding.py)、[批次及截断测试](../tests/unit/test_embedding_provider_batches.py)和[错误分类测试](../tests/unit/test_embedding_model_errors.py)。 |
| Chat Completions 的 legacy 流式模式 | `POST /api/v1/chat/completions` 默认输出文本增量和独立的思考标记。请求体传 `legacy: true` 时输出累积的 `answer` 并嵌入 `<think>…</think>`。见[会话补全与流式示例](references/http_api_reference.md#会话补全)及 [SSE 回归测试](../tests/unit/test_async_chat_routes.py)。 |

本批新增面向 Linux、macOS 和 Windows 的 Go CLI 发布工作流。安装包包含 Office 原生解析能力，
安装脚本用 release 的 `SHA256SUMS` 验证对应平台的 CLI。资产与用法见 [Go CLI 安装说明](../tools/scripts/INSTALL_SCRIPTS_README.md)。
