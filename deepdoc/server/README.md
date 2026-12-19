# DeepDoc CPU 推理服务

本服务给 [Go PDF 解析库](../../internal/deepdoc/parser/pdf) 提供版面分析、表格结构识别和 OCR。它与生产 Python PDF 解析器共用 `deepdoc.vision` 和项目锁定的依赖。生产 Python 默认继续在进程内推理。旧的单用途 DLA 客户端走 `/predict`，其 `deepdoc.dla_url` 与这里的多任务接口不能互换。

## 运行

在项目根目录准备好 `core/res/deepdoc` 下的 `layout.onnx`、`tsr.onnx`、`det.onnx`、`rec.onnx` 和 `ocr.res`。本地启动使用一个进程。启动时加载全部模型，模型不可用则启动失败。服务端要求本地推理，须清空远程 DLA 地址以免请求循环。

```sh
HF_HUB_OFFLINE=1 MULTIRAG_DEEPDOC__DLA_URL='' uv run --no-sync python -m uvicorn \
  deepdoc.server.deepdoc_server:app --host 127.0.0.1 --port 9390 --limit-concurrency 16
```

也可使用 [可选 Compose 服务](../../docker/README.md#可选的-deepdoc-推理服务)。派生镜像基于项目根 Dockerfile 构建的同版 MultiRAG 镜像，镜像名由 `MULTIRAG_IMAGE` 指定，输出名由 `DEEPDOC_IMAGE` 指定。默认不启动，无主服务依赖。推理会接收文档原图，服务自身无用户鉴权，只在受信任的内部网络提供给解析进程。

## 协议

`GET /health` 返回 `ok`，`GET /model` 返回 `{"model":"oss","version":"1.0"}`。以下 POST 使用 multipart 的 `request` 字段上传单张 JPEG 或 PNG，最大 16 MiB、2500 万像素。无效图片返回 400，超限返回 413，缺字段或无效操作返回 422。

| 路径 | 输入 | 输出 |
| --- | --- | --- |
| `/predict/dla` | 整页 | `bboxes` 中每行依次是左、上、右、下、分数、类别编号。坐标以图片像素计，公式编号为 8。 |
| `/predict/tsr` | 裁剪的表格 | 同上，编号按表格、列、行、列头、行头、跨格排列。 |
| `/predict/ocr` | 表单字段 `operator=det` | `output` 按批次、页、四边形、点、坐标排列。 |
| `/predict/ocr` | 表单字段 `operator=rec`，单行文字图 | `output` 按批次、页、识别条目排列，每条含文字和置信度。 |

## Go 解析与回归

普通构建支持注入 PDFEngine 和 DocAnalyzer。真实 PDF 引擎使用 CGO 与 `pdf_native` 标签。下列脚本按 go.mod 对应版本安装 pdf_oxide 原生库，通过 pypdfium2 查找 PDFium，在临时目录生成多页、中文、旋转裁剪、扫描件和表格样本，计算 pdfplumber 对照，再用 race 检查执行测试。首次运行需能访问包源与原生库发布包。脚本不覆盖已有的 `testdata/pdfs`。

```sh
uv run --no-project --python 3.12 --script scripts/test_go_pdf.py
OSSDEEPDOC_URL=http://127.0.0.1:9390 uv run --no-project --python 3.12 --script scripts/test_go_pdf.py --integration
```

调用方以 `NewEngine(data)` 打开 PDF 并负责 Close，使用 `inference.NewInferenceClient(baseURL)` 显式指定受信任的 OSS 服务，交给 `parser.NewParser(pdftype.DefaultParserConfig(), client).Parse(ctx, engine)`。其中 `parser`、`inference` 和 `pdftype` 依次来自 `internal/deepdoc/parser/pdf`、其 `inference` 和 `type` 子包。书签按原始顺序写入 `ParseResult.Outlines`，层级从 0 开始，页码从 1 开始，无目标的分组书签回退至第 1 页。调用方需同时检查返回错误和 `ParseResult.PageErrors`。部分页面识别失败时，可读取成功页面和失败诊断。服务不可用时，含文字层的页面仍能用嵌入文字。此库不自动修改上传服务或切换生产任务执行器。
