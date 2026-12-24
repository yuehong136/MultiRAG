# P10B 前置补验记录 · 2026-12-24

[方案](P10B-PLAN.md) · [P10A 证据](P10A-EVIDENCE.md)

本机开发验收，未发布，未推送。补验只读取代码，没有修改两个仓库的实现。

## 环境

| 项目 | 实际值 |
| --- | --- |
| 后端 / Web | `da68c221a` / `030f0e79`（本机站点构建自同一提交） |
| 机器 | i7-10700K，WSL2 分给 16 线程、31 GB，内核 6.18.58.1，CPU 渲染与推理 |
| 引擎 | bpy 5.3.1，Blender Lab `dbbf836ad4b1`，Kimodo SOMA-RP v1.2，bwrap 沙箱未放宽 |
| 交换库 | OpenUSD 0.26.11，OpenTimelineIO 0.18.1 |
| 隔离 | 引擎的三份副本、独立数据库、存储桶、Redis 库、API（18123）和站点（15173）、新建测试账号。正式项目、业务库和正式引擎未触碰 |

隔离实例没有登记规划模型，所以没有发生付费调用。

## 结果

| 检查 | 结果 |
| --- | --- |
| Blender Lab 自检 | 通过。56 骨、69,240 顶点、26 个工具 |
| USD/OTIO 交付包集成测试 | 1 项通过，175 秒。含校验和、`Edit.otio`、剪切点、换装、中断后继续 |
| 真实 MCP 渲染与恢复、推拉镜头批准 | 2 项通过，227 秒 |
| 鞋底实测、备用技能与角色、抓取范围 | 3 项通过，325 秒。规划模型为测试替身 |
| 片场相关单测 | 164 项通过，59 秒 |
| 走位单测，含真实 Kimodo 采样与防篡改 | 11 项通过，38 秒 |
| 走位中断后继续，不二次调用 GPT | 1 项通过，74 秒。采样真实，规划模型为测试替身 |
| 「拾星 · 双镜练习」页面回归 | 通过，见下节 |
| 两镜工程包独立打开 | 通过，见「两镜工程包」 |

**采样超时。** 最后两行走位测试此前在机器有其他负载时失败过共 4 次，都是单次采样超过 60 秒上限。确认没有其他测试在跑后重跑，全部通过。没有修改上限或断言。这说明 P10B 需要逐版恢复。

### 命令

在 WSL 引擎副本上执行，`$ROOT` 是引擎目录：

```sh
python -m tests.manual.studio_lab_probe "$ROOT"
export STUDIO_KIMODO_ROOT="$ROOT" STUDIO_BLENDER_ROOT="$ROOT" STUDIO_TEST_INTERCHANGE=1 REQUIRE_SERVICES=1 INTEGRATION_NO_TESTCONTAINERS=1
T=tests/integration/test_studio_production.py
python scripts/run_integration.py --workers 0 -- -rs $T::test_adopted_scene_package
python scripts/run_integration.py --workers 0 -- -rs $T::test_real_mcp_render_and_resume $T::test_dolly_approval_uses_verified_fitted_path
python scripts/run_integration.py --workers 0 -- -rs $T::test_measured_sole_height_and_slide_without_a_prop $T::test_alternate_skill_and_profile $T::test_scoped_grasp_mcp_plan
python scripts/run_integration.py --workers 0 -- -rs $T::test_local_gait_resume_and_no_second_gpt_dispatch
python -m pytest -q -rs tests/unit/test_studio_locomotion.py
```

## 「拾星 · 双镜练习」

在内置浏览器中登录隔离站点，从空项目开始：

1. 一键加入练习片：「观星台·停步」「拾星·托起」各 120 帧。第 2 镜触碰第 32 帧、托起第 37 帧。存为第 2 版。
2. 在接触编辑里把触碰改到 38、托起改到 43，存为第 3 版，刷新后仍是第 3 版。
3. 逐项比对两个版本：第 1 镜 46 条轨完全相同。第 2 镜只有触碰、托起两个数值不同，44 条轨（含机位）和脚步完全相同。
4. 用现有的「参考版本」并排看第 2、3 版，同一时钟，第 35 帧手位不同，机位和脚相同。
5. 两镜各渲染 120 帧，采纳回剪辑，存版并交付工程包。

预设由确定性算法生成，**不能证明 Kimodo 或 GPT 的动作质量**。

## 两镜工程包

从页面交付的真实工程包（32,294,690 字节，SHA-256 `3f5fd72972cb97312e9af8eee4c1cb832b61d18da41981a75c4fcc196f7d0bcd`），用独立脚本打开，不经过产品自己的校验代码：

| 文件 | 核对结果 |
| --- | --- |
| `Checksums.json` | 21 个文件全部列出，摘要全部一致 |
| `Edit.otio` | 24 fps，240 帧，一条视频轨两个片段。第 2 镜从第 120 帧开始，引用的 `S01/Scene.mp4`、`S02/Scene.mp4` 都在包内 |
| `Sequence.usda` | Z 轴向上，米制，24 fps，第 1 至 240 帧。5 个图层全部在包内，无未解析引用，无合成错误。两套 56 关节骨架，两台相机各显示 120 帧 |
| `S01/Scene.blend`、`S02/Scene.blend` | bpy 5.3.1 打开，各 120 帧、56 骨、21 个蒙皮部件、69,240 顶点，无缺失文件 |
| `S01/Scene.glb`、`S02/Scene.glb` | 导入空场景后与 `Scene.blend` 逐帧比 56 骨：最大差 0.0037、0.0026 mm，机位一致 |
| USD 与 Blender | 两镜共 13,440 个关节位置，最大差 0.0053 mm，机位一致 |
| 切点 | 第 1 镜末帧与第 2 镜首帧的骨骼位置差为 0 |
| `Film.mp4` | H.264，672×378，24 fps，解码 240 帧 |
| 与版本对照 | 两镜 `performance.json` 与第 4 版一致，也与渲染前的第 3 版一致 |

Blender 渲染时的检查：两镜各 120 帧，未见道具与角色网格相交，鞋底离地和滑移均小于 0.01 mm。

## 为方案做的实测

脚本为一次性实验，不入库。同一意图（走到石台前，80 cm，先迈右脚），种子 371 和 90210，各 150 个采样，耗时 43.6 和 38.0 秒。

- 两版落脚不同：左脚第二步起点差 3 帧，落点差 11 mm。抬脚净空 116 对 55 mm。
- 两版改用同一份脚步后，脚步数据完全一致。Blender 实测两版支撑段鞋底滑移不超过 0.005 mm，离地误差不超过 0.001 mm，道具碰撞 0 帧。
- 机位和灯光轨在所有组合中都与原镜相同。
- 锁定脚步后只换种子，上身最大差：左肘 10.4°、右肘 6.3°、扭身 5.4°。给每版不同的表演重点：飘带 41.9°、视线 18.7°、扭身 16.0°、躬身 11.5°、点头 11.0°。
- 从已有脚步反推步幅、先迈脚和朝向，760 种组合全部正确。

## 没有验证的部分

- **真实 GPT 规划**：隔离实例未登记模型，也未为此付费。涉及规划的测试用的是测试替身。
- **远端 CI**：GitHub Actions 产物存储配额已满，集成、消费者和冒烟检查未运行。
- **精渲**：本次两镜为试渲 672×378，未做 960×540。
- **其他软件**：只用 Blender、OpenUSD 和 OpenTimelineIO 的库打开，未在 Maya、Houdini、Premiere 等软件中打开。
- 没有评价动作的自然度。
