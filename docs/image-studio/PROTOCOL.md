# 绘画第二期 · 作品版本与图层协议 v1

**v1 已实现，默认关闭，按租户启用。** [HTTP 入口](../../api/apps/restful_apis/image_artwork_api.py)、[写入约束](../../api/media/artwork_protocol.py)、[合成器](../../api/media/artwork_pixels.py)与[增量迁移](../../configs/alembic/versions/da679b141f03_image_artwork_versions.py)在本仓维护。下列示例中的标识、时间和分支为虚构数据，图层几何取自实际输出。

- [第三期私有草稿与多尺寸交付](LAYOUTS.md)说明新版能力开关、条件写入、单次换景、版本映射和跨仓验收。发布的成品仍符合 v1。
- [个人可编辑模板](TEMPLATES.md)使用私有草稿保存字段与固定布局。派生回执关联模板，已发布版本继续使用 v1 图层清单。
- [不可变版本和命令 JSON Schema](version-v1.schema.json) 使用 Draft 2020-12。版本用根节点校验，生图请求的上下文用 `#/$defs/context`，排版保存命令用 `#/$defs/compose`。跨记录相等、权限、引用唯一性、真实尺寸和总像素预算由服务端校验。
- [六个版本的完整 JSON](versions.example.json) 可直接作为 Web 夹具，包括同轮两张候选、两条分支、拆层、改字。其中 `inputs` 顺序、`parent_version_id`、`output_index` 和 `z_index` 各自独立。
- [示例合同测试](../../tests/unit/test_image_artwork_protocol.py)验证样例与清单形状。[像素测试](../../tests/unit/test_artwork_pixels.py)检查源文件、几何与像素。[HTTP 集成测试](../../tests/integration/test_image_artworks.py)使用隔离存储，覆盖并发、权限、幂等、修复、渲染、清理和迁移。

## 1. 从第一期开始的边界

| 第一期兼容入口 | 第二期增量 |
| --- | --- |
| [个人图库](../../api/apps/restful_apis/image_generation_api.py) 按批次预约、查进度、保存和删除 | 用独立作品 ID 归集不可变版本，按单个版本选主图、收藏、查看分支 |
| [型号能力](../../api/db/services/image_capabilities.py) 由模型列表投影，预约时重验。用户可用实际文件继续编辑 | 命令显式声明父版及每张辅助参考的来源版本，服务端校验后绑定批次 |
| [输出位置](../../api/db/services/image_output.py) 从当前批次提取可选 `width`、`height`、`layer.{z_index,bounds}`。仅在可信整组上提供位置 | 拆层文件集转为有画布、栅格原件和可编辑属性的清单，独立渲染一个成品 |
| 浏览器按已加载的作品筛选和对比，小型图层组可临时切换可见性 | 私有缩略图、服务端筛选、持久版本、改字和导出。旧图库保持原形状 |
| [单批次用量](../references/image-usage.md) 通过 `GET /image-generations/{batch_id}/usage` 查询 | 每个生成版本按原批次追溯，汇总按不同的批次 ID 去重。纯本地合成不新增生图用量，费用未知保留 null |

**一个作品可以有多条根和分支。** 生成 A 和 B 只计一次模型请求，得到两个候选版本。选 B 为底图、A 为辅助参考做局部重绘得到 C，再选 B 修改得到 D。拆 C 得到 S，S 只有一个版本，包含三个文件。将 S 的标题改字并下移得到 E，仅排版，无生图请求。选 E 为主图保留其他分支。

```text
作品 W                         来源                主图指针
├── A                          批次 1，候选 0
└── B                          批次 1，候选 1
    ├── C  ← 另参考 A          批次 2，选区
    │   └── S                  批次 4，背景 + 杯子 + 标题
    │       └── E              本地改字后保存      W.primary_version_id → E
    └── D                      批次 3，改图
```

`image_ids[0]` 仍决定模型编辑底图，不能单凭输入顺序推断版本血缘。选一张已生成的文件“追加参考”只建立输入边。未启用版本协议的历史创作保留来源批次，不自动串联两个作品。跨作品复用只带允许访问的文件，父版必须属于当前作品。

## 2. 数据归属与并发

采用同一 PostgreSQL 中的关系表和受限 JSONB，文件继续放 [runtime 存储](../../api/db/services/image_assets.py)。父子查询、权限与回收都需要索引，图层清单按版本整体读取，初期无需另建图数据库或协作服务。

