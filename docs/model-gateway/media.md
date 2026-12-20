# 网关图片与视频接入

在控制台「模型」找到可调用的模型，复制调用名，给测试 Key 仅授权所需模型。请按实际实例设置环境变量 `GATEWAY_URL` 和 `GATEWAY_API_KEY`。下文的 `GATEWAY_URL` 指数据面根地址，不含 `/v1`。示例中的 `IMAGE_MODEL` 和 `VIDEO_MODEL` 均用控制台显示的调用名，允许填别名。**运行生成或编辑示例会向上游发出真实请求，可能产生费用。**

```bash
curl --fail-with-body "$GATEWAY_URL/v1/models" \
  -H "Authorization: Bearer $GATEWAY_API_KEY"
```

查看 `data[].architecture.output_modalities`，图片和视频分别包含 `image` 和 `video`。模型管理的 `supports_vision` 表示聊天读图。网关在模型列表、密钥授权和每次提交时都按登记的能力筛选。

## 图片调用

| 提供方 | 支持型号或系列 | 文生图 | 参考图及选区 |
|---|---|---|---|
| OpenAI | 已登记的 GPT Image 模型 | 透传生成请求，按上游能力支持流式 | `images/edits` 透传 multipart，包括 PNG 蒙版 |
| VolcEngine | 已登记的 Seedream 模型 | 透传方舟生成请求 | 在生成请求 JSON 的 `image` 中传参考图。可用参数取决于型号 |
| Tongyi-Qianwen | `wan2.7-image-pro` | 原生适配，单次 1–4 张 | `images/edits` 最多 9 张参考图，不支持蒙版 |
| Gemini | `gemini-nano-banana-3` | 原生适配，单张 | `images/edits` 最多 14 张参考图，支持选区 |
| Kling | `kling-image-4.0` | 原生适配，单次 1–9 张，网关在请求内轮询 | `images/edits` 最多 10 张 PNG 或 JPEG 参考图，不支持蒙版 |
| BFL | `flux-3.1-image` | 原生适配，单张，网关在请求内轮询 | `images/edits` 最多 10 张参考图，有选区时最多 9 张 |

### 原生图片适配

原生适配器只接受登记的具体型号。下面的 Python 例子使用标准库保存返回的实际图片格式。省略 `size` 时用提供方默认设置。可以从网关概览复制当前模型的 cURL、Python 或 Node.js 示例。

```python
import base64
import json
import os
import urllib.request
from pathlib import Path

root = os.environ["GATEWAY_URL"].rstrip("/")
headers = {
    "Authorization": "Bearer " + os.environ["GATEWAY_API_KEY"],
    "Content-Type": "application/json",
}
payload = {"model": os.environ["IMAGE_MODEL"], "prompt": "山谷清晨的水彩画", "size": "1024x1024", "n": 1}
req = urllib.request.Request(root + "/v1/images/generations", json.dumps(payload).encode(), headers)
with urllib.request.urlopen(req, timeout=900) as response:
    result = json.load(response)
for i, item in enumerate(result["data"], 1):
    data = base64.b64decode(item["b64_json"], validate=True)
    ext = "png" if data.startswith(b"\x89PNG") else "jpg" if data.startswith(b"\xff\xd8") else "webp"
    Path(f"image-{i}.{ext}").write_bytes(data)
```

改图时把参考图作为文件上传。可重复传 `image[]`，服务按传入顺序处理。不要在文本字段填远程地址。 以下 Bash 命令通过标准输入传入 UTF-8 提示词，能保留中文和特殊字符。

```bash
printf '%s' '保留构图，把天空改成晚霞' |
  curl --fail-with-body "$GATEWAY_URL/v1/images/edits" \
    -H "Authorization: Bearer $GATEWAY_API_KEY" \
    --form-string "model=$IMAGE_MODEL" -F 'prompt=<-' \
    -F 'image=@input.png' -o edit.json
```

用 Gemini 或 FLUX 局部编辑时添加 `-F 'mask=@mask.png'`。PNG 的透明区域是要改的部分。蒙版须小于 4,000,000 字节，与第一张图按 EXIF 方向显示后的尺寸相同。服务分别转换为二值和灰度选区。模型可能修改边缘以外的区域。

