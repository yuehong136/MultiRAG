# Cairvo Studio · 创作平台与镜头试拍

**换机开发从[Windows 与 Claude Code 交接](WINDOWS-HANDOFF.md)开始。** Web 对应入口为 `src/pages/creative/CONTINUE.md`。

[进度与后续计划](ROADMAP.md)汇总绘画一期至 3.3B、Studio P0 至 P10A、P8 工作包、P10B 首个可交付切片及 P11 至 P13 的验收方向。

[2026-12-23 合并前检查](INTEGRATION-20261223.md)记录两仓候选、补丁等价性和后端迁移分叉，供合并人按实际提交复核。

## 分期合同

P0 / P1 的项目、分支、预览与版本从[项目协议](../../api/media/studio_protocol.py)、[存储](../../api/db/services/studio_store.py)和[项目 HTTP 回归](../../tests/integration/test_creative_projects.py)进入。下方为 P2 试拍合同及后续各期入口。

[P3 场次、对白与执行回执](./P3.md)说明跨场编辑、按场预览、审稿和配音所需的额外配置及恢复规则。

[P4 分支协作、审片与剪辑回传](./P4.md)说明编辑锁、访客权限、发布证明、交接清单、Blender 及 OpenUSD 的验收边界。

[P5 可复用技能与试拍授权](./P5.md)说明技能版本、团队权限、模型重绑、逐帧运镜与离线工具。

[P6 项目级创作 Agent](./P6.md)说明多镜规划、可选缩略帧、批次审批、断点恢复与候选合并。

[P7 跨场导演与画面复核](./P7.md)说明长片设定、自动试剪、候选抽帧证据和角色分层样片。

[P8 对话试剪和任务恢复](P8.md)记录已交付的接口。后续工作见[跨应用技能与创作执行计划](../skills/P8-SKILLS-HARNESS.md)。

[P9 三维片场、角色与 Blender 交付](P9.md)说明技能、受控执行、工程交换和分层画板。[版本与验收记录](P9-EVIDENCE.md)区分上游原版、本地移植及实际验证范围。

[P10A 动作、重定向与接触](P10A.md)说明部署本机步态模型、曲线迁移、足底与掌心约束及中断恢复。[《岚》验收记录](P10A-EVIDENCE.md)列出实际运行的版本、复验方法和限制。

[P10B 同镜两版表演](P10B-PLAN.md)说明两版怎样共用机位和脚步、怎样只采纳选中的一版。也说明一句话怎样只调用一次模型就得到两版。[提前停步](P10B-STOP.md)说明角色怎样在镜头中途站定，再用剩下的时间表演。实测见[验收记录](P10B-EVIDENCE.md)。[参考表演与动捕](P10B-MOCAP.md)说明 BVH 怎样只接管一只手臂或一段时间，这部分已实现；从视频取动作还是方案，尚未实施。

[P11 换面料与局部重绘](P11-PLAN.md)是待确认的方案，附可行性实验。

## P2 镜头与图层试拍

`studio-shoot/1` 把一次授权绑定到一个已保存版本的一处画面。试拍只产生项目素材、回执或文字建议。采用与保存沿用项目的预览和版本协议，执行器没有改动剪辑的权力。接口定义见 [creative_api.py](../../api/apps/restful_apis/creative_api.py)，参数见 [studio_direction.py](../../api/media/studio_direction.py)。

### 启用与回退

[迁移 e5428c4716af](../../configs/alembic/versions/e5428c4716af_studio_shoots.py) 继承 `8ca1f0d2b619`，只新增 `usr_ai.t_ai_studio_shoot`、近期记录与活跃任务索引、项目内预检及审批幂等约束。无回填。有回执时降级会被拒绝。需要暂停时先撤掉对应能力，保留回执以便核对已发出的请求。

在 [CreativeStudioConfig](../../common/app_config.py) 里按租户开放项目和助手。以下为字段示意，替换为实际租户和租户模型注册行的 ID。默认列表为空。只填本实例上已验证的组合。

```yaml
creative_studio:
  enabled: ["<tenant-id>"]
  planner: ["<tenant-id>"]
  trial_models:
    "<chat-registration-id>": ["ideas"]
    "<image-registration-id>": ["whole", "mask", "markup"]
    "<second-image-registration-id>": ["whole"]
```

- 目录取租户所有权、模型类型、供应商适配能力、注册行许可和启用状态的交集。`ideas` 另查规划权限。按注册行控制可以隔离同名模型的不同实例。用户密钥留在服务端。
- `frame`、`camera`、`layout` 走本地媒体处理。模型调用数为零。项目可通过 `POST /projects/{project_id}/samples/windward` 和独立幂等键复制[示例图](../../api/media/windward/README.md)，每次传入 `index`（0–2）和 `name`。
- 视频的 `first`、`pair`、`references` 分别开放。先确认实例已经开通，再用独立的短片核实对应角色、返回任务号、取回结果和用量。模型出现在公开目录不代表有推理权限。未验收的角色保持关闭。新增模型时同步核对[适配器](../../api/db/services/studio_adapters.py)的价表、输入约束和响应解析。