| 记录 | 关键字段和约束 |
| --- | --- |
| `image_artwork` | `tenant_id, owner_id, id, title, primary_version_id?, revision, updated_at, state`。默认个人可见，主图须是同一作品的可见版本。`revision` 从 1 开始，所有可见变更在同一事务递增 |
| `image_version` | 版本 ID、同作品可空父 ID、动作、`batch_id?`、`output_index?`、服务器时间、规范化 `output` 和状态。普通候选从 0 编号，拆层整组编号为 0。带批次的版本按所有者、批次、输出编号唯一，不能因恢复重复创建 |
| `image_version_ref` | `version_id, role, ordinal, file_id, source_version_id?`。按版本、用途和顺序唯一。拆出底图、辅助参考、选区、栅格源、合成图、缩略图的实际文件引用，回收查此表，禁止依赖前端清单扫描 |
| `image_artwork_command` | 所有者、`request_id`、操作类型、规范化指纹、可空批次、预期父版、固定输入、结果 ID、状态。预约时写入，结果发布原子关联。非付费写入也留最小幂等记录 |
| `image_render` | `version_id, purpose, renderer_version, spec_digest, state, file_id?, width, height`。同一规格去重。缩略图、导出文件和视频适配图互不覆盖，渲染失败可单独重试 |
| `image_favorite` | 个人和版本 ID 唯一。收藏保持原有保留期，独立保存仍由 `ImageBatch.saved` 决定 |

所有表携带服务端解析的租户和操作人，关联使用复合外键或同等事务校验。主键沿用 32 位小写十六进制 ID。版本正文只追加，已提交记录不能换父版或改写原图。删除是清理内容并保留最小墓碑的例外。`primary_version_id` 不随任务完成自动跳转，未选择时列表以最新可展示结果作为临时封面，界面区分封面和主图。

按 `(tenant_id, owner_id, updated_at DESC, id DESC)` 查作品，按 `(artwork_id, created_at DESC, id DESC)` 翻版本，父版和文件反向引用单独建索引。涉及文件引用变更的操作按所有者隔离，先 `RuntimeAttachmentService.lock_owner`，再锁作品、父版和批次。事务内完成预约、发布和引用变更，模型调用、解码、存储、渲染都在事务外。两个窗口基于同一父版创作可以各自成功，不能相互覆盖。改标题、选主图和删除要求 `If-Match: "artwork-<revision>"`，缺少条件返回 428，版本过期返回 412，重新读取后由用户确认。

## 3. 命令与读取接口

以下路径以 `/api/v1` 为基址。沿用本人交互登录、`Cache-Control: private, no-store` 和 `{code,message,data}` 成功信封。预览成功直接返回 PNG。禁止 URL 携带提示词或文字内容。JSON 严格校验，未知字段拒绝，文件只接受有权引用的 runtime ID。下表示例仅列 `data`。

