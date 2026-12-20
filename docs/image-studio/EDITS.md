# 绘画 3.2 · 多点标注与批量 AI 编辑

从同一作品选一个或多个已发布版本，每个任务使用一张完整成图。一个任务里的所有标注合为一次模型请求。不同任务独立生成，收到候选后再决定采用哪些。每张采用的结果成为各自来源版本的平面子版，原图层、主图和收藏不变。

## 启用、检查与关闭

- [绘画迁移](../../configs/alembic/versions/f38edc4b716a_image_edit_jobs.py) 接续 [排版草稿](LAYOUTS.md) 的 `ea3280bf6217`，新增 `usr_ai.t_ai_image_edit_draft` 和 `usr_ai.t_ai_image_edit_item`，无回填。[合并迁移](../../configs/alembic/versions/9fc732adf816_merge_image_edits_and_compilation.py) 的父版本分别是 `f38edc4b716a` 和 [知识编译](../../configs/alembic/versions/b2e8c43d610a_knowledge_compilation.py) 的 `b2e8c43d610a`。从单分支升级会补齐另一条分支。合并节点本身只合并版本记录。不要通过手工改版本号跳过另一分支。
- 在 [image_artwork 配置](../../common/app_config.py) 下将验收租户加入 `edits`。实际范围为 `read ∩ write ∩ render ∩ edits`，各项默认关闭。与 `layouts` 和 `background` 独立。检查 `GET /api/v1/image-artworks/capabilities` 以及已注册模型的 `image_generation.edit_modes`。
- 关闭时先检查在途请求和待采用的结果。移除租户的 `edits` 权限会关闭编辑入口，已派发的供应商请求仍可能完成并计费。队列认领时再检查权限。保留数据库、已发布版本和用量。任一绘画编辑表有记录时，迁移会拒绝删除这两张表。

## 草稿和编辑范围

[路由](../../api/apps/restful_apis/image_artwork_api.py)要求当前用户的 Web 会话。作品、版本、草稿、模型和文件均校验归属。[请求模型](../../api/media/edit_protocol.py)拒绝未声明字段。浏览器不上传任意网址、文件路径、成品蒙版或隐藏图层。来源是服务端已发布的完整成图，图层版必须先有完整导出。

每份草稿含一个 `model_id` 和 1 至 6 个 `tasks`。每项以稳定的 `id`、`version_id` 标识，`prompt` 最多 2000 字符。任务换底图需要新建任务。每项最多 12 个标注，单条最多 256 点，整份草稿共计最多 4096 点。坐标以 EXIF 校正后的左上角为原点，两轴分别映射到 0 至 10000 的整数。笔宽按短边的万分比计算。每个标注可写最多 600 字符的说明。没有整体要求时每个非擦除标注都要有说明。

| 方式 | 发送与保存 |
| --- | --- |
| 整图 `whole` | `mode=guide` 且无标注，只送成图和指令。必须填写整体要求 |
| 多点 `markup` | `mode=guide` 配合点、箭头、矩形、笔迹。[绘制服务](../../api/media/edit_pixels.py)生成与来源等大的透明标注图。编号与文字指令一一对应。模型可修改标记外区域，输出尺寸按预检和实际返回显示 |
| 严格选区 `mask` | `mode=strict` 用矩形与笔刷添加，橡皮按顺序扣减。禁止空选区和全选。对齐时只在右侧和底部补边。结果尺寸不符时拒绝发布。裁去补边，在原尺寸上合成，选区外 RGBA 逐像素保留 |

严格选区的 `feather_px` 只改变本地合成，范围 0 至 64。Web 默认 24，0 保留硬边。模型接收二值选区。羽化只向内，细线和小点保留中心。若原图不透明，模型返回的透明前景和半透明阴影先与原图合成，避免把选区挖空。透明原图保留可编辑的 alpha，边缘在预乘空间混合。

