# 《岚》动作验收 · 2026-12-23 UTC

[P10A 使用与部署](P10A.md) · [P9 引擎集成](P9-EVIDENCE.md)

本机开发验收，未发布。本文保留方法、外部版本和可复核数字。模型请求、私有标识、用户数据、二进制工程和权重均未放入仓库。所有时间码按 24 fps、从 0 开始的镜内帧解释。

## 产品与实现选择

下列产品只查阅当日公开页面。入口、账户权限、接口及输出格式以厂商实际开放为准。

| 参考 | 影响本期的设计 |
| --- | --- |
| [即梦导演台](https://jimeng.jianying.com/tutorials/drama-studio/director)、[更新](https://jimeng.jianying.com/tutorials/changelog) | 将角色、空间、位移和机位分开处理。对齐步态时保留石台的位置，局部改动作时保留摄影。 |
| [TapNow 更新日志](https://docs.tapnow.ai/zh/docs/changelog)、[LibTV](https://www.libtv.com/) | 在画面中评审并单独收藏动作，有意保留原镜。LibTV 的公开案例用来观察交付形态，未据此推断骨架或工程导出能力。 |
| [Cascadeur 2026.3](https://cascadeur.com/blog/view/cascadeur-2026-3-mcp-facial-animation-creature-animation)、[动作生成](https://cascadeur.com/help/category/321) | 把动作提案、手改、接触检查和再试演组成一次可撤销的编辑。未接入 Cascadeur 客户端或云服务。 |
| [Epic IK Retargeter](https://dev.epicgames.com/documentation/en-us/unreal-engine/fix-foot-sliding-with-ik-retargeter-in-unreal-engine) | 参考足部速度和支撑段的关系。分别测踝部目标与蒙皮后的鞋底。没有运行 Unreal。 |
| [Runway 中的可灵 3.0 动作控制](https://help.runwayml.com/hc/en-us/articles/50280558448147-Creating-with-Kling-3-0-Motion-Control) | 对照动作参考与人物参考分离的交互。本期可导入 BVH，视频动捕和外部视频生成未接入。 |

### 上游快照和运行版本

按默认分支实际提交与正式发布分开记录。本次复查 Git HEAD、PyPI、npm 和模型索引，具体安装由锁文件与摘要决定。后来主干可能已变化。

- [NVIDIA Kimodo 约束实现](https://github.com/nv-tlabs/kimodo/blob/e1c219c99b4b94ba48be1fb6a1cbc64ecee4c954/kimodo/constraints.py)、[加载器](https://github.com/nv-tlabs/kimodo/blob/e1c219c99b4b94ba48be1fb6a1cbc64ecee4c954/kimodo/model/load_model.py)、[BVH 导出](https://github.com/nv-tlabs/kimodo/blob/e1c219c99b4b94ba48be1fb6a1cbc64ecee4c954/kimodo/exports/bvh.py)均基于 `e1c219c99b4b`。使用 [SOMA-RP v1.2](https://huggingface.co/nvidia/Kimodo-SOMA-RP-v1.2/tree/0e3c89024d896064b6851201373f7834784a386b)，权重 SHA-256 为 `fdcef624140a12c0a4840192ce0b75cafb4e73228a893da3864b4a990d3e919e`。代码许可证与模型许可分别核对。安装器仅对上游运动学函数移除两个旧的 TorchScript 装饰器，保留函数实现。CPU 推理使用 torch 2.16.0、Transformers 5.27.1、safetensors 0.8.0。
- [社区 Kimodo MCP](https://github.com/jon-jc/kimodo-mcp/tree/3afd7934c2ef9f1b0b8490f06e5334dd0e55fbd3)与[腾讯混元动作](https://github.com/Tencent-Hunyuan/HY-Motion-1.0/tree/c71ea6c694d8f221c742ff435d9447fa88f91707)用于评估其他动作入口。没有运行这两个项目的权重或服务。Studio 使用项目授权的私有 MCP 和官方 Kimodo 数值采样。
- [Three.js BVHLoader](https://github.com/mrdoob/three.js/blob/bdbc3bb47380565aeb279e17f5d084b889d14cbf/examples/jsm/loaders/BVHLoader.js)对照 dev 的解析和骨架生成逻辑，Web 使用 three 与 @types/three 0.188.0。先检验结构、命名和采样规模，再由加载器与 AnimationMixer 做正向运动学。
- [FastMCP 工具分发](https://github.com/PrefectHQ/fastmcp/blob/70442dc2479a8005907614c565c34decdacf7330/fastmcp_slim/fastmcp/server/server.py)、[MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk/tree/528341bdd3b0a60b68823050865b18243e6c49ac)对照主干。实际版本为 FastMCP 4.2.11、mcp 和 mcp-types 2.4.1、OpenAI Python 3.76.1。使用单次授权的工具发现、结构化输入、进度通知与应用级任务恢复。
- [Blender Lab](https://projects.blender.org/lab/blender_mcp/commit/dbbf836ad4b1025f14a2b3b504c43903f39e0b04)当前主干 `dbbf836ad4b1`。实际执行使用 [P9 的 SDK 2 入口移植](../../agent/sandbox/production/install_lab.py)，bpy 5.3.1。Lab stdio 和私有 socketpair 运行，发现 26 个工具，协议为 `2026-07-28`。模型无法直接访问代码执行工具。这次没有把实验性上游服务原样公开给用户。

## 真实验证顺序

1. 在内置浏览器的私有项目安装、激活 `grounded-acting@1.0.0`，与另外两份已授权指导一起提供。共 6 次真实 `gpt-5.4-mini` 规划，均选中该指导。对应工具从 `skills/list → skills/get → resources/read → tools/list → inspect_scene` 后的可用集合选择。合计 28,397 tokens，按当时 LiteLLM 价表估算 0.024564 美元，供应商账单为准。该数字仅计 GPT 规划。
2. 先试走位，发现眼神和道具方向不一致。修正解剖侧和视线后重做。采纳的走位以右脚开始，向前 80 cm，4 个落步。真实 Kimodo 产生 150 个 30 fps 采样，映射为 120 个 24 fps 镜内帧。使用种子 `756425908`。在另一个空目录用本机缓存的锁定依赖、Git 和权重重新安装两次，受限子进程重算，坐标摘要同为 `bd1061674375e1d6f8930ec6b128aa39e471cf41d30d7118805af38c79f51fd7`。相同任务再次读取缓存，文件修改时间未变。
3. 第二镜首次规划把原地抓取理解为再次走近。保留失败案例，放弃候选，加入宿主钉选动作和触碰帧。以 `collect` 和第 32 帧重试，确认 `compose_movement` 返回原地拾取。针对镜内 `[24,48)` 单独调用 `retime_grasp`，触碰 32→38，托起 37→43。四条项目动作随版本保存。
4. 正常版本上另做恢复演练。只中断本机推理子进程，刷新后由页面继续同一任务。前后均为 6,199 tokens、同一笔预估用量，未二次调用 GPT。该恢复提案直接带 `plan_id` 发起 120 帧试渲染，通过真实 Lab 执行，未替换成片。隔离 HTTP 测试还检查了有且只有一次模型派发。
5. 最终副本采用校准后的鞋底求解。两镜从已保存的表演重新确认精渲，未复用旧的 `plan_id`。逐一核对候选批准摘要、保存版本和工程内源动作，均一致。两次精渲经 `build_character / animate_scene / render_frames / export_scene`，用 Cycles 输出 960×540。采用后从网页打包并下载全片和工程。整片真实播放经过切点并停在 `00:00:09:23`。
6. 在隔离环境把原始抓取候选按同一引擎、指导、素材和质量重新渲染。逐帧比较两套原生工程和两套 GLB 的 56 骨、根、道具、相机位置与焦距。基础曲线和足印不变，局部层包含左臂及手部 8 条轨道。第 25–46 帧共 22 帧有差异，限于左臂、手指、星仪和随附光源。光强不变。镜内其余 98 帧相同，掌心最大位移约 131.11 mm，星仪约 96.56 mm。视频另做四分之一速并排对照。
7. 用官方导出的两份独立 BVH 在 Three.js 读取 17 个目标关节的采样，实测 150 帧采样。内置浏览器用其中一份裁切 15–134、终点对齐并试演。源 61 对应镜内 46，源 134 对应 119。支持试演、采纳、仅收藏和撤销。原 BVH 属于另外一次受控采样，未替换成片步态。

## 成片与读回

| 检查 | 结果 |
| --- | --- |
| 工程与剪辑 | ZIP 内 21 个校验条目通过，影片逐字节一致。两镜各 120 帧，OTIO 切点为第 120 帧。10 秒 H.264，未配音。 |
| Blender 与 GLB | 每镜 56 骨、21 个蒙皮部件，GLB 各有一个动画，分别有 170、172 通道。逐帧检查髋、踝、肘、膝、手腕、掌心及星仪等八个点，和视口数值的峰值差分别小于 0.003、0.004 mm。 |
| 支撑 | 第一镜左脚支撑 93 帧，右脚 95 帧，第二镜双脚各 120 帧。另用重开的工程逐帧测量鞋底，支撑段内最大水平滑移约 0.00236 mm，地面偏差小于 0.001 mm。两种格式的切点两侧，所有骨骼头和道具中心的位置差为零。 |
| 手与道具 | 托起时使用悬浮定位。掌心交接 6 帧最大目标误差 0.0003 mm，最终两镜的网格检查未发现星仪与角色相交。只在整数帧比较，未做连续碰撞或逐指动力学。 |
| 证据可追溯 | 点击第一镜左脚滑移，定位第 86 帧、选中第二段支撑。第二镜掌心定位第 42 帧。触碰改成 39 后旧的实测回执失效，撤销恢复第 38 帧和原证据。 |
| OpenUSD | 通过 pxr 读回 Z 轴向上、米制、24 fps。最终工程和独立打包结果按实际数值对照，13,440 个关节变换、240 个相机变换与焦距一致。不同容器的字节不要求相等。 |

这些误差限于本次角色、约束、工程与离散采样，不能推断其他人物都能达到相同精度，也不代表动作自然度评分。

## 验证边界

- 后端定向 158 项、SDK 相关 44 项、隔离 HTTP 11 项通过。原版抓取的独立精渲 HTTP 复验另通过一次。后端全局 `uv pip check` 仍有与基线一致的 8 项非本期依赖冲突。推理和渲染环境独立检查通过。
- Web 最后一次布局修正后，Studio 61 个文件、294 项测试、构建、体积/样式/分块检查和生产浏览器测试通过。此前全量测试在含并行韩语统计更新的本机快照通过。独立干净提交与 P9 基线均复现既有韩语聊天计数断言失败，不将其算作干净提交全量通过。
- 本机实例启用，复用 P9 数据库。未运行远程 CI、外部视频生成、动捕、表情、布料、跨硬件一致性或生产部署。
