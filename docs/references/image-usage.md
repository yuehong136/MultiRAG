# 平台生图用量

首次配置模型或想找回作品，请看[生图与改图指南](image-generation.md)。

在「设置 → 模型提供商」点击「生图用量」，查看今天、近 7 天或近 30 天内的平台调用。时间按请求开始时刻归入 UTC 自然日，包含今天。
例如一次拆图层请求返回 4 层，计为 1 次请求、1 次成功、4 张图。参考图和蒙版不增加出图张数。

## 谁能看

- 「我的用量」只含当前登录主体在当前租户的调用。匿名分享的运行不归到文件所有者名下。
- 有效的租户所有者或管理员可切换「租户汇总」，包括该租户的匿名运行。界面不列出其他操作者的身份。
- 现有 Web 登录选择个人所有者租户。不能凭请求参数选择其他用户或租户。SDK API Token 无权读取。

## 如何看费用

金额来自上游调用完成时的估算，单位为美元。优先使用该租户在模型网关设置的登记模型单价。
没有自定价格时，下列三个原生模型使用[平台和网关共用的计价规则](../../common/image_pricing.py)，其他模型使用平台进程的 LiteLLM 价格表。
按张计价时考虑参考图和返回尺寸，未报告尺寸按厂商价格表的默认档估算。按 token 计价时区分文字和图像 token。
只报告总 token、缺少必要计量或无价格时，对应金额未知。按张计价不依赖 token。界面单列未知次数，费用合计只包含已知部分。
改价不会重算已有记录。对账以厂商账单为准。

### 原生厂商的计价依据

以下为 2026-12-17 核对的标准公开价，不含折扣或免费额度。生图和改图采用同一规则。

| 模型 | 计量依据 |
|---|---|
| `gemini-nano-banana-3` | [Google 标准价](https://ai.google.dev/gemini-api/docs/pricing#gemini-nano-banana-3)按每百万 token 计算。输入 1.50 美元，文字和推理输出 7.50 美元，图像输出 30 美元。驱动已将推理计入总输出，只在细分时计算一次。缺少图像输出细分或合计不一致时费用未知。 |
| `flux-3.1-image` | 只使用 [BFL 完成查询](https://docs.bfl.ai/api-reference/utility/get-result)返回的结算 `cost`，按[每 credit 0.01 美元](https://docs.bfl.ai/quick_start/pricing)折算。提交预估、轮询和重新下载不重复记费。有结算金额时记录来源 `bfl_credits` 和原始 credit 数。 |
| `wan2.7-image-pro` | 新加坡国际端点按[阿里云国际站公开报价](https://www.alibabacloud.com/help/en/model-studio/wan2-7-image-pro)估算，每张输出 0.075 美元。识别 `dashscope-intl.aliyuncs.com` 和业务空间的 `*.ap-southeast-1.maas.aliyuncs.com`。使用实际成功张数，优先采信 `image_count`。[国内账户以人民币计价](https://help.aliyun.com/zh/model-studio/wan2-7-image-pro)，北京站或无法判断地区的代理不估美元。新加坡的人民币账户也请以实际账单为准。 |

自定价格按 token 计费。如上游只报告张数或 credits，自定价格缺少计算依据时费用未知。费用未知会影响图像美元预算的准确性。

这里统计 [LLMBundle](../../api/db/services/llm_service.py) 直接调用生图驱动的尝试，包括拒绝、失败和取消。
成功表示驱动已返回图像，或 FLUX 后台任务已在厂商侧完成结算。即使之后下载、存图或消息投递失败，也要保留可能发生的费用。
单独的供应商连接验证、直接调用驱动的冒烟任务、外部 MCP 返回的图片、网关外部请求不计入。
若平台模型连接又指向本机网关，两处都可能记录同一次调用，请勿将这两份报告相加。

## 接口与运维

`GET /api/v1/image-usage?days=7&scope=mine`。可选 `days` 为 1、7、30，`scope` 为 `mine` 或 `tenant`。
响应的 `data.totals` 包含请求数、成功数、出图张数、已知美元金额及费用未知次数。
`items` 按厂商、模型名、Agent、来源及操作分组，按已知费用降序最多列出 100 组。总计涵盖全部 `groups`。
没有已知价格的分组返回 `cost_usd: null`。

数据库迁移 [c8e79f41b650](../../configs/alembic/versions/c8e79f41b650_platform_image_usage.py) 为存量部署增加独立表。
从部署生效时开始记录，无法从历史累计 token 还原费用。当前不自动清理历史用量行，删除模型或会话也不会删除计量。
[记录服务](../../api/db/services/image_usage_service.py) 只保存归因标识、操作、时间、状态、用量和金额，不保存上传内容、提示词或任意上游原文。
同一尝试 ID 重写只记一次。计量写入独立提交，失败时记录 `Image usage write failed` 与尝试 ID，调用结果仍按上游返回，
避免用户因统计故障再次付费。进程意外退出或数据库写入失败可能造成缺失。

回归见[单测](../../tests/unit/test_image_usage.py)、[原生模型计价测试](../../tests/unit/test_native_image_pricing.py)与[隔离库测试](../../tests/integration/test_image_usage.py)。