[模型能力表](../../api/db/services/image_capabilities.py)对明确支持的 OpenAI GPT Image 2.5 和 2.6 型号启用三种方式。用 [SDK 原生参数](https://developers.openai.com/api/docs/guides/image-generation#guide-an-edit-with-markup)分开发送 `markup` 或 `mask`。一次请求只发其中之一。当前 OpenAI 批量任务每次请求一张低画质 PNG。火山引擎 Seedream 5.5 在此入口开放整图编辑，按模型能力和人民币参考价预检。选中不支持的方式时阻止提交，保留用户选定的模型。

## 从预检到采用

以下 `W` 表示 `/api/v1/image-artworks/{artwork_id}`，`D` 表示 `W/edits/{draft_id}`。修订号跟踪用户修改，任务状态单独变化。条件更新使用 `If-Match: "edits-{draft_id}-{revision}"`。缺少条件返回 428，冲突返回 412。

| 请求 | 行为 |
| --- | --- |
| `GET W/edits?base_version_id=…` | 按起点列出私人草稿，至多 50 份 |
| `POST W/edits` | 提交 `request_id, base_version_id, state, fork`。首次创建的首项必须来自起点版本。已有草稿时显式另存，返回 201 和 ETag |
| `GET D` | 返回修订、任务、来源文件和每个任务最近一次尝试。旧结果与当前内容不同时返回 `stale` 和供核对的原说明 |
| `PATCH D`、`DELETE D` | 按条件更新或删除。变更清空旧的预检凭证。禁止直接移除排队、执行中和待采用的任务。有在途尝试时禁止删除草稿 |
| `POST D/plans` | 提交 `revision` 和有序的 `targets[{task_id,previous_id}]`。不调用模型。返回预览、尺寸、选区像素、重叠提示、计价方式、调用上限、计划 ID、摘要和有效期 |
| `POST D/runs` | 在同一组目标上补充 `request_id, plan_id, plan_digest, max_calls` 与必要确认。一次事务登记每项尝试，202 返回凭据。重放相同请求只返回原凭据 |
| `GET D/usage` | 仅汇总该拥有者的已入账尝试，包含丢弃与重试，不含底图生成费用。已知金额与未知次数分别报告 |
| `POST D/decisions` | 提交 `revision, request_id, decision, item_ids`。支持 `cancel` 尚未派发的任务、`discard` 候选、`accept` 一个或多个候选。过期候选需要核对原说明并显式设置 `accept_original` |

[预检](../../api/db/services/edit_plans.py)有效五分钟，绑定租户与用户、规范化任务、上次尝试、版本、来源文件摘要、模型、实际服务地址、价格和调用上限。后一次预检覆盖旧凭证。批准时重新检查。按量或缺价、范围重叠、上次结果未知分别要求 `confirm_unpriced`、`confirm_overlap`、`confirm_unknown`。同一请求 ID 换内容返回 409。

[调度器](../../api/db/services/edit_worker.py)按任务顺序执行。每名用户在当前租户最多一个活动批次，每租户最多三项执行中。恢复时先核对已派发的回执，再按租户剩余名额调度尚未派发的项。超出 30 分钟执行窗口时，尚未发出的任务过期，外部执行情况不明的任务进入 `unknown`。不能确认结果时，同批尚未发出的任务转为 `cancelled`，原因为 `earlier_unknown`。不会自动重发。刷新页面只读回状态。重试必须重新预检并明确批准。

[采用服务](../../api/db/services/edit_decisions.py)在同一事务复核并追加全部所选子版，沿用[版本 v1](PROTOCOL.md) 的 `operation=edit`、`output.kind=flat` 和各自父版引用。草稿保存、计划预览、采用、丢弃和取消不调用模型。未采用的候选不能绕过审核直接加入作品、充当新参考图或传给视频。创作记录仅在仍能访问目标时提供 `edit_target`。删除起点时，仍有其他来源的草稿改以第一项保留的版本为起点。

## 验证

```sh
uv run --no-sync pytest -q tests/unit/test_edit_pixels.py tests/unit/test_openai_sdk.py
REQUIRE_SERVICES=1 uv run --no-sync python scripts/run_integration.py --workers 0 -- tests/integration/test_image_edits.py -q
WEB_COMPLETION_CHECKOUT="$(cd ../web && pwd)" REQUIRE_SERVICES=1 \
  uv run --no-sync python scripts/run_integration.py --suite acceptance --workers 0 -- \
  tests/acceptance/test_image_studio_web.py -q
```

配套 Web 先运行 `npm run build`。[浏览器回归](../../tests/acceptance/test_image_studio_web.py)使用隔离数据库和受控模型响应，不能代替真实供应商验证。真实测试只使用获准的专用素材，核对模型调用次数、[用量](../references/image-usage.md)、选区外 RGBA、原主图和每个父子版本。
