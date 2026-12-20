# 绘画 3.3A · 个人可编辑模板

一个模板固定某件作品的一份排版快照。用户每次套用都会得到独立的[排版草稿](LAYOUTS.md)。编辑和预览不产生正式版本。保存所选尺寸后，用户可分别打开各版继续改字、移动图层或导出。原版、主图和模板保持不变。模板仅在同一租户、本人、同一作品内可用。

多组资料使用[系列编辑与交付](SERIES.md)。系列保留对模板的引用。删除模板前需先删除关联系列，普通套用草稿的生命周期仍按下文处理。

## 启用与停用

- [迁移 57e06a3d12b9](../../configs/alembic/versions/57e06a3d12b9_image_layout_templates.py) 接续 `9fc732adf816`。新增 `usr_ai.t_ai_image_layout_template` 和索引 `ix_image_template_work`。没有历史数据回填。先迁移，再启用读取此表的 API。
- [租户能力](../../api/db/services/artwork_store.py)取 `image_artwork` 下 `read`、`write`、`render`、`layouts`、`templates` 的交集。`templates` 默认为空。通过 `GET /api/v1/image-artworks/capabilities` 检查 `templates` 及 `fonts`。换景和整图编辑的付费权限独立检查。
- 停用时移除 `templates` 对应租户即可。列表隐藏关联草稿，读取和继续编辑也受能力检查。已保存的图层版本仍遵循[协议 v1](PROTOCOL.md)。保留引用保护。表内存在模板或仍有绑定模板的草稿时，迁移拒绝降级。

## 创建与套用

[路由](../../api/apps/restful_apis/image_artwork_api.py)需要登录的 Web 会话。以下 `W` 为 `/api/v1/image-artworks/{artwork_id}`，`T` 为 `W/templates/{template_id}`，`D` 为 `W/drafts/{draft_id}`。成功结果位于 `data`。私有请求禁止缓存，正文上限为 256 KiB。文案放在请求体内，不进入 URL、跟踪日志或错误详情。

| 调用 | 输入与结果 |
| --- | --- |
| `GET W/templates` | 返回 `items`，新建的排在前面。摘要含 `id`、`name`、`base_version_id`、`source_revision`、`created_at`、有序角色列表 `fields`、`protected_count` 和 `has_background` |
| `POST W/templates` | 从已同步的普通草稿和指定修订生成快照，201 返回摘要。每人每件作品最多 50 份 |
| `POST T/drafts` | `{request_id, base_version_id}`。父版必须和模板一致，201 返回新草稿和 ETag。每个父版最多 50 份草稿 |
| `DELETE T` | 需要 `Idempotency-Key`，成功返回 `true`。只删除模板入口。已有草稿和版本保留 |

[创建请求](../../api/media/template_protocol.py)示例中，标识为虚构值。使用实际草稿中的可见图层标识和能力接口返回的字体键。只有一个原版时，客户端先用 `POST W/drafts` 保存普通草稿。其他画幅的初始位置由排版器计算，用户可以在套用后逐一确认。

```json
{
  "request_id": "save_autumn_01",
  "draft_id": "11111111111111111111111111111111",
  "revision": 3,
  "name": "秋季上新",
  "protected_ids": ["22222222222222222222222222222222"],
  "fields": [
    {
      "role": "headline",
      "layer_id": "33333333333333333333333333333333",
      "movable": true
    },
    {
      "role": "date",
      "movable": false,
      "caption": {
        "value": "09.01 — 09.30",
        "font_key": "example_sans",
        "size_px": 44,
        "line_height_px": 60,
        "color": "#222222",
        "align": "center"
      }
    }
  ]
}
```

- 名称为 1 至 80 个字符的非空单行文本。允许 1 至 24 个字段。标题 `headline` 和日期 `date` 各最多一个，普通文案 `text` 可重复。字段和受保护主体不能重复使用同一图层。
- 每项选择现有可见文字层 `layer_id` 或新增文字 `caption`，二选一。新增仅支持标题和日期，字号为 16 至 144 px，行高从字号到 192 px。`movable` 默认开启，仅控制移动与等比缩放。`protected_ids` 只接受可见前景栅格。平面图整体保留，原有像素文字仍在图中。
- [快照服务](../../api/db/services/layout_templates.py)核对父版和草稿修订。已有模板草稿不能再作为模板源。待决定或异常的换景候选会阻止保存。已采用的背景随模板保存，套用直接引用该批次，不发起生成。

