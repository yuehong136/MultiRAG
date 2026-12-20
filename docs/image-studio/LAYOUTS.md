# 绘画第三期 · 私有草稿、多尺寸排版和单次换景

排版以一个已经发布的版本为起点。工作中的改动归草稿。保存选中的画板时，每张画板得到一个新的、仍可编辑的[图层版本](PROTOCOL.md)。原版、主图与收藏保持原样。预览、排版、导出、选择参考图和准备视频首帧均不调用生成模型。

可将普通排版草稿[存为个人可编辑模板](TEMPLATES.md)。模板保存三个画板的构图、可改文字和受保护主体。套用时新建独立草稿，沿用下列预览和交付流程。

已发布的排版版本可继续[多点标注和批量 AI 编辑](EDITS.md)。编辑草稿单独授权，采用结果会追加平面子版。

## 启用与回退

[迁移 ea3280bf6217](../../configs/alembic/versions/ea3280bf6217_image_layout_draft.py) 接续 `da679b141f03`，新增 `usr_ai.t_ai_image_layout_draft` 和 `ix_image_layout_draft_base`，无回填。先迁移，再运行读取新表的 API。检查 [image_artwork](../../common/app_config.py) 下的租户集合，`read → write → render → layouts → background` 逐级取交集。新增的两个集合默认为空。`GET /api/v1/image-artworks/capabilities` 返回当前用户的有效能力。每次付费请求另行检查租户注册模型和 [layout_background](../../api/db/services/image_capabilities.py) 能力。

回退时先从 `background` 移除租户以停止新付费请求。已有任务仍按原批次核对。再从 `layouts` 移除租户即可关闭草稿和排版入口。保留版本、费用、草稿和清理保护。表内已有草稿时迁移拒绝降级。

## 数据边界与路由

[路由](../../api/apps/restful_apis/image_artwork_api.py)需要登录的 Web 会话。作用域包含当前租户与用户。请求正文限制为 256 KiB。严格字段、类型和限制见[结构定义](../../api/media/layout_protocol.py)。URL 不接收文案、图像内容和密钥。以下 `W` 为 `/api/v1/image-artworks/{artwork_id}`，`D` 为 `W/drafts/{draft_id}`。响应设置 `Cache-Control: private, no-store`。

| 调用 | 约束与结果 |
| --- | --- |
| `GET W/drafts?base_version_id=…` | 按更新时间倒序列出此父版的草稿摘要，最多 50 份 |
| `POST W/drafts` | `{request_id,base_version_id,state,fork}`。已有草稿时需要明确另存 `fork=true`，副本只继承可编辑状态。成功返回 201 与新 ETag |
| `GET D` | 读取状态、修订号、更新时间和当前候选摘要。ETag 格式为 `"draft-{id}-{revision}"` |
| `PATCH D` | `{state}` 和 `If-Match`。内容未变时保留修订号。变更时使报价失效 |
| `DELETE D` | 需要 `If-Match`。在途候选会阻止删除。删除草稿保留已发布版本和独立批次 |
| `POST D/plans` | `{revision,candidate_id?}`。返回三张预览、每张的位置与警告、可保存性、计划摘要和交付数量。模型调用数与模型费用都是 0 |
| `POST D/background-plans` | `{revision,model_id,prompt}`。预检已选画板，返回一次调用的参数、预估方式、计划 ID、摘要和到期时间 |
| `POST D/background-runs` | 在原预检输入上补充 `{plan_id,plan_digest,request_id,max_calls:1,confirm_unpriced}`。202 返回原生图批次，只有新预约才调度 |
| `POST D/candidate` | `{candidate_id,decision}` 和 `If-Match`。支持 `review`、`accept`、`discard`。成功返回新草稿与 ETag |
| `POST W/derivations` | `{draft_id,revision,plan_digest,request_id}`。201 返回父版、草稿、修订号、画板至版本映射、按选中顺序排列的版本 ID 和可空的背景批次 ID |
| `POST W/export-packs` | `{version_ids}`。同一作品 1–3 个不同的有效版本。只使用授权用户已有的完整 PNG，逐个核对渲染器、清单、格式、尺寸和合计字节数。成功返回 ZIP |

缺少条件头返回 428，修订过期返回 412。冲突时保留本地改动，提供加载最新或另存副本。断线时未同步部分只在当前标签页内。恢复同一请求时复用原请求 ID，同一 ID 换内容返回 409。[草稿服务](../../api/db/services/layout_drafts.py)检查父版原件和图层身份，文件 ID 无法通过草稿替换。