- 可灵使用 `resolution`（`2k`、`4k`、`8k`）、`aspect_ratio` 和 `n`，默认生成一张 2K 图片。参考图限制见[生图指南](../references/image-generation.md)。收到 `insufficient_quota` 时，先检查可灵开发者平台的资源包和余额。
- 万相接受 `size=1K`、`2K`、纯文生图的 `4K`，或 `1280*720`。网关也接受 `1280x720` 写法。
- Gemini 可传 `image_size` 和 `aspect_ratio`。使用 `size` 时按长边 1024、2048、4096 或 8192 和支持的比例映射为预设，实际像素尺寸以上游返回为准。[Google 提醒实际出图数可能与要求不同](https://aistudio.google.com/docs/image-generation#limitations)。网关只交付首张图。若厂商返回多张，`usage.generated_images` 和计费仍保留上游实际产出，IPM 仅限制准入和交付，无法承诺厂商费用上限。
- FLUX 选择 `resolution` 和 `aspect_ratio`，或同时指定 `width` 和 `height`。像素形式的 `size` 会转换为宽高。两套参数不能混用。
- 适配请求按[参数表](../../common/image_providers/contract.py)校验，未知参数会被拒绝。只返回非流式 `b64_json`。上游已接受后即使下载超时也不会切换部署重买。网关不替调用方保存图像，网络超时后先查调用记录和厂商用量。
- 价格来源与[平台用量](../references/image-usage.md)共用。FLUX 按最终 credits 入账，下载失败仍可能产生费用。未能确定币种、价格或用量时金额保留未知。按 Key 的 IPM 和日预算见[图像限额](README.md#图像限额)。

## 视频任务

支持可灵 `kling-4.5-preview`、`kling-4.0`、`kling-4.0-flash`，方舟 `doubao-seedance-2-5-260628`、`doubao-seedance-2-5-flash-261115` 和 Google Cloud `gemini-omni-1.2-flash`。请先核对[模型配置、保留期和取消限制](../references/video-generation.md)。协议使用当前网关的任务状态和字段，未声明与已停用的旧视频 SDK 完全兼容。

| 请求 | 行为 |
|---|---|
| `POST /v1/videos` | 提交一次，返回 202、任务对象和 `Location`。202 只表示已有本地任务，请检查 `status` |
| `GET /v1/videos?limit=20&after=...` | 仅当前 Key 的任务，按最新创建时间倒序。下一页传上次的 `last_id`，每页 1–50 条 |
| `GET /v1/videos/{id}` | 读取当前状态，无需代替后台进程轮询厂商 |
| `POST /v1/videos/{id}/cancel` | 尝试取消尚未结束的任务。方舟只尝试取消仍在排队的任务。请检查返回状态 |
| `GET` 或 `HEAD /v1/videos/{id}/content` | 成功后读取 MP4，可用单段 `Range`。文件未就绪返回 409，非法范围返回 416 |
| `DELETE /v1/videos/{id}` | 隐藏本地已结束任务并清理文件。存储故障可能延迟物理删除，后台约每 4 分钟重试。保留账目与防重记录，无法撤销厂商扣费或删除厂商留存 |

每个新任务生成一个独立的 `Idempotency-Key`。取值为 8–96 位 ASCII 字母、数字、下划线或短横线。**发送前保存这个值**。提交响应丢失时，以同一把网关 Key、相同请求体和原编号重试。省略时服务器每次生成新编号，可能重复收费。不同参数复用编号或已删除任务重用编号会返回 409。

```bash
# 每个新任务只执行一次。若重试已有任务，沿用上次保存的 VIDEO_REQUEST_ID。
export VIDEO_REQUEST_ID="$(python -c 'import uuid;print(uuid.uuid4().hex)')"
printf '%s\n' "$VIDEO_REQUEST_ID"
printf '%s' '镜头缓慢向前移动，清晨的薄雾在山谷间散开' |
  curl --fail-with-body "$GATEWAY_URL/v1/videos" \
    -H "Authorization: Bearer $GATEWAY_API_KEY" \
    -H "Idempotency-Key: $VIDEO_REQUEST_ID" \
    --form-string "model=$VIDEO_MODEL" -F 'prompt=<-' \
    -F 'seconds=5' -F 'size=1280x720' -F 'input_reference=@frame.png' \
    -o video-job.json
```

去掉首帧文件即可文生视频。JSON 请求支持相同字段，`input_reference` 只接受本地 PNG、JPEG 或 WebP 的 base64 data URI。时长可选 5 或 10 秒，默认 5 秒横屏。`kling-4.5-preview` 支持 `854x480`（默认）、`480x854`、`1920x1080`、`1080x1920`，不支持 720p。其他模型可选 `1280x720` 或 `720x1280`。`kling-4.0` 还可传 `1920x1080`、`1080x1920`、`3840x2160`、`2160x3840`。可灵有首帧时按首帧比例生成，`size` 只决定清晰度。可灵任务提交后不可取消。首帧最大 10 MiB、总像素不超过 4096²，转码结果也须满足大小限制。单个 MP4 上限 128 MiB。

```bash
id="$(python -c 'import json; print(json.load(open("video-job.json"))["id"])')"
status="$(curl --fail-with-body "$GATEWAY_URL/v1/videos/$id" \
  -H "Authorization: Bearer $GATEWAY_API_KEY" |
  python -c 'import json,sys; print(json.load(sys.stdin)["status"])')"
printf 'status=%s\n' "$status"
if [ "$status" = succeeded ]; then
  curl --fail "$GATEWAY_URL/v1/videos/$id/content" \
    -H "Authorization: Bearer $GATEWAY_API_KEY" -o output.mp4
fi
```

- `submitting`、`queued`、`running` 表示仍在处理。`copying`、`copy_failed` 表示生成完成，后台正在保存或准备重试转存。此时请继续用原 ID 查询。
- `succeeded` 可下载。`cancelled`、`expired` 和 `failed` 已结束。`unknown` 表示无法确认上游是否接受，请核对厂商账单。服务不会重发结果不明的付费请求。
- 自提交起满 24 小时仍在排队、生成或查询和转存失败的任务会在后台处理时过期并释放名额。过期不表示厂商已取消或免单。
- 一个 Key 最多同时保留 3 个活动视频任务，更低的 Key 并发设置和模型并发限制同样生效。网关从数据库领取到期任务，重新读取已登记的凭据。处理期间须保持原连接有效。
- 调用记录的 `endpoint` 为 `videos`，记录 ID 等于任务 ID。上游结束时把账目和任务状态写入同一事务。重试转存、查询与下载不会再记一笔。调用记录反映厂商生成结果，文件能否下载请以任务状态为准。
- 仅报告总 token 且管理员设置相同输入、输出单价时才能直接按该价格估算。缺少费用依据时 `cost_usd` 为 `null`，美元预算无法覆盖未知费用。请同时使用并发、RPM、授权范围和上游消费限制。视频不占用图片限额。

## 上线和排查

先升级数据库，再部署 API 与网关。独立网关处理视频时按需初始化对象存储，需配置相同的存储服务及适用的加密密钥。只用图片不要求网关开通视频存储。生产环境请把 MP4 置于私有存储，代理保留 `Authorization`、`Idempotency-Key`、`Range`、`Content-Range` 和 `Accept-Ranges`，并允许预期的请求体大小。

升级前备份数据库和私有对象。回退前先停用新提交，等已受理的任务完成查询、转存和对账。仍有 FLUX 恢复信息、图片批次、视频任务、平台生图用量或 Key 图片限额时，相应数据库降级会拒绝执行。请保留备份和账目，评估回退期间的限额与数据兼容性，勿直接删表或跳过迁移。参见[跨版本升级和降级保护测试](../../tests/integration/test_media_migrations.py)。

可以先用[网关图片契约测试](../../tests/unit/test_model_gateway_native_images.py)和[隔离视频测试](../../tests/integration/test_model_gateway_videos.py)检查路由、账目与访问范围。它们不购买真实图片或视频。真实图片冒烟的密钥和开关见[运行说明](../../tests/manual/README.md)。