| 路由 | 行为 |
| --- | --- |
| `GET /image-artworks/capabilities` | 返回 `schema_versions:[1]`、`enabled`、`write`、`compose`、`text_suggestions`、`render_formats`、`max_manifest_bytes:262144` 和 `fonts:[{key,family}]`。无可用字体只做栅格编辑。未开启、协议不支持或 404 沿用一期。模型参数与额度仍看 `/models` |
| `POST /image-generations` | 可选顶层 `artwork_context`，保留旧 `request_id` 和 `image_ids`，返回 202。批次列表和详情可附 `artwork:{id,version_ids,link_state,removed_indexes?}`。`pending` 时轮询原批次。`ready` 的 `version_ids` 按候选索引对齐，拆层整组只占索引 0。未导入和已删除项均为 null，后者同时列入 `removed_indexes`，不得误开相邻候选或重新导入 |
| `POST /image-artworks/search` | 请求体 `{text?,source?,model_id?,favorite?,from?,until?,cursor?,limit?}`。时间使用 UTC 左闭右开区间。返回 `{items:[{id,title,revision,primary_version_id,cover_version_id,cover_file_id,thumbnail_file_id,version_count,updated_at}],next_cursor,refresh_available}`，只搜作品标题，时间为带时区的 ISO 8601。无预览填 null。默认 20，最大 50 |
| `GET /image-artworks/{id}` | 返回作品、ETag、版本摘要首屏。`GET /image-artworks/{id}/versions?parent_version_id=…&cursor=…` 查分支，`GET /image-artworks/{id}/versions/{vid}` 返回 JSON Schema 所示的单版本详情。批次原始指令仍单独鉴权获取 |
| `POST /image-artworks/import` | `{request_id,batch_id,output_index}`。把已独立保存的历史结果映射为根版本，每个来源批次最多建立一个作品。已有映射返回原作品和版本，拆层只能整体选择 0。无模型请求 |
| `POST /image-artworks/{id}/versions` | `{request_id,parent_version_id,operation:"compose",output}`。仅允许从同一作品的图层版保存不可变副本。服务端从父版校验磁盘原件、画布和位置，允许变更顺序、变换、可见性、透明度和受限文字。201 返回新版本，无生图批次 |
| `PATCH /image-artworks/{id}` | `{request_id,title?,primary_version_id?}` 加 If-Match，只更新传入字段。主图可清空，选层版前先生成合成图。返回新 ETag |
| `PUT /image-artworks/{id}/versions/{vid}/favorite` | `{favorite:true}` 或 false，幂等。只写当前用户偏好 |
| `GET /image-artworks/{id}/versions/{vid}/layers/{layer_id}/text-suggestion` | 仅在文字编辑时读取当前裁片的 `{text: string \| null}`。校验所有者、作品、有效版本、拆层来源与当前文件引用。无建议返回 null，背景或不可见版本返回 404。禁止将建议写入 URL、批次输出、用量或对话 |
| `POST /image-artworks/{id}/versions/{vid}/layers/{layer_id}/preview` | `{}` 预览原始裁片，`{text}` 按白名单字体试排完整替换层，均不落版本。返回 `image/png`，最长边不超过 1440，按层数分摊 2000 万像素预算 |
| `POST /image-artworks/{id}/versions/{vid}/renders` | `{request_id,purpose:"export",format:"png"}`。用途取 `thumbnail`、`export`、`video_frame`。已就绪返回 200，否则 202 返回渲染 ID。`GET /image-artworks/{id}/renders/{rid}` 返回 `{id,state,purpose,file_id,width,height,error_code}` |
| `GET /image-artworks/{id}/deletion-impact` | 可传 `version_id` 缩小范围。返回关联作品、子版、聊天、视频、待处理任务的数量与是否影响主图。不给出其他用户明细 |
| `DELETE /image-artworks/{id}` 或 `/image-artworks/{id}/versions/{vid}` | If-Match 与 `Idempotency-Key` 必填。重新核对影响并清理，返回 `{removed:true,retained_file_count}`。不顺带删除独立批次和聊天 |

### 付费写入

下例使用 B 作为底图、A 作为参考。所有 ID 仅供示意。`model_id` 必须是租户已注册的可用型号。模型只收到现有驱动允许的参数、指令和已校验素材。

```json
{
  "request_id": "studio-mask-example-01",
  "source": "studio",
  "model_id": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
  "prompt": "只调整选区内的花纹",
  "image_ids": ["00000000000000000000000000000066", "00000000000000000000000000000065"],
  "mask_file_id": "0000000000000000000000000000019a",
  "params": { "n": 1 },
  "artwork_context": {
    "schema_version": 1,
    "operation": "mask",
    "artwork_id": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
    "parent_version_id": "00000000000000000000000000000002",
    "inputs": [
      { "role": "base", "file_id": "00000000000000000000000000000066", "version_id": "00000000000000000000000000000002" },
      { "role": "reference", "file_id": "00000000000000000000000000000065", "version_id": "00000000000000000000000000000001" }
    ]
  }
}
```