## 画板与交付

`state` 包括 `output`、`locked`、`headline_id` 和恰好三个不同画板。图层版保留 v1 图层来源，平面版的 `output` 为空。锁定用于避免编辑时误动，不承担权限控制。三个输出分别为 `square` 1080 × 1080、`wide` 1920 × 1080、`story` 1080 × 1920。每个画板有选择标记、背景模式、底色、焦点、独立标题和对象位置。标题为空值时使用共享标题。坐标是 0 至 1 的中心点，比例范围为 0.1 至 4。

- [排版器](../../api/media/layout_pixels.py)对单主体加标题采用横向或纵向布局，对其他组合保留原版相对位置。5% 安全区给出提示。可见前景越界、全透明或文字无法排入时阻止选中画板交付。平面图支持填满和完整显示。
- 原拆层背景支持[随主体](../../api/media/layout_backdrop.py)。按最大可见栅格前景的中心和比例同步变换，再从相邻边缘延展空白，减少残留阴影和主体错位。这会延伸边缘纹理。新生成的背景单独取景。
- 预览最长边 480 像素，和完整导出共用布局、字体和合成器。[交付服务](../../api/db/services/layout_delivery.py)先校验每个选中输出，暂存并读回文件，再持锁复核修订号、候选和摘要。在一个事务内追加同父版的 `compose` 版本并登记可用的导出文件。失败时回查已提交引用，再清理未使用文件。
- 同一草稿修订和计划的并发保存只发布一组版本。重新打开时，`plans.delivery` 返回仍然有效的整组交付记录。已删除的结果不会自动重建。同一组版本按同一顺序重复下载时，ZIP 成员名和时间戳固定。

## 单次换景与计费

[费用预检与批准](../../api/db/services/layout_background.py)限定一张 1024 × 1024 背景。仅向生图服务发送背景描述和固定参数。参考图、主体、标题层和蒙版都不随请求发送。只有实际填入描述的文字会随描述发送。多个选中画板共享这张背景。可按图估算时显示相应币种，按实际用量结算或无价时需额外确认。最终用量以[批次账本](../references/image-usage.md)为准，预估值不保证等于供应商账单。

检验凭证有效期五分钟，绑定所有者、草稿、输入、注册模型、服务地址、收费依据和范围。批准时再检查一次。批次预约、候选引用、请求记录在同一事务提交。断线后查原批次和草稿，不自动再发一单。已有请求的外部执行情况无法确认时，不能推断为零费用。

生成中和待决定时禁止发布。生成期间改稿会使候选过期。`review` 将候选绑定到新修订以重新预览，`accept` 采用，`discard` 恢复原背景或放弃候选。采用只更新草稿，另行保存才写版本。[创作记录](../../api/db/services/artwork_links.py)对背景返回 `background_candidate`。只有当前用户仍持有匹配草稿和候选时才返回 `layout_target`。放弃或删除草稿后，历史用量保留。

## 回归

在后端仓运行以下检查。集成测试在独立的数据库和对象存储命名空间内执行。浏览器验收需先在配套 Web 仓执行 `npm run build`，并安装该仓所需的 Playwright 浏览器。`WEB_COMPLETION_CHECKOUT` 指向该仓。可用 `IMAGE_STUDIO_EVIDENCE` 指定新的证据目录。供应商响应由测试提供，浏览器对作品、模型目录、运行时文件和生图批次的请求走真实本机 API。

```sh
uv run --no-sync pytest -q tests/unit/test_layout_pixels.py tests/unit/test_openai_sdk.py
REQUIRE_SERVICES=1 make integration TESTS="tests/integration/test_image_layouts.py tests/integration/test_image_artworks.py"
WEB_COMPLETION_CHECKOUT="$(cd ../web && pwd)" REQUIRE_SERVICES=1 \
  uv run --no-sync python scripts/run_integration.py --suite acceptance --workers 0 -- \
  tests/acceptance/test_image_studio_web.py -q
```

[跨仓用例](../../tests/acceptance/test_image_studio_web.py)检查透明点击、重叠轮选、隐藏与锁定、键盘与触控、跨窗口冲突与另存、视频首帧、独立标题、报价与候选、重新进入草稿、重复下载以及输入法组合期间的预览保护。
