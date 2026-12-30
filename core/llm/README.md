# 模型入口与调用契约

正式模型注册由 [`core/llm/__init__.py`](./__init__.py) 扫描
[`chat.py`](./chat.py) 完成。DeepSeek 使用 `LiteLLMBase` 的异步入口；
[`chat_model/base.py`](./chat_model/base.py) 与 `chat_model/models/` 仍提供同步入口。
排查模型行为时先确认实际注册和调用方，不只按模型文件名定位。

## 本机代理与模型地址

Python 的模型 HTTP 客户端在发送请求前校验全部 DNS 结果，并固定本次连接地址。
当本机代理通过 TUN 分配 Fake-IP 时，使用内置厂商默认 HTTPS 地址的模型无需调整代理的 DNS 过滤列表。
例如，OpenAI 聊天可继续使用 `https://api.openai.com/v1`。

兼容处理只适用于向公共模型传输层登记了厂商的调用。端点必须与
[`configs/llm_factories.json`](../../configs/llm_factories.json) 中该厂商的 HTTPS 根地址匹配，
最终请求也必须使用同一域名、443 端口和 API 路径前缀。全部记录须为 `198.18.0.0/15` 内的 IPv4 地址，
系统为每个地址选出的源 IP 须位于该网段，并属于已启用的点对点接口。连接保留原 Host、TLS 主机名和证书校验。

自定义代理域名、混合公私地址、宿主机 TUN 在容器内不可见、系统无法确认点对点接口等情况仍按公网规则校验。
排查时在运行 API 或 Worker 的环境检查解析结果与路由。网页抓取、MCP 和数据库连接不使用这项兼容处理。

## Perplexity 连接

同一连接可以选择 Sonar 对话和 `pplx-embed` 向量模型。自定义地址可以保留反向代理前缀，
末尾的 `/v1` 只使用一次。普通对话、流式对话和工具调用都使用 `/v1/sonar`。
向量仍按模型类型使用 `/v1/embeddings` 或 `/v1/contextualizedembeddings`，并将 `base64_int8` 向量解码为浮点数。

## GreenPT 连接