1. `artwork_id=null` 申请新作品，同时要求父版为空。只有新请求在预约成功时分配作品 ID。已有作品可生成新根或选择现有父版。`inputs[].file_id` 必须逐项等于 `image_ids`。来源版本可空，声明后需匹配其单张成图或已发布的完整合成图。不能把源图、缩略图、失效链接或文字裁片冒充成品。
2. `generate` 只允许辅助参考，父版为空。`edit`、`mask`、`split` 的首项必须是唯一底图，其余只能为辅助参考。有父版时首项 `version_id` 必须等于父版。原始上传作为底图可建新根。只有 `mask` 带选区，尺寸和方向与底图一致。只有 `split` 允许启用 `params.layer_decomposition`，且恰好一张原图。对普通底图输入为 1 的拆层也要显示最多输出张数及逐张计费提示。禁止前端自行把无父版的调用补成上一版的分支。
3. [GenerationRequest.fingerprint](../../api/db/services/image_request.py) 当前对 `model_dump()` 排序后计算。升级时**只在上下文缺失或 null 时移除新字段**，其他旧默认值与空值原样保留，不能全局 `exclude_none`。有上下文时将整个规范化对象纳入指纹，数组顺序有意义。新增字段不能混进 `params`。老服务器会拒绝未知字段，能力探测失败时在提交前直接使用一期，禁止在超时后删字段自动重发。
4. [预约](../../api/db/services/image_generation_service.py) 在同一个人和租户下先查相同请求 ID。相同指纹重放返回原批次和映射，同 ID 异指纹、已删除或跨操作重用返回 409。命中重放时不重新做版本条件更新，不产生新任务。通过所有校验后才写预约和输入引用。保留现有每人每租户 3 个活跃批次的保护，满额返回 429。
5. 生图任务先保存私有文件，再在发布事务里写成功批次、版本、引用与 `link_state=ready`。付费结果已存好而作品关联暂不可用时，保留可读取的成功批次和持久化的 `pending` 修复记录，按唯一键只重试关联，永久不兼容标记 `degraded`。`queued/running` 只查原批次。`unknown`、已扣费未交付、上游响应丢失均禁止自动下单。账本按原批次统计，候选与图层行不再重复累加。
6. 400/422 指向具体无效字段。401 或 403 对应登录或接口范围，跨所有者、不可见、已删除资源统一 404。409 表示请求冲突、资源忙或必须先独立保存。413 表示载荷超限。对外只返回稳定错误码与受限字段路径，禁止回显提供商原文、密钥、原始请求体和地址。

### 保存排版

用 [E 的完整清单](versions.example.json) 作为样例。取最后一项的 `parent_version_id`、`operation` 和整个 `output`，加上新的 `request_id`（例如 `studio-compose-example-01`），即得到可校验的请求体。发往 S 所属作品的 `POST /image-artworks/{id}/versions`。版本 ID、时间和原生图批次由服务端管理，客户端不能传模型或计费参数。服务端按 `layer_id` 从 S 逐项核对栅格源、尺寸、初始位置，V1 要求集合不变。隐藏使用 `visible=false`，重排不能替换底图。校验失败保留本地草稿和父版。

同 ID 同内容重放返回原版本。新请求在父版上追加子版且不移动主图，另一窗口对同一父版保存时形成并列分支。成功后用户可以另行请求导出或设为主图，渲染失败只重试导出。该命令不调用生图供应商。

## 4. 图层坐标与渲染

`output.kind` 取三种互斥值。`flat` 引用一个实际文件。`layers` 保存完整画布和顺序。`files` 保留整个拆层结果的文件 ID 及不能安全叠放的原因。旧拆层缺位置、越界、重复深度、源文件不完整时采用 `files`。不推测位置或顺序，不自动调用模型补图。第一期已有 `images[].layer` 时也需重验整组。

**规范坐标** 使用应用 EXIF 方向后的输出背景图像素，原点在左上，向右为 x 正向，向下为 y 正向。`bounds = [left, top, right, bottom]` 表示左闭右开、上闭下开，要求 `0 ≤ left < right ≤ width` 和 `0 ≤ top < bottom ≤ height`。背景深度 0 唯一，覆盖全画布。`z_index` 只表示绘制顺序，不能用作层身份，子版保留稳定的 `layer_id`。存在间隔也按深度升序，不按响应数组下标绘制。 拆层发布时确定数组的原件顺序。保存排版时按父版的 `layer_id` 顺序写回，前端据此给未命名图层编号。显示栈和最终合成始终按 `z_index` 排序。

| 本次实际几何 | 原文件宽 × 高 | 输出画布位置 | 绘制宽 × 高 |
| --- | --- | --- | --- |
| 背景 z0 | 1024 × 1024 | (0, 0) | 1024 × 1024 |
| 杯子 z1 | 1183 × 886 | (127, 357) | 877 × 657 |
| 标题 z2 | 1722 × 609 | (157, 0) | 710 × 251 |