## 修改、预检与交付

1. 套用后读取 `state.template`。`schema_version=1`、`engine=template-1`。`boxes` 保存三个画板上已有前景的中心和宽高，按画板尺寸归一化，包含保存前的手动微调。新增文字使用固定引擎的初始框。清除单画板位置覆盖后回到快照位置。
2. `PATCH D` 发送完整 `{state}` 和最近一次读取的 `If-Match: "draft-{id}-{revision}"`。[服务端校验](../../api/media/template_binding.py)只允许改字段的 `caption.value`、`overrides`、画板选择、可移动对象的位置与比例、背景适配、底色和焦点。`overrides.wide` 只作用于横版，删除这个键即恢复共享文字。字体、样式、角色、位置权限和原件身份都由服务端固定。
3. `POST D/plans` 传 `{revision}`。使用三份预览逐张核对。5% 安全区是提醒。越界、文字装不下或遮挡会阻止所选画板交付。可以取消勾选有问题的尺寸。[遮挡检测](../../api/media/template_pixels.py)按成品分辨率计算变换后的可见字形和受保护主体，忽略 alpha 低于 16 的像素。`text_overlap` 保留预览，有可填写字段时返回 `issue_layer_id` 帮助定位。固定内容需回原版调整。
4. `POST W/derivations` 传 `{draft_id,revision,plan_digest,request_id}`。沿用 [`derive_layout` 事务](../../api/db/services/layout_delivery.py)，回执增补 `template_id`，同一计划重复提交共用一组结果。每个选中尺寸追加一个 `compose` 子版，`output.kind=layers`、`inputs=[]`，父版为模板的来源版本。发布清单保留 v1 字段。新增文字使用服务端写入并读回的透明 PNG 作为原件，恢复该原件会清空这层文字。总图层数上限为 100。
5. 改字、预览、发布和下载均为零模型调用。分层作品可单独申请[单次换景](LAYOUTS.md)，发送背景描述，审批后才执行。多个尺寸共用候选，采用后重新预检。通过[通用 AI 编辑](EDITS.md)采用的结果会成为平面子版。

## 冲突与删除

- 缺少草稿条件头返回 428。修订过期返回 412，保留本地改动，可加载最新或另存。另存调用 `POST W/drafts` 且 `fork=true`，仅复制排版和字段值，原草稿的 AI 候选不随副本迁移。
- 网络中断时，重试同一操作复用原请求标识。相同请求标识搭配不同内容返回 409。不同请求标识套用模板会新建不同草稿。
- 成功删除模板后，套用接口返回 404。现有草稿仍可修改、另存和发布。另存时[草稿服务](../../api/db/services/layout_drafts.py)从同所有者、作品、父版和模板标识的存量草稿校验固定规则。若模板和最后一份关联草稿均已删除，客户端留存的快照不能重建副本。
- 删除[作品或来源版本](../../api/db/services/artwork_deletion.py)前读取影响摘要。存在模板引用时返回 `409 template_in_use`。删除模板前或仍有模板草稿采用该背景时，[生图批次](../../api/db/services/image_generation_service.py)也受引用保护。已发布的版本使用独立登记的原件。

## 回归

在后端仓运行。最后一项要求配套 Web 仓已经执行 `npm run build` 且具备浏览器运行环境。跨仓用例使用隔离数据库、对象存储和真实 HTTP，供应商响应由测试提供。

```sh
uv run --no-sync pytest -q tests/unit/test_image_templates.py tests/unit/test_layout_pixels.py
REQUIRE_SERVICES=1 make integration TESTS="tests/integration/test_image_template_http.py tests/integration/test_image_template_migration.py tests/integration/test_image_layouts.py"
WEB_COMPLETION_CHECKOUT="$(cd ../web && pwd)" REQUIRE_SERVICES=1 \
  uv run --no-sync python scripts/run_integration.py --suite acceptance --workers 0 -- \
  tests/acceptance/test_image_studio_web.py -k templates -q
```