### 请求与执行

路径前缀为 `/api/v1/creative`。下表的 `P` 表示 `/projects/{project_id}`，`R` 表示 `P/shoots/{shoot_id}`。所有项目读写都受租户和所有者约束。

| 调用 | 可见结果和约束 |
| --- | --- |
| `GET /shoots` | 已验证的模型角色和本版上限。 |
| `GET P/revisions/{revision_id}/frames/{target_id}?frame=…` | 按旧版或当前版本取指定位置的取景帧，按项目权限读取。 |
| `POST P/shoots` | 201。预检方向、项目素材、锁、选区、次数、价格和版本，返回 15 分钟有效的范围与证明。此步不发模型请求。 |
| `POST R/approve` | 202。原方向、证明、次数、币种、估算预算及同意项一致后才入队。项目至多一个活跃任务，租户至多四个。 |
| `GET P/shoots?branch_id=…`、`GET R` | 当前分支最近 32 条已批准回执及关联项目素材，活跃任务优先。单条读取不暴露供应商任务号或私有地址。 |
| `POST R/stop` | 停止未发送项。不能承诺取消已经发生的模型计费。 |
| `POST R/collect` | 仅接受 `recoverable`。只轮询既有任务或重做项目内复制，不能再次提交推理。 |

预检和审批各使用独立的 `Idempotency-Key` 及 `If-Match: "<revision-id>"`。同键同内容返回原回执。重复点击、并发审批、过期、同键改参、旧版和模型注册变化都有独立检查。`412` 后读取当前版本再选择范围。已发出的重复请求无法证明结果时需要明确核对上次状态。

[回执](../../api/db/services/studio_shoots.py)记录指纹、几何位置、可编辑标题、角色、状态和可用的计量。自由输入的要求与逐项标注说明只用于当前请求，回执不保存其明文。助手的方向建议作为结果保留。图片精修发送选定的完整画面、选用的参考和必要指令。局部遮罩限定修改范围，不能代替素材脱敏。`ideas` 只收到文字、语言和适用时的时长。

[执行器](../../api/db/services/studio_runner.py)由 API 后台任务启动。[租约](../../api/db/services/studio_lease.py)在处理媒体后、实际提交前复核权限、当前版本、授权期限和报价计划。每个候选在出站前先登记已提交状态。进程中断时，尚未发出的候选不会自动补发。已持有任务号或暂存文件的结果可以取回，无法证明出站结果时标记 `uncertain`。先查供应商记录，再决定是否另行授权。已完成候选可独立使用。

### 金额与媒体

- 金额以各币种百万分之一为单位。`max_calls` 硬限制提交次数。`budget_micros` 限制审批时接受的估算，不能限制供应商最终账单。`metered`、`unknown` 分别要求用量同意和未知价格同意。两币种分列，缺价不算零。回执 `submitted` 是保守的发送标记，不证明成功收费。
- [方舟定价](https://docs.volcengine.com/docs/ark/model-pricing?lang=zh)按快照维护。视频按分辨率、整秒时长和每秒 24 帧预估，回收后有计量才给出结果估算。重新核价后再开放新型号。模型支持边界见[视频生成说明](https://docs.volcengine.com/docs/ark/video-generation-tutorial?lang=zh)。
- [画面处理](../../api/media/studio_footage.py)按镜内整数帧 `[start, end)` 工作，最长 288 帧。取帧为单帧，运镜使用 2–8 个包含首末帧的关键帧。精修和本地排版最多四版。视频一次一条，时长向上取整且至少 4 秒，回收后适配选中时段，不移动后续镜头。视频首尾帧和多参考互斥，方形素材不能发起片段生成。
- 静帧与运动画面不同。视频上固定的遮罩按屏幕位置合成，未跟踪物体。静态补丁不会凭空产生物体运动。保留原声和相邻剪辑，输出重新编码可能改变像素。严格的保护区逐像素检查适用于无损静帧。

### 复验

使用独立测试库和存储，按[本仓测试约定](../../tests/README.md)准备 PostgreSQL、对象存储与 FFmpeg。以下测试以受控供应商响应覆盖计量、超时和恢复，不能据此开放真实模型。

```sh
uv run --no-sync pytest -q tests/unit/test_studio_*.py tests/unit/test_video_providers.py tests/unit/test_native_image_providers.py
make integration TESTS='tests/integration/test_creative_projects.py tests/integration/test_creative_assets.py tests/integration/test_creative_jobs.py tests/integration/test_studio_shoots.py tests/integration/test_studio_shoot_migration.py -q'
```

[HTTP 验收](../../tests/integration/test_studio_shoots.py)包含两个窗口并发审批、批次中撤权、重取、复制失败、租约过期和未知结果。验真实模型时另记调用次数、成功或拒绝、是否有任务号、计量、独立素材读回及保护区差异。只保留脱敏记录。
