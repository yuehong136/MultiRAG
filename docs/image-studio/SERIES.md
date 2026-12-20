# 绘画 3.3B · 从个人模板交付系列

用户在一件作品中选择[个人模板](TEMPLATES.md)，每行填写一组活动或商品资料，再选择交付尺寸。服务器为每行独立预检、合成和记录结果。新版本沿用[作品与图层协议 v1](PROTOCOL.md)，主图不变。系列接口不提交语言、向量、图片或视频模型请求。

## 范围和启用顺序

- [迁移 6d33b125a704](../../configs/alembic/versions/6d33b125a704_image_series.py) 接续 `57e06a3d12b9`，在 `usr_ai` 创建 `t_ai_image_series`、`t_ai_image_series_run`、`t_ai_image_project_asset`、四个索引及唯一约束 `uq_image_series_plan`。不回填已有草稿。先迁移，再启用对应 API。任一表非空时拒绝降级。
- 用 `GET /api/v1/image-artworks/capabilities` 检查[租户能力](../../api/db/services/artwork_store.py)。`series` 还需 `read`、`write`、`render`、`layouts` 与 `templates`。`project_assets` 还需 `series`。两个新开关默认关闭。付费换景、通用 AI 编辑分别授权。
- 项目范围是目标作品，读取和修改都需要同一租户、本人。跨作品固定来源也会验证来源作品和版本。不能通过复制文件 ID、粘贴 URL 或猜测其他用户的 ID 读取素材。
- 停用前先让活动任务结束。若只关闭素材功能，先处理引用这些素材的系列。禁用租户不会被恢复循环接管，引用保护仍保留。已交付版本在原作品内继续按原权限访问。

## 草稿和素材

[HTTP 路由](../../api/apps/restful_apis/image_artwork_api.py)使用以下简写。`W` 表示 `/api/v1/image-artworks/{artwork_id}`，`S` 表示 `W/series/{series_id}`，`R` 表示 `S/runs/{run_id}`。请求遵循[严格类型](../../api/media/series_protocol.py)。同一操作遇到响应丢失时重用原 `request_id`，不要更换参数后重放同一标识。

| 操作 | 请求与语义 |
| --- | --- |
| `GET W/project-assets` | 返回目标作品的素材，最多 50 项。 |
| `POST W/project-assets` | 传 `{request_id,artwork_id,version_id,layer_id?,role}`。请求体指定来源作品，路径指定目标作品。成功返回 201。 |
| `DELETE W/project-assets/{asset_id}` | 带 `Idempotency-Key`。有系列引用时返回 `409 asset_in_use`。仅移除固定关系。 |
| `GET W/series` | 列出作品内的系列，最多 50 份。 |
| `POST W/series` | 传 `{request_id,template_id,sheet?}`。默认创建两行，每行勾选三幅。可带本地内容另存副本。成功返回 201 及 `ETag`。 |
| `GET S` | 返回字段、固定约束、`sheet`、修订号和最近 50 次交付的摘要。 |
| `PATCH S` | 传完整 `{sheet}` 及 `If-Match: "series-N"`。相同内容不增加修订号。 |
| `DELETE S` | 带 `If-Match` 和 `Idempotency-Key`。删除草稿和交付记录，保留已经发布的版本。 |

[草稿服务](../../api/db/services/series_drafts.py)在缺少条件头时返回 428，修订过期返回 412。保留未同步的输入，用户可加载最新内容或另存。交付期间不能修改或删除该系列。系列仍存在时，删除它使用的模板返回 `409 series_in_use`。

[项目素材](../../api/db/services/project_assets.py)可固定平面原图、分层版本当前可用的完整 PNG 导出或单独的可见栅格原件。完整分层导出缺失时返回 `409 export_required`。固定时记录版本、图层、用途、输出描述与文件内容的摘要，主图改变不会改写绑定。来源被固定时需先解除引用才能删除。切换新版时先加入另一份固定素材，修改需要切换的行并重新预检。旧素材和其他系列保持不变。

## 继承与预检

`sheet.schema_version=1`，包含 `name` 和 1 至 10 个 `rows`。行 ID 唯一且稳定，行别名和系列名为 1 至 80 个字符的单行文字。每行的 `selected` 是 `square`（1080 × 1080）、`wide`（1920 × 1080）、`story`（1080 × 1920）的无重复子集。空数组表示本轮跳过该行。

