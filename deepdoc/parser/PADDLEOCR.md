# PaddleOCR 远程 PDF 和图片解析

在模型提供商设置中选择 `PaddleOCR`，填写模型名称并选择算法。保存后，知识库和
Parser 节点可选择这个租户 OCR 模型。模型名称是本地标识，算法决定请求中的
`model` 或自托管服务预期的结果格式。

| 算法 | 自托管同步端点示例 | 识别结果 |
|---|---|---|
| PaddleOCR-VL-1.6、PaddleOCR-VL-1.5、PaddleOCR-VL | `/layout-parsing` | `layoutParsingResults[].prunedResult.parsing_res_list` |
| PP-StructureV3 | `/layout-parsing` | 同上，保留布局标签 |
| PP-OCRv6、PP-OCRv5 | `/ocr` | `ocrResults[].prunedResult.rec_texts`，坐标来自 `rec_boxes` 或 `rec_polys` |

## 云 Job API

服务地址可留空。默认根地址为 `https://paddleocr.aistudio-app.com`，运行时提交到
`/api/v2/ocr/jobs`。也可填写自己的云服务根地址或完整 jobs URL。完整地址的网关前缀
和查询参数会保留。云端需要 AI Studio 访问令牌。令牌可在
[AI Studio](https://aistudio.baidu.com/paddleocr/task) 获取，配额和额度见
[官方配额规则](https://ai.baidu.com/ai-doc/AISTUDIO/Xmjclapam)。

Python 和 Go 通过 multipart 提交文件、模型和 `optionalPayload`，提交后立即查询。
Python 首次等待 3 秒，Go 首次等待 4.5 秒，之后每次乘以 1.5，上限 15 秒。
提交及轮询以 Bearer 令牌鉴权。结果下载支持提供商同源地址和公网 HTTPS 对象存储，
请求中不携带访问令牌。失败、过期、取消、超出本地等待预算和无效 JSONL 会结束解析。
本地取消结束轮询，云端任务由服务端管理。明确提交失败可稍后重新发起解析。

## 已有同步服务与配置优先级

已存的完整同步推理 URL 继续使用 Base64 JSON。PDF 发送 `fileType=0`，图片发送
`fileType=1`。同步服务的访问令牌可省略，配置时沿用 `Authorization: token …`。
使用 Bearer 的自托管同步服务可在 Python 模型配置中设置 `paddleocr_auth_scheme` 为
`Bearer`，部署默认值由 `PADDLEOCR_AUTH_SCHEME` 提供。仅接受 `token` 和 `Bearer`。
Go 的 `PaddleOCR_Local` 使用 Bearer。两端向 `/layout-parsing` 发送 `algorithm`，
并支持仅读取 `layoutParsingResults[].markdown.text` 的服务。

模型实例显式 endpoint 优先，其次是配置中的 `paddleocr_base_url` 和
`paddleocr_api_url`。新云端地址使用 `paddleocr_base_url`，旧同步服务可沿用
`paddleocr_api_url`。服务部署可通过 `PADDLEOCR_BASE_URL`、`PADDLEOCR_API_URL`、
`PADDLEOCR_ACCESS_TOKEN` 和 `PADDLEOCR_ALGORITHM` 导入租户注册。
已保存的自定义连接使用自身凭据。

以下为一个同步服务配置。配置可保存为嵌套或扁平 JSON。

```json
{
  "paddleocr_api_url": "http://localhost:8080/ocr",
  "paddleocr_algorithm": "PP-OCRv5",
  "paddleocr_timeout": 600,
  "paddleocr_algorithm_config": {
    "use_textline_orientation": false,
    "text_rec_score_thresh": 0.0
  }
}
```

`paddleocr_timeout` 是 Python 上传、轮询、等待和下载的整体预算。算法选项通过
`paddleocr_algorithm_config` 配置，使用 snake_case 字段。PP-OCRv5 和 PP-OCRv6
只发送文字识别选项，VL 系列使用 VL 选项。连接测试和保存会实际提交样例推理。

## 结果处理

分页任务只上传分配给它的 PDF 页段。识别结果保留该页段内的顺序，图像裁剪把页号转换为
原始 PDF 页号。`raw` 返回文字和位置，`manual` 和 `pipeline` 也保留布局标签，
`paper` 把位置附在文字后。没有坐标时保留文字。

图片解析支持文件路径或二进制图片。若知识库选择了 PaddleOCR，图片解析先请求该模型。
空识别结果和服务失败会回退到本地 OCR，任务取消直接结束。

同步 API 参见 [通用 OCR](https://www.paddleocr.ai/main/en/version3.x/pipeline_usage/OCR.html)、
[PP-StructureV3](https://www.paddleocr.ai/main/en/version3.x/pipeline_usage/PP-StructureV3.html) 和
[PaddleOCR-VL](https://www.paddleocr.ai/main/en/version3.x/pipeline_usage/PaddleOCR-VL.html)。
异步 API 参见 [PaddleOCR 云 API](https://ai.baidu.com/ai-doc/AISTUDIO/fml7mozw5)。