[方舟图层拆分](https://docs.volcengine.com/docs/ark/image-generation-api?lang=zh) 返回的裁片大小与画布占位可不同。将原文件完整缩放到目标矩形，不能按图片自然大小铺开，也不能再次裁剪。整画布 RGBA 文件的目标矩形就是整幅背景。仅在适配器明示坐标域时转换归一化值，例如 0 至 1000 的坐标分别乘输出宽高再除 1000，起点向下取整、终点向上取整，转换前后都检查范围。不得靠数值大小猜坐标域。上表能验证复位规则；生成模型可能重建背景、移除阴影，不能承诺与拆层前逐像素相同。

**绘制顺序** 按目标矩形得到中心点 c 和宽高。先将栅格或内联文字布局到矩形，再以 c 为中心沿本地轴缩放、顺时针旋转，最后按画布像素平移。即 `p' = c + (dx,dy) + R(rotate_deg) × S(scale_x,scale_y) × (p-c)`。保留小数到采样，裁到最终画布。透明度与像素 alpha 相乘，sRGB，按 source-over 叠放。初始变换为 `(0,0,1,1,0)`。背景可隐藏但不能替换原件或变换。服务端导出锁定渲染器、字体版本和采样策略，预览只缩放显示。撤销在内存栈内，保存改动追加 `compose` 子版，不覆写任何文件，不请求模型。

**文字与安全** 初次只展示裁片。[私有建议](../../api/db/services/artwork_suggestions.py)仅适用于明确开启识别的火山方舟 Studio 拆层。只取非背景层的 `text_recognition.text`，保留换行，拒绝控制字符、标记和资源链接，忽略厂商给出的字体、样式、原始响应。纯文本按裁片文件 ID 放入拆层命令的受限结果字段，每层最多 4096 字符，每批合计 16384 字符。子版按原件引用读取，不另复制。删除原拆层版本、来源批次或整个作品时移除建议。旧图不会补跑识别。用户手填或主动点选建议，先比较原裁片和服务端预览，确认后将整层设为 `mode=text`。这是整层替换，混在同一裁片的非文字图案也会隐藏。字体只接受本地白名单的版本键，示例键为占位。字体不可用、缺字或溢出时提示并保留栅格层。`text` 使用显式换行，水平按 `align` 对齐，行框整体垂直居中，按指定行高排版。换回 `raster` 时不渲染文字，清单去掉 `text`。不执行 HTML、SVG、外链资源、任意 CSS、脚本或上传的字体文件。不把文字清单和私有元数据附加到聊天、分享或用量事件。

**服务端约束** [请求层](../../api/apps/services/artwork_http.py)对作品写入限制整个 JSON 请求为 256 KiB，对生图写入限制为 1 MiB。Pydantic 严格校验后按父版和文件做交叉核对。最多 100 层，每边 32768 像素，画布与单个栅格各 3600 万像素，源文件累计 1.28 亿像素。每层最多 4096 字符，整版 16384 字符。拒绝非有限数、非法控制字符、重复 ID 或深度。源文件总计上限 128 MiB，PNG 输出上限 64 MiB。合成器检查 MIME、尺寸、方向和权限，逐层解码，在层间检查 45 秒预算。变换不能改变源文件 ID、源尺寸或初始边界。缺位置、越界和超出预算时优先保留可下载文件。

一期客户端仅对几何齐全且最多 12 张、累计不超过 3200 万像素和 32 MiB 的集合按需加载叠放预览。它不持久化显隐选择。当前上限便于控制同时解码量，不能当作模型最大输出数。作品编辑器独立按服务端预算加载私有图层预览，导出使用保留的原件。

## 5. 查询、删除与交接

- 作品搜索使用绑定所有者、过滤条件、排序和快照截止时间的不透明游标。翻页按 `updated_at,id` 严格降序并去重。顺序或过滤条件变化重置游标。更新导致跨页移动时提示刷新。摘要仅含短标题和私有标识，批次描述在授权详情内读取。按租户、用户、查询条件隔离缓存，切换时中止旧请求并释放浏览器对象 URL。每次取图重新验证来源引用与访问范围，列表不预取整批原图。
- 渲染结果按照版本和用途单独授权。主图与视频只能选择明确版本的 `flat.file_id` 或 `render.state=ready` 的完整合成图。`files` 不提供自动主图。按[视频首帧校验](../../api/media/video_frames.py)单独生成适配副本，转入短片页后仍需用户提交。复用为选区底图时绑定实际合成文件的方向与尺寸，换底图清除旧选区。
- 仅允许独立保存的批次成为持久版本。应用助手临时结果先让用户明确执行旧接口的独立保存，再允许导入。收藏不能延长临时文件期限。已有的聊天内容和撤销分享行为不改变。
- 文件清理先扩展 [RuntimeAttachmentService](../../api/db/services/runtime_attachment_service.py) 的反向引用检查，覆盖版本、在途命令、缩略图和渲染副本，再开放任何写入口。删除批次在 `retire_batch` 清空前取出受影响文件。独立版本可保留已确认的文件引用，不复活已删提示词、调用参数或 OCR 建议。聊天、视频、Agent 或其他版本仍需的字节不能物理删除。删除版本不会清除独立批次，删除作品前明确告知用户两个入口的影响。
- 有子版的父版只保留不可点击的关系墓碑。后续独立版本的现存必要文件继续可读，隐藏父版正文和被撤销的输入信息。删除主图先要求选择替代或明确清空。等待发布中的父版或作品禁止删除，返回 409。清理时在所有者锁内重新查引用，提交后再回收无人引用的文件，失败放入可重复的清理队列。已删除请求 ID 继续阻断付费重放。

## 6. 发布顺序与验收

[配置项](../../common/app_config.py) `image_artwork.read`、`image_artwork.write`、`image_artwork.render` 均为空集合时关闭。值为租户 ID 列表或逗号分隔字符串。`*` 为全部租户。环境变量依次为 `MULTIRAG_IMAGE_ARTWORK__READ`、`MULTIRAG_IMAGE_ARTWORK__WRITE`、`MULTIRAG_IMAGE_ARTWORK__RENDER`。写入取读写交集，合成和导出要求三项同时允许。回收保护和已付费批次补关联独立于这些开关。迁移 `fa7298cbe416 → da679b141f03` 仅增加六张表及其索引和外键，任一新表非空时禁止降级。

1. **只读兼容**。迁移先加空表、索引与外键，先部署会识别新增文件引用的清理服务。所有实例升级前关闭写开关。旧 `/image-generations` 请求和响应保留。按租户开启作品读取，历史导入按批次和候选唯一键重复执行，只读来源，无付费副作用。无法确认的父关系保持为空。
2. **版本写入**。先开放作品、独立保存与指定父版，观察预约到发布的延迟、待关联记录数量、同 ID 冲突和 orphan 文件计数。告警按租户聚合，不记录描述、OCR、原图、私有 URL 或密钥。不将首轮耗时当成容量承诺。
3. **图层与导出**。在已验证的硬件上开放合成。任务保存在 `image_render`，API 进程每次最多执行两份。按版本、用途、渲染器和规格去重。[恢复循环](../../api/db/services/artwork_recovery.py)补做关联和清理，捡起队列中或租约已过期的渲染。过滤已暂停租户后再取任务。只重试未完成的本地工作。
4. **回退**。关闭写入和渲染入口，保留已发布版本的只读与回收保护。先处理在途作业和孤立关联，再考虑回滚代码。已有版本引用时不能直接回滚到不了解新引用的清理程序，也不能删除新表。

| 必须覆盖的情形 | 预期结果 |
| --- | --- |
| A、B 同轮，C 和 D 从 B 分支 | 一次初始预约，两个候选版本，C 的辅助 A 不出现在父链里。选主图后刷新仍保留两个分支 |
| 请求重放、跨版本与跨动作 | 旧指纹不漂移，相同 ID 同内容只调用一次。父版或参考顺序改变后沿用同 ID 为 409 |
| 并发写入 | 两个新子版均存在。使用旧 ETag 更换主图返回 412。删除与发布竞争不产生孤立文件 |
| 旧数据与损坏提示 | 缺位置、重复深度、越界、恶意样式不进入可编辑清单。文件可读时仍能逐个下载 |
| 几何与文字 | 使用已知栅格和矩形核对像素、层序、旋转中心、裁边和 alpha。改字、撤销、显隐、导出产生 0 次生图请求 |
| 交付中断 | 上游成功但关联失败仅补关联。未知终态无自动再生成。渲染失败不改原版或已选主图 |
| 权限和清理 | 换租户、换用户、跨作品伪造父版、撤销访问后的缩略图均不得泄漏。删除对话、批次和版本后检查文件是否仍被合法引用 |
| 视频与旧客户端 | 传递指定成品，不能误选文字裁片。旧 Web 仍能读批次、保存和删除，聊天消息保持原附件字段 |

```sh
uv run --no-sync pytest -q tests/unit/test_image_artwork_protocol.py tests/unit/test_artwork_pixels.py
REQUIRE_SERVICES=1 make integration TESTS="tests/integration/test_image_artworks.py tests/integration/test_image_generation_http.py tests/integration/test_image_usage.py tests/integration/test_document_image_http.py"
```