- [绑定规则](../../api/media/series_binding.py)先取模板该尺寸的默认值，再叠加行值和 `overrides[画幅]`。`values`、`positions`、`visibility` 分别按图层 ID 合并。只删除某一属性的覆盖即可恢复该属性的继承。
- 最多 24 个文案字段，每项最多 4096 字符。未填完的草稿可以保存。位置使用归一化中心 `x,y` 和 0.1 至 4 的等比缩放 `scale`。模板决定文字是否可移动。只允许对未锁定的装饰图层控制显隐、位置和替换。
- `background_id` 指向 `background`，`products` 将最多 12 个可替换图层映射到 `product` 或 `original` 素材。替换时保留中心、角度与原件比例，按目标框适配。`style` 和 `composition` 只收藏为参考。整图模板不能分离或替换其中的背景与商品。
- `POST S/plans` 传 `{revision,row_id}`。[预检](../../api/db/services/series_plans.py)返回三幅预览、提醒、错误、可定位的问题图层及有效期 1800 秒的 `ticket`。必填文案为空、越界、文字放不下及遮挡等错误会阻止对应画幅交付。提醒可由用户核对后保留。
- 凭据与所有者、系列、模板、行内容、素材来源和可交付画幅绑定。重命名与勾选不改变像素，提交仍要检查当前修订、所选行与通过预检的画幅。内容或来源变化后重新检查相关行。凭据过期返回 `409 series_plan_expired`。

## 交付、恢复与打包

1. `POST S/runs` 传 `{request_id,revision,plans,max_calls:0}`，`plans` 将每个勾选了画幅的行 ID 映射到它的预检凭据。返回 202。相同修订与交付计划复用原记录。同一系列同时仅允许一轮活动交付。
2. `GET R` 读取[回执](../../api/db/services/series_runs.py)。活动状态为 `queued`、`running`，结束状态为 `complete`、`partial`、`failed`。按行返回尝试次数、错误和产物。`available` 反映当前版本状态，`reused` 标明复用。`provider_calls` 与 `estimated_cost_usd` 均为零。
3. [执行器](../../api/db/services/series_worker.py)按行领取四分钟租约。API 进程恢复循环检查到期任务。提交前检查租约、修订、素材和所选画幅。每行的所有选中尺寸原子发布，失败会清理该行暂存文件，不影响其他行。缩略图独立处理。
4. [合成与复用](../../api/db/services/series_delivery.py)查找本系列最近 50 次其他交付中相同行、相同画幅的结果。输入摘要包含实际生效的覆盖、来源和引擎信息。先核对版本、输出描述和文件字节。新结果写为模板父版下的 `compose` 图层子版本，`inputs=[]`。仅因行名、顺序或勾选变化而重复交付时可复用已有结果。
5. `POST R/retry` 传 `{request_id,row_id,max_calls:0}`，返回 202。只重试当前修订中已失败的行。若用户已修改内容，重新预检并创建新一轮交付。
6. `POST R/export-packs` 传 `{manifest_digest,version_ids,format}`。`png` 只选一幅，`zip` 可选 1 至 30 个不重复的版本。打包前后校验回执摘要和版本可用性，逐文件核对 SHA-256。变化时返回 `409 export_changed`，刷新记录再选。PNG 累计体积受 128 MiB 预算约束，超限时分批下载。
7. ZIP 文件名使用序号、画幅和版本号。`manifest.json` 仅含 `alias`、`format`、`width`、`height`、`version`、`sha256`、`status`。行名和画面中的文字都会被分享。清单不附提示词、原文字段、内部 ID 或链接。短片入口仅转交选中的首帧，视频页单独确认生成。

## 回归

在后端仓运行。最后一项需要相邻 Web 仓已构建并安装浏览器。隔离用例通过真实 HTTP 验证数据库、文件、引用和回执，模型响应来自测试夹具。

```sh
uv run --no-sync pytest -q tests/unit/test_image_series.py
REQUIRE_SERVICES=1 make integration TESTS="tests/integration/test_image_series_http.py tests/integration/test_image_series_delivery.py tests/integration/test_image_series_migration.py"
WEB_COMPLETION_CHECKOUT="$(cd ../web && pwd)" REQUIRE_SERVICES=1 \
  uv run --no-sync python scripts/run_integration.py --suite acceptance --workers 0 -- \
  tests/acceptance/test_image_studio_web.py -k series -q
```
