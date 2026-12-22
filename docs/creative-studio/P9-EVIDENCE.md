# P9 · 版本、来源与验收记录

2026-12-22 UTC 的本地验收快照。依赖登记、分支主干、产品手册和实测可用性分列。更新时重新查正式发布、主干差异、许可、宿主要求和实际调用点。以下版本仅说明这次组合，未来升级遵循[安装与回归说明](P9.md)。

## Blender Lab 与社区方案

最新核对使用 [Blender Lab 仓库](https://projects.blender.org/lab/blender_mcp)、[官方主干清单](https://projects.blender.org/lab/blender_mcp/src/commit/dbbf836ad4b1025f14a2b3b504c43903f39e0b04/mcp/pyproject.toml)、[发布记录](https://projects.blender.org/lab/blender_mcp/releases)和 [SDK 2 迁移指南](https://py.sdk.modelcontextprotocol.io/v2/migration/)。网页自动读取曾返回 403。使用 [Gitea 文件接口](https://projects.blender.org/api/v1/repos/lab/blender_mcp/contents/mcp/pyproject.toml?ref=dbbf836ad4b1025f14a2b3b504c43903f39e0b04)核对归档，清单字节一致。主干 `dbbf836ad4` 最后提交为 9 月 29 日，最近发布标签 `v1.0.3` 为 9 月 11 日，主干 Python 项目清单仍写 `1.0.2`。标签与清单版本不能互相替代。

| 被测实现 | 实测结果 | 采用方式 |
| --- | --- | --- |
| Lab `v1.0.3` 与 `main` 原样 | 均声明 `mcp[cli]>=1.2.0,<2`。强制放进 SDK 2.4.0 解释器后，二者初始化均报 `ModuleNotFoundError: mcp.server.fastmcp`。 | 卡在 Python API 迁移，尚未到 Blender 或 MCP 握手。 |
| [上游提案 43](https://projects.blender.org/lab/blender_mcp/pulls/43) `ee6f93120d` 和 [提案 47](https://projects.blender.org/lab/blender_mcp/pulls/47) `b63884a45a` | 两个候选都能使用 SDK 2.4.0 完成 stdio、文档工具、分件重建、写动画、相机预览、GLB 导出和原生工程重开。 | 仍未合入。单独做相同输入的比较，不把这两条分支当作正式发布，未用它们执行 120 帧 Cycles 渲染。 |
| 当前主干加 [Studio 迁移步骤](../../agent/sandbox/production/install_lab.py) | 真实运行官方服务和插件处理器、后台 bpy、Cycles、导出和重开。保留工具与插件，使用私有连接，迁移 Python 入口和注解。 | 片场日常路径。上游迁移合入后，先对照本文的工具、工程和中断用例，通过再去掉本地改动。 |
| [ahujasid/mcp-for-blender ed60f22a78](https://github.com/ahujasid/mcp-for-blender/blob/ed60f22a78d1a30e57178622092dcb6bda0fa9e6/pyproject.toml) | [PyPI 2.7.0](https://pypi.org/project/mcp-for-blender/2.7.0/) 的 wheel 仍要求 `mcp>=1.26.0,<2`。 | 评估桌面插件、MCP Apps 视口与可选安全模式。未启动桌面插件，不能直接消除本次 SDK 冲突。 |
| [pilshchikov/blender-mcp fe5ccc3fd8](https://github.com/pilshchikov/blender-mcp/blob/fe5ccc3fd87d7de90e015d40f99c7a8bae5ea9d0/README.md) | 阅读了 Rust 核心、按会话分进程、CLI 与 MCP 共用执行端的说明。包含通用 Python 执行。 | 适合再评估多会话的桌面工作站。这里采用服务侧批准的固定执行入口。未安装该二进制。 |
| [dcc-mcp/dcc-mcp-core 14d826b817](https://github.com/dcc-mcp/dcc-mcp-core/tree/14d826b817a4068651e2e923228ff3cc4bb9eaa2) 与 [dcc-mcp/dcc-mcp-blender 5d723622c4](https://github.com/dcc-mcp/dcc-mcp-blender/tree/5d723622c43546a26073f2f06aed5e5f8edb9768) | Core 0.22.6，Blender 0.2.34。实测进程内 `blender_rigging__inspect_armature`，发出两批检查，逐点核对 21 个网格、69,240 个顶点、96,502 个权重。 | 用成熟的类型化适配器补充绑定验证。未将整个 DCC 网关暴露给模型，未启动 Blender 桌面服务。 |

同一镜头的三个 SDK 2 路线均协商 `2026-07-28`，26 个工具，0 个标准资源。文档经 `search_api_docs` 与 `search_manual_docs` 调用。`render_viewport_to_path` 返回后台相机预览。重开后核对 56 骨、120 帧、1 台摄影机、5 盏灯、84 个场景网格，动画 GLB 摘要相同。这里的隔离实例使用 stdio 和继承的 socketpair，未验证桌面插件面板或公开 HTTP 端点。

## 依赖与恢复

| 来源 | 本次实际采用及约束 |
| --- | --- |
| [MCP](https://pypi.org/project/mcp/)、[FastMCP](https://pypi.org/project/fastmcp/)、[Skills 扩展](https://skills.extensions.modelcontextprotocol.io/) | `mcp` 和 `mcp-types` 2.4.0，FastMCP 和 slim 4.2.11。顶层允许主版本内升级。客户端使用 `Client`、`SkillsClientExtension`、工具结果验证与显式超时，服务端使用 `SkillCatalogProvider`。扩展仍按协商结果启用。旧协议服务保留在[独立测试夹具](../enterprise-identity-mcp/MCP_COMPATIBILITY.md)。 |
| [OpenAI Python](https://github.com/openai/openai-python/releases/tag/v3.75.0) | `openai>=3.75.0`，实际调用使用 3.75.0、HTTPX2 和 httpcore2 2.18.1。没有运行时回退至 OpenAI 2.x 的路径。其他业务的 httpx 0.28.1 客户端与科学计算依赖单独管理。 |
| [Blender 官方 bpy](https://pypi.org/project/bpy/5.3.1/)、[源码 c424b0dabb](https://github.com/blender/blender/blob/c424b0dabb275235cbac806c66fdccdee756c528/doc/python_api/rst/info_advanced_blender_as_bpy.rst) | 后台 Python 3.13.18，bpy 5.3.1，NumPy 2.5.5。三个运行环境独立，从带哈希的解析文件全新安装并通过 `uv pip check`。允许升级的输入在 `.in`，本次产物复验依靠锁文件、引擎摘要和角色摘要。 |
| [mrdoob/three.js a0a285b3b9](https://github.com/mrdoob/three.js/tree/a0a285b3b91347fdfaa67202634224a6a30da5ab)、[needle-tools/three-animation-pointer 67c17bd3a2](https://github.com/needle-tools/three-animation-pointer/tree/67c17bd3a21e5159fa99d0b15cfdef0340c08e0c) | Three.js 与类型 0.188.0。Studio 用自身的动作曲线预演。离线回读使用 Pointer 1.1.3，另用 Khronos glTF Validator 2.0.0-dev.3.10 检查四镜，0 错误、0 警告。后两项用于验证。 |
| [SDK 主干](https://github.com/modelcontextprotocol/python-sdk/tree/8472c8a24364fe3015cae5948de5f58904edd708)、[PrefectHQ/fastmcp d21576598b](https://github.com/PrefectHQ/fastmcp/tree/d21576598b680c92ad6cc45e50eac46f71b9c8bd)、[modelcontextprotocol/ext-skills 1556add740](https://github.com/modelcontextprotocol/ext-skills/tree/1556add740cef9fb4322ee084f6ecaa4574fdece) | 读主干核对发现、进度、结果和扩展接口，运行版本由发布包确定。读到可用技能后仍需核对项目授权和本次选择。 |

主干新提交不等于已发布依赖。此次查了 PyPI、npm 与 38 个相关仓库的默认分支。Web 实测 React 19.3.1、Vite 8.4.5、Vitest 5.1.2、Playwright 1.66.1，原生 TypeScript 编译器为 7.1.2，旧工具调用的 JS API 仍是 `@typescript/typescript6` 6.0.2。未把整个既有项目的间接依赖都升级为各自注册表的最新版本。

### 升级自检与环境差异

- [离线自检](../../tests/manual/studio_lab_probe.py)实测安装版通过，归档原版在 `discovery` 失败。安装版生成 3 个不同画面、3 个变焦样本和 56 骨动画。截断中帧后，复用 2 帧，新生成 1 帧，三帧解码 RGB 全部一致。JPEG 的渲染、同步与总耗时注释有差异，不能据此承诺重渲文件字节相同。原检查点仍校验完整文件。[边界用例](../../tests/unit/test_studio_lab_probe.py)覆盖计时变化、画面变化、其他元数据、旧校验记录与源码漂移。
- 独立的运行、Lab 与交换环境均通过包检查。共享 API 的 CPython 3.13 环境另有 8 条 `uv pip check` 提示，和 SDK 升级前的同系列环境一致，涉及 XGBoost 平台、NumPy、Infinity、Crawl4AI 以及 Moodle 连接器依赖约束。未替换这些并行业务依赖。

## 真实项目与文件

样片为原创角色《岚 · 星仪初醒》的私人验收副本。测试区间为 24 fps，四镜各 120 帧，合计 20 秒，960 × 540，无声。内置浏览器实际走完单镜播放、整片起止、跳回指定镜头、蒙皮信息、工程下载和历史版本校对。以下是脱敏的短回执标识。可复测的方法见 [P9 合同](P9.md)。

1. 在第 2 镜提交第七秒左手局部修改。`gpt-5.4-mini` 的规划 `8e433afe4` 在 `camera-arc` 与 `lan-performance` 中选择后者的 1.0.0。技能发现和取回之后依次执行 `tools/list`、`inspect_scene`、`stage_performance`。用量 2,457 tokens，系统据 LiteLLM 估算这一次为 0.003024 美元。该数字只对应这次规划，供应商账单未核对。
2. 人工确认后本地制作 `9d6bb1e21` 只激活选中的一份指导。规划批准的动作、制作请求、完成回执和 ZIP 中 `performance.json` 的源数据摘要一致。四个官方 Lab 执行阶段均为新执行。对照工程 `44fca1eb6` 与这次渲染，只有 `rollL`、`wristL`、`gripL` 三轨的采样值变化。镜内 24 与 47 帧保持，实际变动 25–46 共 22 帧，折合全片 145–166。左臂至指骨 17 根骨骼和随手道具响应，机位不动。
3. Web 实际骨架与 Blender 世界坐标逐帧比较。120 帧 × 双手 10 指，末节骨起点位置最大误差低于 0.00048 mm，位移差最大误差低于 0.00023 mm。第 1 版对第 4 版，在左翻掌轨道的镜内第 30 帧为 34° 对 43°。拇指位移 10.49 mm。第 2 版与第 4 版该处手势相同。该校对采用等比例正交取景，单独的特写演示使用同一组工程和额外的侧面相机。
4. 复查发现星仪穿入角色，前三镜另用页面上的确定性曲线补正，只写 `orbX`。第 2 版和补正后的第 4 版对照，逐帧检测星仪与角色变形后的三角网格表面，相交帧由 `120 + 104 + 0 + 0` 降到 0。此项由人确认并执行，与 GPT 改手分开计算。未覆盖角色内部自交、布料物理、完全包裹但无表面交线或画面遮挡。
5. 前三镜重新渲染 `55fa01d09`、`670691dc4`、`301b3f755`，第 4 镜沿用 `6732e4986`。第 4 版工程交付 `8ea1d417e`。3 个切点逐一核对 56 根骨骼和星仪，原生工程与 GLB 各自的切点前后矩阵元素最大差均为 0。第 1 镜旧版 GLB 曾缺变焦轨，比较时使用已修正的播放文件。最终交付的 GLB 已写入动画焦距。片尾从全片第 402 帧起，合计 78 帧。
6. 在独立画板副本拆出全片第 294 帧的布景、角色、发束、护甲、披带和道具。WebGL 可见面分层与原预览同机位。PSD 和 ORA 的合成预览核对一致。独立 GIMP 3.2.8 实测重开 PSD、ORA、XCF 和切换道具。GIMP 默认线性混合时部分 ORA 边缘误差最高达 70/255，切到非线性后最大为 1/255。应用直接导出 PSD、ORA，XCF 是独立转换样本。未运行 Photoshop 或 Krita。

| 本地样本 | SHA-256 |
| --- | --- |
| `Lan-checked.mp4` | `af82bc8bc04e62f5cf65e9ded5047ccbdab1d9e372493ebd0632192d3ada11a4` |
| `Lan-Studio-checked.zip` | `27572756f9665d96967503a8759d9069a973f1a5b878d8c3a96e7533c13f65e4` |
| `Lan-source-kit.zip` | `d09c5fc36e0fdd3a2c40e0db4a769762da105be293844f0b9ad34ee936578af4` |

离线审片包另含原镜与改手版、对照特写、工程、六层图、逐帧测量和 `Checksums.sha256`。`Lan-agent-audit.json` 同时核对规划、制作、第 4 版实际项目与 ZIP 内动作。离线页面仅使用本地文件。7 种尺寸分别验证四个页签、五组对照、播放、跳帧、键盘与图层操作。大型二进制和私人验收记录未提交至仓库。

## 专业工具的实测边界

- [角色来源](../../api/media/lan/README.md)为 MPFB2 的 CC0 底网、形态与基础权重，另制衣甲、头发、饰件和鞋靴。从角色源件包重新构建的 GLB 与已登记文件逐字节相同。实际重建 21 个蒙皮分件、56 骨、69,240 顶点和 134,132 三角面。DCC 检查单顶点最多 4 个影响，权重和最大误差小于 `4.17e-8`，USD 小于 `1.03e-7`。直接重开原生工程，抽查弯肘附近 164 个点。尚未实现单图自动建模、任意角色自动绑骨、面部表演或物理动捕。
- [PixarAnimationStudios/OpenUSD e6b4ddd586](https://github.com/PixarAnimationStudios/OpenUSD/tree/e6b4ddd586c93d16bb55a1c14b5509191f72976d)、[dcc-mcp/dcc-mcp-openusd ebfe1ca1c7](https://github.com/dcc-mcp/dcc-mcp-openusd/tree/ebfe1ca1c7a48fd207eb61d11b2b7f02da0fabb6) 和 [AcademySoftwareFoundation/OpenTimelineIO 8d601ce3c8](https://github.com/AcademySoftwareFoundation/OpenTimelineIO/tree/8d601ce3c8591942306ffb65d46acddec9c6fb7b)。运行 pxr 26.11 与 OTIO 0.18.1，跨进程重开组合工程，对照 480 帧骨骼、相机和道具，骨骼矩阵元素最大误差小于 `2.45e-5`。OTIO 往返保留四镜和透明片尾双轨。禁网 Linux 容器中的 [MCP 测试](../../tests/manual/studio_usd_wire.py)对副本真正执行 `set_variant_selection`，0.14.0 适配器两页共 57 个工具，重开仍选中 `Unarmored`，隐藏 5 个分件。这个写操作没有对工作区原件开放。
- [GameDirector 5b1b3ddaa5](https://github.com/Sttrevens/GameDirector/blob/5b1b3ddaa5f7edc857454c54ae5170e40a19ed89/docs/production.md) v0.1.0 对应[离线适配和复验命令](../../tools/studio_director/README.md)。从工程和逐帧时钟产生独立校对画面。第七秒 24 帧重放哈希全部一致。`gd review` 在原机位返回退出码 1，共 13 个包围盒侧边越界报告，结果保留。实际逐顶点投影得到左右最小余量 3.15%、头部 2.87%、星仪 2.61%。固定正面机位返回 0。特写会裁切下半身。离线适配没有另建一条可写时间线。
- [Kimodo e1c219c99b](https://github.com/nv-tlabs/kimodo/blob/e1c219c99b4b94ba48be1fb6a1cbc64ecee4c954/README.md)、[SOMA RP 1.2 模型卡](https://huggingface.co/nvidia/Kimodo-SOMA-RP-v1.2)及 [jon-jc/kimodo-mcp 3afd7934c2](https://github.com/jon-jc/kimodo-mcp/tree/3afd7934c2ef9f1b0b8490f06e5334dd0e55fbd3) 用于评估约束、动作片段、重定向与运行条件。源骨架和当前 56 骨之间须单独做姿态、关节、根运动、脚滑与道具偏差校准。代码与权重许可分别核对。本机未运行 GPU 模型或导入其权重。
- [USD Content Agents 0709377ed3](https://github.com/NVIDIA-Omniverse/usd-content-agents/blob/0709377ed35fb066361a0d6735d21984b885fe36/README.md) 同时提供固定流程与 Agent 路径，部分工具仍是研究预览或 Beta。P9 采用冻结输入、检查结果、局部修复后重验的方式。未接入其外部生成服务或运行其 GPU 工作流。

## 交互参照与取舍

以下为官方页面、公开说明或源码，未登录竞品付费账号，也没有将产品预览视为本平台已获 API 权限。

- [即梦导演台](https://jimeng.jianying.com/tutorials/drama-studio/director)的关键机位与搭景预演、[TapNow](https://docs.tapnow.ai/zh/docs/changelog) 的 Agent 协作、[LibTV](https://www.libtv.com/) 的画布与[公开技能](https://github.com/libtv-labs/libtv-skills/tree/c609246c1eca69f6bc129bcbb5d64c36734e4a4a)推动了同一镜头旁同时放置导演、预演与手工编辑的选择。片场共用项目分支，用户可以跳过模型，直接编辑。
- [可灵 4.5 Preview](https://kling.ai/release-note/release-notes/Kling_4_5_Preview)、[Runway 的 GLB 工作方式](https://help.runwayml.com/hc/en-us/articles/57074952895635-Using-3D-models-in-Runway)和 [Flow Agent 多镜预览](https://blog.google/innovation-and-ai/models-and-research/google-labs/google-flow-agent-preview/)分别对应长段生成、资产复用和多镜计划。保留能独立修改的镜头、分件和时间范围，后续模型可缩短执行链。P9 的画面来自 Three.js 和本地 Cycles，没有调用这些产品的生成接口。
- [Frame.io 对照查看器](https://help.frame.io/en/articles/9952618-comparison-viewer)、[Control Rig 空间切换](https://dev.epicgames.com/documentation/unreal-engine/reparent-control-rig-controls-in-realtime-in-unreal-engine)和 [SuperSplat ad944eb8ac](https://github.com/playcanvas/supersplat/blob/ad944eb8aca6eb0eff8c8e9f0e1848b269761b13/src/webmcp.ts) 供版本校对、道具跟随和共享编辑命令参考。P9 在同一机位上增加跟随关节、指定参考版本与指骨位移。未在产品启用实验性 WebMCP。
- [openai/codex acf9ff2814](https://github.com/openai/codex/tree/acf9ff28142316165befbe97536e1493bc263056)、[anthropics/claude-code 7403d88521](https://github.com/anthropics/claude-code/tree/7403d88521ec124142433e7f689de77cc2bc86f1)、[langchain-ai/langgraph 2d0dc8c66c](https://github.com/langchain-ai/langgraph/tree/2d0dc8c66c5b11e74e58dbe7fa01a09b28158d26) 是本轮复核的公开仓库。借鉴工具发现、显式审批和中断恢复边界。Claude Code 公开内容不代表完整内部实现。三者都不是 P9 的运行依赖。

## 检查结果和未验证范围

- MultiRAG 本地相关单元测试 1,131 项、隔离 HTTP 集成 47 项、MCP 专项 14 项通过。[协议矩阵](../enterprise-identity-mcp/MCP_COMPATIBILITY.md)的本地 22 行均通过，历史兼容测试与现行安装版本分开。类型检查和改动范围 Ruff 通过。集成用例控制规划回复并实际运行本地执行链，真实 GPT 验证另见上文。
- Web 代码 `7ff7b1b8` 在隔离工作树执行构建、样式层、文件大小、分包循环、产物预算与 `npm run test:ci`，四组分别通过 1,413、3,114、95、56 项。开发、生产构建的浏览器检查通过。另用真实角色与动作、隔离 HTTP 数据检查 320、390、844、1,280 像素窗口，覆盖触控选择、键盘逐帧、峰值跳转、零差值与不匹配旧版。该检查与登录项目实测分开计。
- 以上仅限本机和隔离环境。未部署、未推送、未验证远程 CI，未运行 Seedance，未验证生产租户和 Linux 主执行器。Linux 禁网容器中的 DCC 验证仅覆盖指定副本。真实 GPT 使用已登记的模型完成规划，未让模型执行任意脚本。