在模型提供商中选择 [GreenPT](https://greenpt.ai)，填写 API 密钥。默认端点是 `https://api.greenpt.ai/v1`。专有连接可以使用带前缀的根地址或 `/v1` 地址。模型发现只读取目录，展示的六个预设不代表当前账号已有权限。选择要用的模型后再验证和保存，验证会发起真实模型调用，可能产生费用。

`glm-5.2` 与 `kimi-k2.7-code` 支持对话和工具调用。`green-embedding` 和 `green-rerank` 分别用于向量和重排。`green-s` 与 `green-s-pro` 只处理已上传的录音，客户端用 Token 认证向 `/v1/listen` 提交原始音频，不使用聊天接口或实时转写协议。所有调用都使用选中实例的地址和密钥。

## AIMLAPI 连接

在模型提供商中选择 `aimlapi.com`，粘贴自己的密钥或通过 AIMLAPI 页面授权。只有部署方设置了自己的 `AIMLAPI_PARTNER_ID` 才能发起授权。默认合作方显示名为 MultiRAG，`AIMLAPI_PARTNER_NAME` 可修改显示名。`AIMLAPI_REQUESTED_USD_LIMIT_MINOR` 是申请的美元分额度，默认 1000。用户在 AIMLAPI 官方页面核对额度、决定是否批准。设备码只保存在服务端 Redis，成功后只向发起用户当前页面返回一次密钥。授权完成后仍需自行选择、验证并保存模型。

模型默认走 `https://api.aimlapi.com/v1`，私有连接填写完整地址。实例地址优先于底层适配器默认值 `AIMLAPI_API_URL`。更换地址需要重新输入密钥。发现模型只请求目录，按模型名合并对话、图像理解和向量能力。内置九项是可选预设，使用前请验证当前账号是否有权限。只有选择验证或实际调用才会执行推理，可能产生费用。

授权、模型目录、对话、图像理解和向量通过 `X-AIMLAPI-Source` 标注客户端。默认是 `agent/multirag`，部署方可设置 `AIMLAPI_SOURCE`。标识以字母或数字开头，后续还可使用 `._:+/-`，最长 128 个字符。凭据授权链接的 `source` 参数与请求头一致，可由浏览器用户看到，请勿填入密钥。修改来源或合作方后需要重新申请授权。

部署方的来源与可选的 `X-AIMLAPI-Partner-ID` 只发送到授权服务、官方模型 API 和明确配置的 `AIMLAPI_API_URL`。其他自定义代理只收到默认客户端标识。授权和模型请求均拒绝 HTTP 重定向。

授权服务默认访问 `https://app.aimlapi.com`，受信部署可通过 `AIMLAPI_APP_URL` 指定授权 API。浏览器授权和返回页只使用 `https://aimlapi.com`，将 `AIMLAPI_VERIFICATION_BASE_URL` 设为其他地址会停用账户连接。手动密钥仍可使用。

## 内置目录的取舍

`configs/llm_factories.json` 同时为新建实例和[已有连接的模型刷新](#已有连接的模型刷新)提供候选。
各进程按文件标识、修改时间和大小缓存目录，替换文件后下次读取即生效。多副本需同步分发文件，
新增驱动仍需发布代码。调整目录不会修改租户已保存的模型。
2026-11-26 按 RAGFlow Go 侧 `conf/models/*.json`（上游 `9b18b04df`）整体刷新：

- 对话与图像理解模型只保留 2026 年及之后发布的；上游有而本地没有的同厂商新模型一并加入，上下文长度以上游为准。
- 嵌入、重排、语音模型没有按年份清理，只去掉已被同系列新版本取代的旧版本。
- 转售类厂商（NVIDIA、GiteeAI、DeepInfra、Jiekou.AI、NovitaAI、302.AI、CometAPI、n1n、FuturMix）改为上游当前列表。
- 一个厂商的对话模型全部早于 2026 时，保留上游当前仍列出的那些（TokenPony、Replicate、GiteeAI、DeepInfra）；
  Azure-OpenAI 上游不再内置候选，本地同样清空，由部署名登记。
- XunFei Spark 的历史别名继续走 v1。官方默认连接的 `spark-x` 普通聊天用 v2，工具回合用 [X2](https://www.xfyun.cn/doc/spark/X1http.html)。明确指定的 v2 和自建端点保持原地址。
- StepFun 在中国区使用 `china`（`https://api.stepfun.com/v1`），在国际区使用 `default`（`https://api.stepfun.ai/v1`）。[Step Plan 订阅](https://platform.stepfun.com/docs/zh/step-plan/overview)使用 `plan`（`https://api.stepfun.com/step_plan/v1`）和订阅专用密钥。订阅与中国区按量计费共用域名，须按完整路径选择，具体模型以订阅权限为准。Python 未指定区域时继续访问中国区。自定义地址优先，切换目标或更改连接地址时需重新输入对应密钥。
- Tencent Hunyuan 按连接所选区域访问，现有 31 个聊天模型支持登记工具能力，4 个嵌入模型保持原接口。
- OrcaRouter 和 TokenHub 使用各自的 OpenAI 兼容聊天接口。TokenHub 的默认地址是 `https://aitok.cc/v1`，与腾讯混元隔离。这里只登记聊天模型。
- 工具开关以连接下模型的保存值为准。能力标记用于选择模型，实际可用性仍取决于该账号、模型版本和服务端点。Cohere V2 工具流按[官方事件顺序](https://docs.cohere.com/v2/docs/tool-use-streaming)处理，显式地址使用包含 `/v2/chat` 的完整端点。
- 上游新增而本地没有驱动的厂商不在此列。

## OpenRouter 文本嵌入

在模型设置中登记 OpenRouter 的文本嵌入模型，或从提供商返回的目录选择支持文本输入和
嵌入输出的模型。文档和查询使用同一模型及实例配置。每批最多 16 条，每条截断到 8191 个
cl100k_base 词元。配置提供商顺序后只使用列出的提供商，清空顺序则由 OpenRouter 路由。
已建库更换向量模型前需确认维数与索引兼容。

## OpenAI 内置目录

2026-10-29 按 [OpenAI 模型目录](https://developers.openai.com/api/docs/models)和
[退役公告](https://developers.openai.com/api/docs/deprecations)核对；2026-12-18 按这两页、
[全部模型](https://developers.openai.com/api/docs/models/all)与各模型页复核。
Python 使用 `configs/llm_factories.json`，并行 Go 实现使用
`configs/models/openai.json`，沿用各自 JSON schema。2026-11-26 起 Python 目录先行更新，
Go 目录随上游提交逐步跟进，两份不再要求逐项一致。
RAGFlow Go 的参照入口是 `conf/models/openai.json`，不是 Python 总目录；供应商声明仍需与官方接口核对。

内置聊天目录保留 GPT-6 / 6.1 / 6.2 / 6.3、GPT-5.6、5.5 和 5.4 / mini。
不再为新实例列出 GPT-3.5、GPT-4 系列、旧 o 系列、2026 年之前发布的 GPT-5 / 5.1 / 5.2、已弃用的 5.4-nano
以及 ChatGPT 专用别名。`gpt-5.2-pro`、[`gpt-5.4-pro`](https://developers.openai.com/api/docs/models/gpt-5.4-pro)
与 [`gpt-5.5-pro`](https://developers.openai.com/api/docs/models/gpt-5.5-pro) 只支持 Responses，
当前 Chat Completions 适配器不列出它们。需要 Daybreak Red 审批的
[`gpt-6-cyber`](https://developers.openai.com/api/docs/models/gpt-6-cyber) / `gpt-5.6-cyber`
与限定机构使用的 GPT-Rosalind 不作为通用候选。OpenRouter 的 `openai/gpt-6.2-astra-pro`
在官方目录没有对应模型 ID（模型页 404），不列出。
这只调整内置候选，不删除租户已保存的模型，也不更换其默认模型。

[`gpt-6.1-sol`](https://developers.openai.com/api/docs/models/gpt-6.1-sol)、
GPT-6.1 Terra 与 GPT-6 Astra 的工具调用需要 Responses；GPT-6 Sol / Luna 的
Chat Completions 工具调用要求 `reasoning_effort=none`。当前目录的 `is_tools` 无法表达
这些条件，因此 GPT-6 与 GPT-6.1 仅声明聊天/图像能力，不声明工具能力。
2026-11-26 增加 [`gpt-6.2-sol`](https://developers.openai.com/api/docs/models/gpt-6.2-sol) 与
[`gpt-6.2-astra`](https://developers.openai.com/api/docs/models/gpt-6.2-astra)：上下文 1,050,000、输出 128,000、文本与图像输入；
两者拒绝 `reasoning_effort=none`。
2026-12-18 增加 [`gpt-6.3-astra`](https://developers.openai.com/api/docs/models/gpt-6.3-astra)：
上下文 1,050,000、输出 128,000，支持 Chat Completions；文本、图像与音频输入，模型页只说明在 Responses 中直接发送音频，
目录按文本与图像声明。固定推理强度只列 `low` 至 `max`，不含 `none`；持续推理需省略推理强度。
6.2 与 6.3 的模型页都把 Chat Completions 列为支持的端点、把 function calling 列为支持的功能，没有附加条件；
[函数调用指南](https://developers.openai.com/api/docs/guides/function-calling)与[推理指南](https://developers.openai.com/api/docs/guides/reasoning)
只点名 GPT-6 Astra 与 GPT-6.1 Sol 需要 Responses 才能调用工具。2026-12-18 复核后，这三个型号声明工具能力
（此前按 GPT-6 Sol / Luna 的条件类推而未声明）。租户模型在登记时写入 `is_tools`，已登记的模型沿用原值，不随目录变化。
各型号可用的推理强度见[推理指南](https://developers.openai.com/api/docs/guides/reasoning)与对应模型页。
聊天请求过滤 GPT-6 的采样参数，保持调用方配置不变。2026-12-18 复核时，
[最新模型指南](https://developers.openai.com/api/docs/guides/latest-model)已改为 GPT-6.3 迁移说明，不再列出参数限制；
[Chat Completions 参考](https://developers.openai.com/api/docs/api-reference/chat/create)只说明推理模型的参数支持因模型而异、
`max_tokens` 已弃用并改用 `max_completion_tokens`，过滤规则维持不变。
Go 的 GPT-5 / GPT-6 请求同样省略采样参数，输出上限使用 `max_completion_tokens`，
显式推理强度通过 `reasoning_effort` 传递；其他模型仍使用原请求字段。

嵌入保留 text-embedding-3-small / large 与兼容用 ada-002，不自动迁移已建向量。
文件转写增加 [`gpt-transcribe`](https://developers.openai.com/api/docs/models/gpt-transcribe)。
图像生成列出 `gpt-image-2.6-sunburst` / `flare` 与 `gpt-image-2.5-sunburst` / `flare`，`max_tokens=0`；
它们只是候选，新连接的默认探测模型仍是对话模型。`gpt-image-2` 于 2026-11-10 公告弃用（2027-02-10 停用，
替代为 2.6 系列），2026-12-18 起不再列出。
whisper-1（2027-02-26 停用）暂保留现有接口兼容。tts-1 等三个旧的语音合成模型 2027-01-06 停用，新连接不再列出，已登记的在此之前照常可用；
现在列出的是 `gpt-realtime-2.1-mini` 与 `gpt-realtime-2.1`，类型仍是 `tts`，在 Realtime 会话里朗读，不走 `/audio/speech`，
见[网关说明的「语音合成」](../../docs/model-gateway/README.md)。音频模型没有可核实的文本上下文时使用 `max_tokens=0`，
不把文件字节上限当成 token 数。

仅输入凭据时，连接验证使用厂商的 `default_probe_model`，OpenAI 为 `gpt-6-luna`；
显式选择或自定义模型时验证所选模型，不按名称排序覆盖选择。探测仍验证一个代表模型，
不代表账号可访问全部内置候选；保存实例时重新验证。失败只返回固定分类和上游 HTTP 状态，
不回显异常正文、凭据、URL 或供应商响应载荷。

## 工具调用后的历史

两种入口共用 [`ToolHistoryMixin`](./chat_model/tool_history.py)。同一轮的所有工具调用
写入一条 assistant 消息，随后按调用 ID 写入每条 tool 结果，包括失败结果。
只包含工具调用的 assistant 消息显式写 `"content": null`，有正文时保留正文。
OpenAI 兼容链在 LiteLLM 清洗后恢复这个字段，避免下一轮请求遗漏必需的键。
非流式 SDK 工具调用没有 `index`，历史写入不能要求该字段存在。
异步流式调用按从零开始的连续 `index` 组装，整批校验通过后再执行工具。
索引缺失或不合法时返回索引错误。未绑定的函数名或冲突的调用身份也会中止整批，
不回放已收到的流，不执行同批中的其他工具。
同步调用保留顺序执行，异步调用保留现有并发执行和同步 session 的线程池桥接。

Qwen3 名称含 `-preview` 或 `2.4t-a95b` 时始终开启思考，其他 Qwen3 默认关闭，允许调用方显式开启。
DashScope、通义千问和 SiliconFlow 发送顶层 `enable_thinking`，vLLM 和通用兼容端点发送 `chat_template_kwargs.enable_thinking`。
知识编译与直接对话使用同一型号判断，单次调用的模板参数不能关闭强制思考。

DeepSeek V4 的知识编译请求关闭思考并将输出上限设为 32768。普通对话沿用各次调用的配置。
DeepSeek 驱动优先取 `max_completion_tokens`，没有提供时读取 `max_tokens`。只向模型发送一个正整数 `max_tokens`。

DeepSeek 的工具调用 assistant 消息携带 `reasoning_content`，供下一轮请求使用。
流式片段按轮累积；reasoning 与 tool_calls 同时到达也会保留。读取兼容
`reasoning_content` 与 `reasoning` 两种响应字段，空推理使用空字符串。
其他 provider 不因这一回传规则增加该历史字段，其已有推理展示继续保留。

## Agent 工具返回

Agent 的配置 `user_prompt` 是工具参数 schema 的 `default`，参数本身仍是带
`type` 和 `description` 的字符串 schema。

本地组件的 invoke 返回 `None` 时，工具 session 读取一次组件 `output()`。
若输出字典的 `content` 不是 `None` 或空字符串，使用该值；否则使用整个输出。
invoke 明确返回的空字符串、`False`、`0`、列表或字典都保持原值。
没有输出 accessor 的工具仍返回 `None`；读取输出失败交给现有工具错误处理。
callback 接收与模型相同的最终结果。

MCP 调用继续使用可信 binding 的原始工具名与既有 session、超时和授权机制，
不使用本地组件的输出回退。

相关回归：

```sh
uv run --no-sync pytest tests/unit/test_agent_tool_result_contract.py tests/unit/test_llm_tool_reasoning_history.py tests/unit/test_llm_stream_reasoning_content.py tests/unit/test_mcp_tool_binding.py -q
```

## 图像生成

接入模型、在首页出图、使用绘画选区或为智能体添加工具，见[生图与改图指南](../../docs/references/image-generation.md)。

`image_generation` 是本地能力（上游 RAGFlow 不做），只接当代模型，不为旧模型写兼容。

- **驱动**（`core/llm/image_generation.py`，注册表 `ImageGenerationModel`）：一个调用同时是生成和改图，
  `async_generate(prompt, images=None, **params)`。OpenAI 带图片时用 SDK 的 `images.edit`，否则用 `images.generate`。
  火山方舟（`VolcEngine`）使用 `images.generate(image=...)`。可灵（`Kling`）、通义万相（`Tongyi-Qianwen`）、`Gemini` 和 `BFL`
  使用[原生适配器](../../common/image_providers/native.py)。各驱动声明支持的参数和可用操作。
- **参数声明**：驱动用 JSON Schema 属性声明一次它的模型接受哪些参数（`PARAMETERS`），以及其中哪些适合按每次请求决定
  （`PER_REQUEST`）。`PER_REQUEST_UNLESS` 列出会把调用变成另一种调用的开关：配置里打开其中一个后，不再有参数交给对话模型。
  同一份声明生成给对话模型的工具 schema 和搭建者的配置表单，对应 LobeHub 模型卡的 `parameters`、
  Cherry Studio 注册表的 `supports`。只有固定的词表用 `enum`（背景、输出格式、审核）；尺寸和质量随模型换代，
  用 `examples` 给常用值，仍可填其他值。OpenAI 声明 `size`、`quality`、`background`、`output_format`、
  `output_compression`、`moderation`、`n`，按请求决定的是前三个（LibreChat 的 OpenAI 图像工具交给模型的三个）。
  驱动给出通用声明，[型号规则](../../api/db/services/image_capabilities.py)按已登记的模型名收紧参数和参考图上限。
  个人图库在预约时校验已知像素限制。Agent 工具按照同一份字段和枚举生成 schema，保留由服务商解释尺寸错误的路径。
  `moderation` 只对生成有效，OpenAI 的改图接口
  （SDK 的 `images.edit`）没有这个参数，驱动在改图时不发送它（`GENERATION_ONLY`），其余设置照常生效。
  声明里的 `object` 是一组选项（方舟的 `optimize_prompt_options`、`layer_decomposition_options`），表单渲染成分组；
  `boolean` 是「未设置 / 开启 / 关闭」三态，未设置时用模型的默认值。
- **参数下发**：`GET /api/v1/models` 和连接的模型列表里，生图模型条目的
  `image_generation` 包含 `parameters`、`per_request`、`per_request_unless` 和 `max_references`。
  按型号还可能包含 `mask_encoding`、`size_limits`、`reference_limits`、`layer_limits`、`transparent_requires_reference`。
  无可用驱动时参数为空，参考图上限为零。
  Web 的参数说明先取本厂商的中文说明（方舟的尺寸范围、图层格式），再取通用说明，都没有时显示驱动声明里的英文 `description`。
- **调用**：`LLMBundle.async_generate_image` 继续累计厂商回报的正数 `usage.total_tokens`，并独立记录每次生图尝试。
  见[平台生图用量](../../docs/references/image-usage.md)。可选的 Langfuse generation 只上报输入张数、操作类型和是否带蒙版，
  以及结果张数与 token 数或异常类型。
- **连接校验**：可灵使用随机外部任务 ID 查询任务，不发起生成。其他厂商真实生成一张图，用驱动的 `PROBE_PARAMS`（最便宜的参数）。没有免费调用能证明模型会出图；
  LiteLLM 的健康检查和 New API 的渠道测试也是这样。它只在用户校验连接时发生，不是定时探测。
- **图片落地**：模型返回的图片存成运行归属用户的运行时文件（`FileService.store_runtime_file`，
  与用户上传的附件同一处），得到 32 位文件 ID。历史里只有链接 `/api/v1/documents/runtime/<文件 ID>/image`，
  没有厂商链接，也没有 base64；读取走既有端点，只有归属用户读得到。这是 LibreChat 的 `file_id`、
  Dify 的 `ToolFile` 的做法。不放进 7 天过期的沙箱产物桶。
- **分享页和嵌入页**：访客没有登录身份，图存在 Agent 所有者名下。存图时把这次运行（Agent、会话、是否带登录身份）
  写进文件描述符；访客凭分享口令经 `GET /api/v1/agentbots/{agent_id}/sessions/{session_id}/images/{file_id}`
  只读得到本会话生成的图。回答里的链接和模型看到的内容不变，由页面换路径读取。
  授权细则见[Agent 运行文件](../../docs/references/agent-file-authorization.md)。
- **Agent 工具**（`agent/tools/image_generation.py`，函数名 `image_generation`）：模型只填 `prompt` 和可选的
  `image_ids`（要改或要参考的图片的文件 ID，LibreChat 图像工具的参数）。用哪个生图模型由搭建者在工具配置里定（`llm_id`）。
  工具给模型的结果是一句短文本加文件 ID，不含图片字节；图片经 `_ARTIFACTS` 由 Agent 附在回答末尾。
  一次运行里多次调用，每张图都展示。
- **工具的参数**：搭建者在配置里填了的参数（`params`，空值不算）对每次调用都生效，不交给对话模型。
  驱动标为按请求决定、而配置没填的参数，加进给对话模型的工具 schema，由它按用户的要求决定（例如「横版」选尺寸）；
  它也不填时由生图模型取默认值。这是 OpenAI 托管 `image_generation` 工具「填值，或留给模型」的语义：
  想锁住成本就把质量填死。工具在 Agent 构建时查一次所选模型属于哪个驱动；查不到时不给可选参数，调用时照常报错。
- **附件的文件 ID**：Agent 每次运行把工具的 `tool_context()` 接到系统提示后面；图像工具用它告诉模型
  本条消息附带的图片的文件 ID（LibreChat 的 `toolContextMap`）。没有它，「上传一张图让它改」会变成从零生成。
- **MCP 工具返回的图片**：`MCPToolCallSession.image_sink` 由 Agent 设置，图片按字节判定格式后同样存成运行时文件并展示；
  模型读到的是 `[Image: <类型>, shown to the user, file ID <ID>]`。没有 sink 或图片无效时仍是 `[Image: <类型>]`。
- **等待中的进度**：出图要十几秒到一两分钟，这段时间靠 Agent 运行的工具事件说明在等什么
  （事件合同见 [HTTP API 参考](../../docs/references/http_api_reference.md#agent-运行的进度事件)）。图像工具在其上给出三样东西：
  - `expected_output(**arguments)`：调用开始时声明将产出几张、多大的图（配置里固定的参数优先于模型填的），
    Web 据此按比例预留占位框。这是 LibreChat 按请求尺寸缩放占位卡、LobeHub 按张数和比例排网格的做法。
  - 结果文件：存好的图片挂在本次调用上（`current_tool_call().files`），随 `tool_result` 送达，图片在模型写完正文之前就显示；
    正文写到同一链接后由正文展示。对应 LibreChat 带调用 ID 的 `attachment`、Dify 的 `message_file`。
  - 审核拒绝：驱动把 OpenAI 的 `moderation_blocked` 识别为 `ImageRefusedError`，工具把这次调用记为失败、
    `error_code: "moderation_blocked"`，并告诉对话模型不要换说法重试、如实告诉用户（OpenAI 对该错误的建议）。
    用户看到固定的一句话，服务商的原话只在搭建者的步骤详情里。
- **没有进度百分比**：没有厂商给出预计剩余时间；Web 显示的是真实已等待的秒数（LobeHub 的做法），超过 20 秒补一句
  「复杂画面可能需要一两分钟」。不做模拟进度条，也不做局部预览图（`partial_images` 每张多约 100 个输出 token，出得快时一张都不发）。

- **随会话删除**：工具存下图片时在运行上留一条记录（`Canvas.keep_run_file`），运行结束时写到该轮回答的
  `generated_files` 上；删除会话或 Agent 时与用户上传的附件一起清理，仍被其他会话引用的保留
  （合同见 [HTTP API 参考](../../docs/references/http_api_reference.md#agent-运行的进度事件) 上方的「会话的文件随会话删除」）。
  不用消息的 `files`：Web 把它渲染成附件，图片会显示两次。此前的会话里图片只以链接写在正文中，不会被清理。
- **工具的报错**：工具里写给对话模型看的失败用 `common.exceptions.ToolError` 抛出（没选模型、参数不对、找不到要改的图），
  消息原样给模型；其他异常模型只读到一句固定的话，原文留在搭建者的步骤详情和服务端日志里。
  厂商因请求本身拒绝时（参数不认识、取值越界），驱动抛 `ImageRequestError`，工具转成 `invalid_arguments` 的 `ToolError`：
  厂商的原话（去掉请求 ID）给对话模型，它可以改正后重试。账号、额度、限流这类失败不属于这一类，模型只读到固定的那句话。

### 火山方舟 Seedream 5.5

`VolcEngineImage` 的基础声明以 `doubao-seedream-5-5-261028` 为准。绘画和 Agent 工具通过
[型号能力](../../api/db/services/image_capabilities.py)选取可用字段。5.5 支持拆层上限与可选文字识别。
`doubao-seedream-5-0-pro-260628` 与 `doubao-seedream-5-0-flash-260915` 支持拆层，最多 17 张，不带拆层选项。
`doubao-seedream-4-0-20260415` 及其短日期名称 `doubao-seedream-4-0-260415` 支持 14 张参考，不开放拆层。
5.0 Pro 和 4.0 可选 `fast` 提示词改写。仅有接入点别名时不推断已部署的型号。
具体限制见[方舟文档](https://docs.volcengine.com/docs/ark/image-generation-api?lang=zh)。下列参数和示例针对 5.5。

- **接法**：经 OpenAI SDK 的 `images.generate` 调 `<连接地址>/images/generations`（方舟官方教程和 LobeHub 的接法），
  方舟自己的字段放在请求体里原样发出。生成、改图、图层拆分是同一个端点，区别只在请求体：带参考图就是改图，
  不发到 `images/edits`（今年多个项目踩过的坑）。参考图以 data URL 内嵌，最多 10 张；固定要 `response_format: b64_json`，
  拿到就存成运行时文件，因为方舟给的链接 24 小时过期。连接的凭据可能是带接入点的信封，驱动只取其中的 key
  （`common/volc_auth.py`），生图模型按自己的模型名调用，不用对话模型的接入点。
- **参数**：官方 SDK 的请求字段里，`prompt`、`image` 由工具提供，`response_format` 由驱动固定；其余 9 个都在声明里：
  `size`、`background`、`output_format`、`watermark`、`seed`、`optimize_prompt_options.mode`、`safety_identifier`、
  `layer_decomposition`、`layer_decomposition_options`（`max_images`、`text_recognition`）。交给对话模型的是 `size` 和 `background`。
  5.5 实测拒绝的 `stream`、`sequential_image_generation`、`tools`、`guidance_scale`、`image_guidance_scale` 不声明；
  它不认识的字段（`n`、`quality`）会被静默忽略，所以也不声明。
- **尺寸**：`1K`、`1.5K`、`2K`（默认，画面比例随提示词），或「宽x高」像素值：总像素 921600 到 8294400、宽高比 1:16 到 16:1。
  这段范围写在给对话模型的参数说明里；越界时方舟的拒绝原话交给模型改正。对话模型倾向选大尺寸（实测要「横版 16:9」时
  选了 `2816x1584`），按像素分档计费，想锁成本就在工具配置里把尺寸填死。
- **水印**：方舟默认在右下角加「AI 生成」角标，驱动不改这个默认值，搭建者可以关。
- **图层拆分**（`layer_decomposition`）：只由搭建者在工具配置里开启，不交给对话模型，因为一次最多返回 100 张、逐张计费。
  开启后（`PER_REQUEST_UNLESS`）`size`、`background` 不再给对话模型（拆分不接受背景和像素尺寸）；`needs_prompt` 为假，
  工具 schema 里 `prompt` 不再必填（方舟只凭图就能拆，实测空提示词和不带提示词都返回 200）；`usage_note` 告诉对话模型
  每次调用要恰好一个文件 ID。没开启时驱动不发送 `layer_decomposition_options`（方舟会拒绝没有对应开关的选项）。
- **每张图的说明**：方舟随每张图返回 `size`、`z_index`、`bounding_box`、`name`、`description` 等，驱动原样放在
  `GeneratedImage.details`，工具按文件 ID 交给对话模型，并写进工具的 `images` 输出。图层是各自裁切后的独立 PNG，
  位置靠 `bounding_box`，背景为 `z_index: 0`。个人图库仅保存实际文件尺寸和通过整组校验的位置。
  [一期输出投影](../../api/db/services/image_output.py)不向聊天附件转发这些位置，也不将厂商文字明细加入个人图库。
  [作品版本和图层协议](../../docs/image-studio/PROTOCOL.md)记录后续编辑、保存和删除边界。
- **拒绝与错误**：`…SensitiveContentDetected` / `…RiskDetection` 识别为审核拒绝，沿用「不重试」的处理；
  `InvalidParameter`、`MissingParameter`、`InvalidImageURL` 识别为请求本身的错误，原话给对话模型。
  方舟每条报错都带请求 ID，对读的人没有用，交给模型和搭建者之前去掉。
- **连接校验**：用 `size: 1K` 真实出一张图（最低一档的价格）。
- **目录**：`configs/llm_factories.json` 的 VolcEngine 下只收 `doubao-seedream-5-5-261028`。

Agent 后续可考虑由对话模型自己挑生图模型（LobeHub 的 `listImageModels`）、出图过程中的局部预览图、AIGC 标识后处理和
MCP 工具返回的图片随 `tool_result` 提前送达（它们仍只在正文末尾出现；MCP 工具以文本报错时调用也记为完成）。
厂商账号欠费、鉴权失败、限流时，对话模型只读到固定的那句话，可能再试一次（实测方舟欠费时试了两次，每次 0.2 秒内失败）；
搭建者在步骤详情里能看到厂商的原话，用户看到「图片生成失败，请稍后再试」。

相关回归与真实验证：

```sh
uv run --no-sync pytest tests/unit/test_image_generation.py -q
IMAGE_GENERATION_LIVE_API_KEY=... IMAGE_GENERATION_LIVE_MODEL=gpt-image-2.6-sunburst uv run python tests/manual/image_generation_live.py
IMAGE_GENERATION_LIVE_API_KEY=... IMAGE_GENERATION_LIVE_PROVIDER=VolcEngine IMAGE_GENERATION_LIVE_MODEL=doubao-seedream-5-5-261028 uv run python tests/manual/image_generation_live.py
```

真实验证记录（2026-12-14，`gpt-image-2.6-sunburst`，`1024x1024`、`quality: low`）：连接校验 9.0 秒；
经工具生成一张 PNG，11.4 秒、842 token；按文件 ID 改图（风筝改成绿色，其余不变）16.2 秒、1874 token；
两张都经图片读取服务读回。文件存储用的是内存替身，没有经过对象存储和数据库。

浏览器端到端记录（2026-12-15，本机后端与 Web 开发服务器、本地 PostgreSQL 和对象存储）：在模型管理里给已有的 OpenAI 连接
添加 `gpt-image-2.6-sunburst`（类型选「图像生成」）；新建 Agent，挂上图像生成工具并在表单里选模型、填 `1024x1024` 与 `low`；
对话里 gpt-5.4 调用工具生成一张图（工具 9–14 秒），回答下方显示图片，点击可放大；同一会话里要求改色，模型把上一张图的文件 ID
填进 `image_ids`，工具返回「edited」并显示改后的图。没有在浏览器里跑的：带附件的改图、MCP 工具返回的图片、连接校验按钮。

参数与目录的浏览器记录（2026-12-15，同一环境）：工具表单按模型条目下发的声明渲染出七个参数，并标明哪些留空时由对话模型决定；
把尺寸清空、质量保持 `low` 后，发给 gpt-5.4 的工具 schema 多出 `size` 与 `background`（没有 `quality`），
要求「横版」时它选了尺寸，得到 1536×1024 的图（工具 16.3 秒）；给已有连接添加模型时，名称框提示目录里尚未登记的四个生图模型，
选 `gpt-image-2.6-flare` 后类型自动为「图像生成」，登记后工具的模型下拉里有两个模型。

等待进度的浏览器记录（2026-12-15，同一环境，测试 Agent 的张数固定为 2、质量 `low`，尺寸留给对话模型）：在已有会话里要求
「横版的雪山日出」，流里依次是三个节点的 `node_started`、`tool_call`（`expected_output` 为 2 张 `1536x1024`）、
两行 `: keep-alive`、`tool_result`（`completed`，37.2 秒，带两个文件）、逐字正文；页面上步骤数一开始就是 3，
折叠的步骤面板和顶部进度条显示「正在生成图片」并逐秒计时，下方按 3:2 留出两个占位框，20 秒后出现等待提示，
图片在正文之前显示，结束后工具行为「已生成图片 37.2s」，图片只在正文里出现一次；日志页的智能体步骤下有工具行和调用参数。
没有在浏览器里跑的：审核拒绝的提示（只有单测，用的是日志里记到的真实错误体）、发布与分享路径上隐去参数、
MCP 与其他工具的行、子 Agent 的工具调用。

补验的浏览器记录（2026-12-15，同一环境；另建测试 Agent，张数 1、质量 `low`、`moderation: low`，尺寸留给对话模型）：

- **带附件改图**：在试运行页上传一张「红圆加蓝条」的 PNG，要求把圆改成绿色；模型把附件的文件 ID 填进 `image_ids`，
  工具 12.8 秒返回「edited」，圆变绿、其余不变。同样的配置此前在改图时报
  `AsyncImages.edit() got an unexpected keyword argument 'moderation'`（驱动把只对生成有效的参数发给了改图接口），
  已修复，由 `test_every_declared_parameter_may_be_set_whether_the_call_generates_or_edits` 覆盖。
- **发布版本**：发布后以「发布运行」对话，首轮和后续轮次（请求不带 `release`）的 `tool_call` 都没有 `args`，
  `node_started` 没有 `thoughts`；同样形态的请求发到草稿会话时两者都有。页面步骤里只有工具名、状态和耗时。
- **审核拒绝**：图片上游换成本机替身，按当天记到的真实错误体返回 `moderation_blocked`；对话模型、工具和页面是真的。
  工具行显示「图片未通过内容审核」，回答下方一句「图片未通过服务商的内容审核，请调整描述后再试」，
  gpt-5.4 向用户说明被拒并给出改写建议，替身只收到一次请求，没有重试。
- **连接校验**：只含生图模型的连接（同一个替身），创建时和点「测试连接」时各发一次 `A plain blue square`
  （`1024x1024`、`low`），页面显示「已通过 … 验证连接」。连接上有多个模型时，「测试连接」只探测登记顺序里第一个启用的模型。
- **仍没有在浏览器里跑的**：分享链接页（本地没有带 beta 值的系统 API 令牌）、MCP 工具返回的图片
  （`mcp_outbound` 不放行回环地址和未授权的内网地址，本地也没有已登记的 MCP 服务）、子 Agent 的工具调用。

四项小修的浏览器记录（2026-12-15，同一环境；两个临时测试 Agent，测完已删除）：

- **工具报错**：图像工具的尺寸填成服务商会拒绝的 `1x1`。gpt-5.4 两次调用都只读到
  `An error occurred while running the tool.`，回答是「这次图片生成工具调用失败了」，没有异常文本；
  搭建者展开步骤能看到 `BadRequestError: … Invalid size '1x1' …`，服务端日志有完整堆栈。
- **模型不支持工具**：对话模型选 `gpt-6.2-astra`、挂着图像工具。画布节点有警告标记，表单在模型下方给出说明，
  运行后步骤摘要显示「未使用工具」，步骤里是「gpt-6.2-astra 未启用工具调用，这一步没有使用工具」；换成 gpt-5.4 的 Agent 没有标记。
  （当时目录未给 gpt-6.2-astra 声明工具；2026-12-18 起新登记的 6.2 / 6.3 带工具能力，复现请改用 `gpt-6.1-sol`。）
- **随会话删除**：真实出一张图（`1024x1024`、`low`），回答的 `generated_files` 记下了这张图（1.42 MB）；
  删除 Agent 后图片地址由 200 变为 404，库里该 Agent、它的两个会话和执行来源记录都读不到了，另一个 Agent 的会话没有变化。
- **价格列**：模型提供商和模型网关两处列表里，`gpt-image-2.6` 两个型号显示「$5.00 / $30.00」，
  悬浮是文本输入 $5.00、图像输入 $8.00、图像输出 $30.00；对话模型的显示不变。

火山方舟 Seedream 5.5 的真实验证记录（2026-12-16，`doubao-seedream-5-5-261028`，默认地址，`tests/manual/image_generation_live.py`，
文件存储用内存替身）：连接校验 7.0 秒；经工具生成一张 `1K` 的 PNG 12.0 秒、4096 token；按文件 ID 改图 7.5 秒；
工具交给对话模型的参数是 `background`、`size`；故意传方舟不接受的尺寸，模型读到的是
`The image provider did not accept the request: … image area must be at least 921600 pixels.`；透明背景得到带透明像素的 RGBA PNG（11.8 秒）；
配置成图层拆分的工具不给对话模型任何参数，拆出底图加一个图层（`z_index` 0、1，10.8 秒）。此前另用原始请求逐项试过各参数的取值和边界
（档位、像素上下限、宽高比、1 到 10 张参考图、透明与格式的组合、图层拆分的各种组合、不带提示词的拆分），都是真实请求。
没有实测的：真实的审核拒绝和限流错误体（识别规则按方舟文档的错误码写，只有单测）。

火山方舟的浏览器记录（2026-12-16，本机后端与 Web 开发服务器）：

- **真实方舟上看到的**：在模型管理里新建 VolcEngine 连接并登记 `doubao-seedream-5-5-261028`（类型「图像生成」）；
  工具表单按声明渲染出 9 个参数，「水印」「图层拆分」是三态下拉，两组选项各自成组，尺寸的说明是方舟的档位和像素范围；
  打开图层拆分后，尺寸和背景下方的提示由「留空时由对话模型按每次请求决定」变为「留空时使用模型的默认值」；
  模型列表的价格列显示「$0.0186 – $0.0329 / 张」。
- **账号欠费**：第一次在对话里出图时方舟返回 403 `AccountOverdueError`（账号欠费），此后真实方舟的调用全部被拒。
  这次失败本身按预期呈现：对话模型只读到固定的那句话，又试了一次，页面两次显示「图片生成失败，请稍后再试」，
  模型向用户说明没有生成成功；模型管理里的「测试连接」只显示通用的失败提示，原因在服务端日志里。
- **替身上游**（本机服务按当天记到的真实应答原样回放，等 7 秒；对话模型 gpt-5.4、工具、存储和页面是真的，
  回放的图不随提示词变）：要「横版 16:9 的海边日落」时对话模型填了 `size: 2816x1584`、`background: opaque`，
  页面按 16:9 留占位框并逐秒计时，图片先于正文显示；要透明贴纸时填 `1024x1024`、`transparent`，显示透明 PNG；
  要求改上一张图时，请求里带着那张图的 data URL；工具配置成图层拆分、上传一张图后，请求只有 `layer_decomposition: true`、
  选项和一张图，没有尺寸和背景，页面显示三张图，模型按每张图的说明向用户列出了三个图层。
  这四个场景当天没有在真实方舟上经浏览器跑通，次日补跑，见下一条。
- **真实方舟上的四个对话场景**（2026-12-17，账号恢复后；同一个测试 Agent，对话模型 gpt-5.4，水印关闭，尺寸和背景留给对话模型）：
  - 要「横版的海边日落」：`tool_call` 的参数是 `size: 2816x1584`、`background: opaque`，`expected_output` 带同样的尺寸，
    流里有 `: keep-alive`，工具 22.9 秒返回一张 2816×1584 的 PNG（5.8 MB）；页面按这个比例留占位框并逐秒计时，图片先于正文显示。
  - 要「透明背景的正方形柯基贴纸」：得到 2048×2048 的 PNG，页面上读到的图缩到 64×64 后有 56% 的像素完全透明。
  - 要求给上一张贴纸加一顶圣诞帽：参数里的 `image_ids` 是上一张图的文件 ID，另有 `size: 2048x2048`、`background: transparent`，
    工具 17.9 秒返回同一只柯基戴着帽子的透明 PNG。
  - 工具配置成图层拆分、新建会话并上传「红圆加蓝条」的 PNG：`tool_call` 只有 `image_ids` 和 `prompt`，工具 16.0 秒返回三张 PNG
    （不透明的底图 1024×1024、红圆 1024×1024、蓝条 1863×563，后两张带透明像素；图层的像素尺寸可以和底图不同），
    模型向用户列出背景、红圆、蓝条三层。拆分的张数事先不知道，`expected_output` 报的是 1 张，页面先留一个占位框。
  - 四个回答的 `generated_files` 都记下了各自生成的图。
- 一个会话沿用它建立时的画布配置：改了工具配置后要新建会话才生效，继续旧会话仍按旧配置调用（原有行为）。

## Qwen 文本 rerank

`RerankModel["Tongyi-Qianwen"]` 由注册器扫描 [`rerank.py`](./rerank.py) 构造，
租户模型服务与模型验证入口均使用该工厂；`rerank_model/qwen_rerank.py` 的拆分副本
没有接入当前注册或生产调用链。排查时以注册类为准。

模型名以 `qwen3-rerank` 开头时，调用 `dashscope.TextReRank.call` 省略
`return_documents`；其他模型传 `False`。SDK 1.25.11 对省略参数不会生成对应请求字段。
这与[官方参数表](https://www.alibabacloud.com/help/zh/model-studio/text-rerank-api)
列出的支持范围一致：`return_documents` 支持 `gte-rerank-v2`、`qwen3-vl-rerank`，
后者的多模态接口不属于当前文本接口的验收范围。

构造器保留 `key`、`model_name`、`base_url` 与扩展关键字的兼容入口；Qwen 原生 SDK
沿用自己的端点配置。显式模型名原样传递，省略、`None` 和空字符串默认使用 `gte-rerank-v2`。
成功响应按结果 `index` 写回与输入等长的浮点数组，合法零分保持零；缺失、重复、越界
索引和缺失、非有限分数均报错，返回值仍为
`(scores, used_tokens)`，供 `LLMBundle.similarity` 与检索混合排序消费。

每次 SDK 请求使用 30 秒 `request_timeout`；失败响应优先读取 `text`、`message`、`code`，
没有 `text` 时仍保留供应商错误。空查询或空文档不发请求，返回等长零数组与零 token。
受控回归覆盖注册类、真实 SDK 参数构造及响应转换、乱序/零分映射、token 返回和错误传播，
没有证明真实云端或当前默认模型可用性。

```sh
uv run --no-sync pytest tests/unit/test_qwen_rerank_contract.py -q
```

## Mistral 视觉与 PDF

图像描述选择 Mistral 的视觉模型。扫描文档使用独立的 Mistral OCR 实例和 `mistral-ocr-latest`。旧实例中的同名图像模型不会自动改绑或转移密钥。连接验证调用该实例的 `GET /models`，不会上传测试文档。

环境导入要求 `MISTRAL_OCR_API_KEY` 非空。可用 `MISTRAL_OCR_BASE_URL` 指定服务地址，用 `MISTRAL_OCR_TABLE_FORMAT` 选择 `html` 或 `markdown`，以 `MISTRAL_OCR_KEEP_HEADER_FOOTER=1` 保留页眉页脚。租户已有的有效 OCR 注册优先于环境导入。文档内容只发往选定的解析实例，超过 20 MiB 的 PDF 上传后用临时链接解析，随后请求清理。

## Bedrock 图像描述

`CvModel["Bedrock"]` 注册 [`cv.py`](./cv.py) 的 `BedrockCV`，供租户模型服务、
`LLMBundle.describe_with_prompt` 和文档解析调用。通过 LiteLLM 的 `bedrock/` 模型前缀
传递图像消息，返回描述和实际 token 用量；空描述或供应商失败报错。

凭据沿用添加模型接口保存的 JSON 对象及 `is_tools` 信封。`access_key_secret` 使用
`bedrock_ak` / `bedrock_sk`；`iam_role` 用 `aws_role_arn` 调用 STS；Web 的 `assume_role`
选项使用 AWS 默认凭据链。`bedrock_region` 缺省或为空时为 `us-east-1`。
STS 凭据按调用获取并关闭客户端，避免持有过期 session token。

## Bedrock 重排

选择 Bedrock 的重排类型，手工填写所在区域可用的基础模型 ID，例如 `amazon.rerank-v1:0`。
认证方式和区域沿用图像描述的配置。重排要求显式填写认证模式，调用 `bedrock-agent-runtime` 的 `rerank`。
连接验证使用一条短查询和一条短文档，保存后由租户实例创建同一适配器。

每次最多 1,000 条文档，按分页令牌读取完整结果，并按每批的原始序号还原顺序。
查询和单条文档最多 32,000 个字符，文档另有本地 token 上限，Cohere 为 2,048，其余为 8,192。
用量按送出的查询和文档在本地估算。缺少、重复或越界的序号以及无效分数都会令请求失败。
空查询和空文档列表不发请求。

## 模型服务的出站连接

`common.model_http` 按注册服务商选择连接规则。托管模型与通用 OpenAI 兼容
服务仅访问通过校验的公网地址。HTTP 请求保留原始主机名和 TLS 证书校验名，
连接已校验的地址，禁用环境代理和自动重定向。发现和推理使用同一服务商身份。
自托管服务请选用对应的驱动，例如 VLLM、Ollama、Xinference、LocalAI 或
HuggingFace 的 TGI / TEI 根地址。HuggingFace 的 `/v1` 路由沿用公网检查。

Docling、OpenDataLoader、MinerU、PaddleOCR、Mistral OCR 与 SoMark
仅对匹配其服务端部署配置的端点允许访问私有地址。腾讯云文档解析返回的
结果链接由独立客户端下载，不携带请求识别任务时的认证信息。PaddleOCR
跨域结果仅允许已校验的 HTTPS 地址，逐次检查跳转目的地。

## HTTP 超时与重排错误

活动模型模块中的直接 HTTP 调用均有有界超时：embedding / rerank 通常 30 秒，
视觉与音频 60 秒；智谱 embedding 保留原有 120 秒。TTS 流结束、报错或消费者关闭
生成器后关闭响应。超时仍由既有异常或显式 `**ERROR**` 合同向调用方报告。

HTTP 重排先检查状态码，再严格校验与输入一一对应的索引及有限数值分数；供应商错误
和不完整结果不作为零分成功。Cohere 在 SDK 转换前校验原始响应，防止布尔值或数字字符串
被 SDK 自动转换成合法索引、分数。HuggingFace 支持带/不带协议、路径前缀和完整 `/rerank`
端点，8 条一批并按各批局部索引还原输入顺序；后批失败立即终止。
Jina 子类使用各自配置的端点；302.AI 实现同样的重排返回合同。

```sh
uv run --no-sync pytest tests/unit/test_bedrock_cv.py tests/unit/test_llm_http_timeouts.py tests/unit/test_rerank_robustness.py -q
make integration TESTS=tests/integration/test_llm_tool_capability.py::test_saved_bedrock_and_huggingface_models_use_registered_consumers
```

## 会话语音缓存

Canvas 和 dialog 的 TTS 入口清理文本后共用 Redis 音频缓存。键对租户、已保存的模型、
供应商、端点、凭据及声音配置和文本分别取哈希，不包含明文凭据或正文；用量、状态和时间戳
不参与身份。命中直接复用完整音频，不再次调用供应商或增加用量。并发未命中可各自合成。

对话和 Canvas 边生成边朗读，合成在工作线程里进行（`core/utils/answer_speech.py`），不占事件循环，也不带请求的
数据库会话。只读正文，不读模型的思考过程。一般模型按收到的小段逐段合成；`reads_whole_text` 的模型每次调用都要
新开一个会话，所以攒成整句再给它，没有句末标点的尾巴随最后一个事件返回。听者离开时请求被取消，合成在下一段声音到达时
停下并关闭会话，请求等它关完才结束；供应商一直不出声时，最多等到驱动自己的超时（会话模型是 60 秒）。
文字不等声音：文字立即发出，合成在旁边按顺序逐段进行，声音用单独的事件跟上，收尾事件等剩下的声音发完再发。
请求带 `audio_output: "none"` 时不合成；放不下声音的入口（OpenAI 兼容、Channel、Webhook、非流式 Agent）从不合成。

`RAGFLOW_TTS_CACHE_TTL_SECONDS` 默认七天；非正值禁用读写，无效整数回退默认值。
Redis 失败按原路径合成，损坏缓存、空音频、非法音频块及中途失败不会写缓存。
独立 `/chat/audio/speech` 路由仍直接执行其语音合同。真实 Redis 与 SQL 计量读回见
`tests/integration/test_tts_cache.py`；受控供应商结果不代表真实模型音质或供应商可用性。

## 模型发现

Jina 通过 `/v1/models` 读取公开目录，通义千问通过所选区域的 `/compatible-mode/v1/models` 读取账号可用的模型。
两者按响应的 `data[].id` 登记，保留命名空间和原有版本后缀。目录中的展示名称和所有者不参与组装模型 ID。
已知 ID 使用内置能力和上下文上限，未识别的模型可以在添加前修改声明。

自建 Hugging Face TEI / TGI 时，在模型提供商中输入服务根地址，可以保留反向代理前缀。
“查找模型”只读取该服务的 `GET /info`，不会执行推理。TEI 的 embedding 和 reranker
分别对应嵌入、重排，TGI 对应聊天。未启用鉴权的目录可留空密钥，实际验证和保存按连接要求填写。
使用密钥时请用 HTTPS 或本机回环地址。切换服务地址需重新填写密钥。
测试所选模型会访问对应的 `/embed`、`/rerank` 或 `/v1/chat/completions`。
内置 `Builtin` TEI 的文档和查询向量请求均匿名发送，不继承默认嵌入模型的密钥。需要鉴权时，请单独登记 Hugging Face 实例并配置该实例的密钥。
Go 的托管路由及原有 `/v1` 代理继续使用 OpenAI 兼容的 `/models`，无需切换到自建发现。

FunASR 是自建的 OpenAI 兼容语音服务，默认地址为 `http://localhost:8000/v1`，部署在容器中时需填写后端可达的地址。
13 个预设仅供选择。发现返回的部署名均按 `speech2text` 处理，空列表表示当前服务没有可用的模型。
未配置密钥时，发现和转写都不发送 `Authorization` 请求头。已填密钥时使用 Bearer 认证。
录音通过 `audio/transcriptions` 上传。转写适配器支持通过 `params` 传入字符串、布尔和数值选项，不能覆盖模型、文件或凭据。
RAGcon 默认使用 `https://connect.ragcon.com/v1`，从远端获取候选，按名称推断对话、视觉、嵌入、重排、转写或合成能力。
两者都会在实际转写时使用保存的连接地址。

通义千问的 `fun-asr-flash-*` 使用所选区域的原生多模态接口，支持带扩展名的音频 URL、文件和音频数据 URI。
本地内容按 Base64 编码后最多 10 MiB。流式结果按累计文本处理，最终事件只取最后一次有效文本。
其他通义转写模型继续经 DashScope SDK 调用。

### 已有连接的模型刷新

在模型厂商页展开已配置厂商后，Web 按连接读取内置候选与已注册模型，显示可添加数量。
点「管理模型」可按能力和名称筛选，查看新增、已注册、声明变化和目录外模型。
后两类仅供核对。点「刷新模型」时，支持远程发现的启用连接会同时查询厂商；也可单独检查内置目录。

以下接口都以 `/api/v1/providers/{provider_name}/instances/{instance_id}` 为前缀，只接受本人连接的 ID。

- `GET /model-catalog` 只读连接所在区域的内置列表，返回候选、版本和是否支持远程发现。
- `POST /model-catalog` 使用空对象，服务端用已保存的地址和凭据获取厂商声明。合并时同名保留内置声明，
  以免厂商只返回 ID 时用推断值替换能力或上下文长度。远程失败返回 502，页面可切回内置列表。
- `POST /model-imports` 接受上次预览的 `version`、`remote` 和 `models`。每个声明包含不可修改的 `model_name`、
  `model_types`、`max_tokens` 和 `is_tools`，名称必须在本次目录中且不得重复。
  编辑未勾选的候选只会产生本地草稿，勾选后确认添加才会提交。切换连接或来源时清除草稿。
  服务端按相同来源重新读取，远程模式会再次请求厂商。连接或目录变化返回 409，需刷新后重新确认。
  同一事务只新增缺少的模型，返回 `added` 与 `skipped`。已停用的同名模型也跳过，保留原 ID、参数和默认引用。

发现与导入均不发起推理。新增模型默认启用，验证状态为未知，可单独测试连接。
如果[模型网关](../../docs/model-gateway/README.md)默认开放新增模型，请在确认添加前检查开放范围。

### 新建连接的模型发现

`POST /api/v1/providers/{provider_name}/models/discovery` 接受 body 中的
`api_key`、`base_url`、`region`，query 只接受 `page` / `page_size`。
响应使用现有分页信封，返回模型名称、能力、上下文、工具/思考 features、展示名与
static/remote 来源。结果是候选，没有已注册模型的 ID 或启用状态；响应不缓存。

Ollama 使用 `/api/tags` 和 `/api/show`，最多发现 100 个模型，最多并发 4 个请求，
单响应最多 1 MiB、请求超时 10 秒、整体超时 30 秒。凭据仅发送至 literal loopback IP；
远程地址可无凭据发现。禁止用户信息、query、重定向和环境代理携带凭据。
任何远程失败、坏响应或超出限制都明确失败，不以空列表或旧静态目录掩盖。

Fish Audio 固定官方 HTTPS origin，以 `self=true` 读取当前 workspace 自有声音并完成
最多 100 项的分页；稳定 `_id` 用于调用，title 只用于展示。原始 token 和明确的结构化
token 字段均可用；已配置的声音引用与所选 ID 冲突时拒绝。其他 origin 不接收 Fish 凭据。
MinerU 的生产协议为 `/file_parse`，发现接口只提供 OCR 声明候选，后续仍验证真实 PDF 解析。
VolcEngine 的目录发现由 `model_meta.VolcEngine` 处理。

选择多个远程模型时，使用 `ConnectionCandidate.custom_models`（最多 100 项），
将 `model_ids: []` 明确设置为空静态选择。展示元数据不作为注册字段提交。
保留现有单项 `custom_model` 合同，两个自定义选择字段不能同时使用。
connection 对代表模型只读验证，instances 创建时服务端重新验证并在一个事务内保存
实例及全部模型。验证或任一模型持久化失败时整笔回滚，成功读回后才获得模型 ID。
