# Skills 调整交付状态

## 2026-12-22 · P8 外部导入的版本检查

[安装合同](CONTRACT.md#外部包的预览与固定安装)与[来源复核](../creative-studio/P8-EVIDENCE.md)。MultiRAG `bf8f25594`、`6fa206eec`，Web `74a48807`、`3cd4aed3`、`89522058`。未改表、发布、引入第三个技能目录或改变 RAGFlow 逐提交游标。

- 在真实公开接口上复验发布者和指定版号。[ai-director](https://clawhub.ai/ueiran/skills/ai-director) 1.0.0 省略发布者时出现歧义。指定发布者后平台核验通过，SkillSpector 为可疑。[storyboard-creation](https://clawhub.ai/okaris/skills/storyboard-creation) 0.1.5 核验未通过。两者均停在下载前。这些是当时的版本记录，未判断作者或内容是否有害。
- [cinematic-scroll](https://clawhub.ai/mustbesimo/skills/cinematic-scroll) 3.1.1 实际取回 13 个作者文件，共 73,199 字节。平台扫描时间为 12 月 13 日 04:04 UTC，平台许可标记为 MIT-0，包内未声明。首次浏览器请求收到 502，未确定上游原因。后续真实核对成功。日常入口只预览，**仅隔离空间**安装为本地 1.0.0 并启用，内容摘要为 `fc1fbcffe699f3255772966084990fba416b12aca88ec37aad7eabb6cdc3d612`。撤销后发现结果为 0，普通对话和 Studio 重新读取均为 404。
- 两个入口对同版读取正文和 `references/story-direction.md`。单独用已登记的 gpt-5.4-mini 做三次文字试验。关闭指导、开启指导、补入角度与切点后再开启的用量增量分别为 695、3,764、4,034 tokens。前两次对同题都假定光线变化，第三次改为按三姿势组织内容。没有传入图像，没有运行包内代码，不能从三条结果推断通用胜率。
- 后端相关 132 项单元与 4 项集成、Ruff 和定向 mypy 通过。Web 导入相关 33 项 Node 和 37 项 Vitest 通过。内置浏览器检查实际来源、冲突和 320 像素窄屏，英文和韩文浅色视图另用受控样本。Web `3cd4aed3` 两种协议构建与五轮性能检查通过，共 219 项指标。另在同一提交的日常工作区跑本地完整测试，1,409 项 Node、3,024 项 Vitest、95 项桌面和 55 项工具测试通过，ESLint 0 错误、644 条警告。这次全测包含并行工作区未提交的锁文件与韩语状态词条，未验证远端 CI。

## 2026-12-22 · P8 作品中的技能 E

[提炼、对照与导出](../creative-studio/P8.md#从作品提炼与复用技能)沿用同一套系列、预演、申请与候选合同。[产品与源码复查](../creative-studio/P8-EVIDENCE.md)分开记录仓库版本和实测。

- `837011dab`、`5891b4c30`、`c0178b379` 与 Web `ce607566`、`14338e77`、`b859f9b7`、`954535be`。内置浏览器在隔离库用《岚》从 64 帧中采用的第 7–54 帧回查完整动作，再以原底片试演。横竖裁切后回看 404 × 720 画面。另从竖版项目回到横版的两个同名镜头，选第二镜生成、播放、采用运镜，随后只换一层标题。重读目标 v6 有 5 项素材、3 次完成、4 项输出。来源仍为 v3，没有试拍。停用和目标变化均拦截。此组无模型调用。
- `8160b87e5`、`60996949f` 与 Web `a746b667`。运镜包校验四份文件，以独立有理数算法核对全部 287 行。本机 gpt-5.4-mini 七次文字验证，中文同题从 1/5、3/5 到 5/5，另四次明确带表各 8/8。表内含不适配的时长，命中须明确拒绝。带表成绩只代表这组查表样本。
- `7055fff81` 与 Web `57a1d99f`、`a11c7600`。内置浏览器在日常首页实测 gpt-6.3-astra 六轮，均选择《岚 · 星仪微推》v1。同一条 72 帧问题曾出现无法确认停稳的答复。补充末段规则后，回答指出末两点 114% → 116%，取景未保持。实测 3 帧冲突、4 帧刚好容纳、48/72/96 帧换算与键盘返回，320/390 像素检查。权限失效与错摘要另由受控测试验证。未取得这六次独立账单。
- 分批回归包含后端 91 项单元和 21 项 HTTP、指令修订后的 30 项单元和 9 项集成。Web `a11c7600` 双协议构建及本地完整测试通过。性能按 `5e9d0907` 独立构建跑每种场景五轮，219 项通过，原预算不变。提交之间测试有重合，不能累加为唯一用例数。未推送或在远端运行 CI。

## 2026-12-22 · P8 第一条跨入口路径

[S 与 A 的使用合同](CONTRACT.md#p8-技能使用)和[项目执行 D](../creative-studio/P8.md)可在显式启用的租户使用。下方 10 月边界按当时交付保留。安装和指导路径不运行包内脚本，另有下文独立授权的部件试渲染。

| 切片 | MultiRAG | Web | 已验证 |
| --- | --- | --- | --- |
| 解析与指导 | c2af84c7c、e15daecf9、b06ba7b4f、4e090ee15 | 42f61380、8a262601、afa8710d、fbc398dc | 核心目录、活动资产、原生技能。受控 HTTP 覆盖选定参考文件、撤销、固定版本及纯文字轮次。兼容 CLI 另以 CGO_ENABLED=0 通过，未验证本机缺少的原生分词库 |
| 规划与回执 | cc07244c8、a06992f4a、15b79f7d0、1d14b58d2 | 551e4a94、4bceb52b | 按目标最小披露，重连先查单，临时关停可查看历史，固定曲线按作者缩放 |
| 只改一镜 | e4aef7603、ca51b70f0 | 5d899991、7068f8fb、27a922ca | 内置浏览器、真实文字规划与本地视频、同名副本识别，断连在隔离环境模拟 |
| 进程恢复与记录 | 5dc6826c4、67fcf4b71 | 05e3d407 | 本机《岚》暂停刷新后只继续后两镜。隔离库另测进程退出、租约与晚到用量 |
| 定向试拍 | e737a99d9、c9478db56、1acc64c3e | addc9ec4、f229a88b | 隔离服务使用真实素材和受控复核。选中第二镜局部试拍，按同一引用帧对比，三镜组合预演、放弃均通过。未替用户决定采用 |

专项对照 RAGFlow `f2aba051258534fd94cf29268dbf552b0a5c5481`。检索与安装入口可追溯到 `4ee0702ae`，`956357b99` 引入的 `internal/harness/core/middlewares/skill` 可参考渐进读取。该快照没发现默认 Agent 直接导入此中间件。现有 Python 适配显式贯穿 Web、模板处理和实际模型请求，不假定上游已经打通。知识产物路径变动另核对 `72ea8b06d`。本专项未推进全局游标。

## 2026-12-22 · P8 知识来源 K

[知识技能合同](CONTRACT.md#从知识编译结果提炼个人技能)在 `5b400bd19`、`32ad424e6`、`dc0c2297d`、`21b9ddc03` 和 Web `22cafd35` 实现。复用 Python 编译任务、原始检索及已发布技能入口，私有规则不参加普通全文检索。没有自动发布、模型生成规则或跨人授权。

- 28 项单元和 18 项集成通过。PostgreSQL、原生 Milvus 分块、编译生产者、两次同节点重编、并发发布、换源、撤回、成员失效、删除与恢复均有覆盖。编译摘要、命名和任务投递在测试中受控。重新解析已过期版本会失败。未在真实供应商排队期间撤权。
- 内置浏览器走隔离身份、实际 HTTP、原文和私有发布。验证六字换四字、禁用词不出现在外发规则、从首页回到固定发布版、撤权后清空旧视图，以及另一次撤回再发布不复用版号。无付费模型调用，未给日常租户导入资料。
- Web 186 项相关组件、58 项 Node 测试、类型、文件体积、测试清单、隔离构建与打包门禁通过。保留并行变更。未做生产发布。

## 2026-12-22 · P8 外部导入 I

[接口与检查项](CONTRACT.md#外部包的预览与固定安装)由 MultiRAG `ee4effe6d`、`15e36097e`、`771c86094` 和 Web `74f0012c`、`8131c6a7` 实现。未引入新表、市场搜索、自动更新或脚本执行。

- 隔离库通过 72 项包与检查单测、23 项 HTTP 与存储集成。HTTP 回归使用受控下载器，另外在内置浏览器实连 [Anthropic 固定提交](https://github.com/anthropics/skills/tree/c82f95bc9d46711013adb11f692bcd915f559ce0/skills/brand-guidelines)，列 20 个目录，仅安装 brand-guidelines 的两个文件，13,580 字节。对象存储及回读摘要 `19114a1b8aa68f6f56ccd7a206ad403b617fd90e931de9be80cfdc33286aea05` 一致。手动启用前无发现结果，启用后 Agent 与 Studio 的版本和上下文一致。此处未建向量索引。后续重复下载有一次因隔离测试环境的 DNS 白名单仍固定在旧地址而失败，未覆盖已安装包。
- 模型对照独立使用上一步的受控正文和生产 `Guidance.append_to`、`LLMBundle`。两次相同原创游戏角色设计要求下，gpt-5.4-mini 启用指南读 SKILL.md 后匹配 5 个色值及 2 个字体，关闭后匹配 0 项。无关质检问题发现 0 项，计算正确。用量增量依次为 825、178、93 tokens。此处未从正式空间提交聊天，未外发图像或历史对话，未把单一案例推断为通用成功率。
- 浏览器在隔离身份下测试单文件来源、改动、许可文件移除、工具与关联新增、版号冲突、键盘修改和窄屏深色界面。相关 211 项组件和 66 项 Node 通过。Web `7dafeb15` 独立修复知识选择器悬停颜色后，当前工作区完整 CI 通过 4,524 项，包含其他工作线未提交的三处韩语统计。提交快照另以两种协议通过构建、循环、样式和体积门禁。
- 参考 [Vercel Skills 的固定版本记录](https://github.com/vercel-labs/skills/blob/fbf1a44bbc4ba991ba6efdba08580f82dbbb8c75/src/lock/local.ts)、[即梦的自定义技能](https://jimeng.jianying.com/tutorials/custom-skill-toolkit)和 [Runway Agent Skills](https://help.runwayml.com/hc/en-us/articles/53907039424915-Using-Agent-Skills)。只取公开产品交互与源码证据，未对这些商业平台做账号内实测。

### 个人验收、版本回执与恢复保护

- 后端 `343922c63`、`813109a6e`、`fc5009cd9`、`2302af67b`、`d1cb52123` 和 `ef9125fc6`。Web `fc9fd7d6`、`3a849aeb`、`9eacd5d4` 和 `d021179f`。详见[个人空间](CONTRACT.md#本人登录可见的空间)。未迁移表或更改旧空间。
- 本机原验收租户开启知识提炼与外部导入。初次登录超时后用本机后端服务按原身份保存一份独立的品牌指南。重启后核对清单、ZIP、原文和安装回执，分发身份不可读取。用户重新登录后在 5173 内置浏览器复查仅本人空间、无活动版本、两个文件、固定提交和包摘要。导入入口打开后取消，未重复安装或启用。真实 GitHub 目录下载经 566 个条目的树选择两个文件。没有上传项目内容、对外发布或运行该包。
- 内置浏览器在隔离环境使用真实 HTTP、对象存储和队列验证个人空间、窄屏安装与原文、指定版号和已删除的失效链接。另用原创样本的两个版本核对未启用差异，旧窗口的删除对话框在另一页启用目标后自动关闭。Web 221 项组件、66 项 Node，两协议提交快照的类型构建、循环、样式及体积检查通过。
- 不一致历史任务的 5 个隔离用例在修复前均失败。修复后，安装与清理等 27 项、使用与真实 MCP、Go 只读及核心 CLI 共 6 项集成通过。Go 检查采用 `CGO_ENABLED=0 GOPROXY=off`，未启用旧 Go 写端。另通过 183 项相关单测、9 项导入约束、异步数据库检查、常规 mypy 和本次所改 worker 及验收文件的单独类型检查。

### 安装检查的源码对照

- 独立专项冻结 [5afded04d2982f53f2519ec26f006103aca57a0e](https://github.com/infiniflow/ragflow/tree/5afded04d2982f53f2519ec26f006103aca57a0e/internal/cli/filesystem/skill_hub)。与第一次冻结的 `f2aba051258534fd94cf29268dbf552b0a5c5481` 比较，技能路径没有新差异。未修改 Go 源码、共享 schema 或逐提交游标。
- `git log -S'ScanSkill('` 定位 [4ee0702aed1395e88fccf4b8b0aea68ce76b9d62](https://github.com/infiniflow/ragflow/commit/4ee0702aed1395e88fccf4b8b0aea68ce76b9d62)。入口仍是 `internal/cli/filesystem_command.go` 的安装分支，进入 `skill_install.go` 的 Execute 路径，先解析、获取、检查，再交给文件和技能服务。历史 [路径与准备区修正](https://github.com/infiniflow/ragflow/commit/e4070b48baea2880bd021071fe4227812bc6cf8b)、[修复未编译的规则](https://github.com/infiniflow/ragflow/commit/2eea5c5a82aa08e1b7801a7318248a64e1d0f37b) 和 [操作数范围修正](https://github.com/infiniflow/ragflow/commit/37bbb06ad0d606b1ae56927b6be1b9b669e62825) 分别复核。Web 安装使用固定内容、只读快照、原队列和独立的活动版本操作，未移植跳过检查、强制覆盖或服务器执行 CLI。
- 只取 `37bbb06ad0d606b1ae56927b6be1b9b669e62825` 的 `patterns_test.go` 中传入 shell 文件的删除样例。按原测试顺序含重复，共 61 行，33 条应命中。独立 Go 模块使用三个版本原样的 `scanner.go`、`patterns.go`，在 `CGO_ENABLED=0 GOPROXY=off` 下运行内存扫描器。比较命中两条删除规则之一的布尔值与 Python 的阻断结果，不比较全部告警或严重度。未执行样例，未连接外部服务。
- 前一版 `0973e0a1124ec209ecabef24efbe904a5da48eec` 符合 32 条，修复版和冻结版均符合 61 条。Python 原有 39 条，`a32e75958` 后 61 条一致。导入单测改后 83 项通过，其中新增的 22 个专项用例改前有 12 个失败。HTTP、存储与使用共 23 项通过，补测日志重定向可审阅、动态删除目标拒绝安装后重跑导入 HTTP 两项也通过。仅限有界静态文本匹配，不能据此开放代码执行。

## 2026-12-22 · P8 隔离渲染 X

[部件试渲染](../creative-studio/P8.md#部件试渲染)由 MultiRAG `857760899`、`6557daff3`、`dc84a2e18`、`7debd1ea7`、`4a079c29d` 与 Web `38d0a59c`、`ffd168bd`、`f92c5a29` 交付。限定两份原创版本，仅本机评估，未开放通用脚本、第三方执行、远程制作、商业部署或自动运行。

- 通过 34 个单测、17 个受控集成、3 个连接独立真实工作进程的集成用例。另实测五次并发相同申请只有一条任务，取消不留可交付文件，执行中强制结束隔离工作进程再恢复时清理余留容器、回执停在中断、重放不自动续跑。运行类型检查警告已修复，重新运行 3 项集成。导入依赖、异步数据库、类型与格式检查通过。
- 隔离浏览器八层《岚》举起姿势生成前臂 PNG 和青玉星仪 MP4，播放并保存两项。重新打开素材代理，3 秒播放完整。取消黄铜样本、撤销校对技能后隐藏原预览。双窗口把前臂从 −24° 改到 −47°，旧版提交得到 412。载入新版本仍是原先三条回执。Web 227 项组件和 70 项 Node 测试通过，两套协议均已在提交快照通过类型构建、循环、样式和体积检查。
- 经单独授权，本机原验收租户在独立的本人空间启用两个固定版本，已逐一读回归档并拒绝分发身份。日常浏览器切到回望画板，前臂支点在画框下方 9.9%，可切至完整前臂。新生成 PNG 109,993 字节，星仪按 17° 渲染，MP4 1,032,355 字节。刷新接回同一次任务，内置浏览器实际播放，逐帧复验 72 帧互不相同。只保留临时运行，未向原项目写入素材或新版。退出时登录再次到期。
- 对照 [即梦工具](https://jimeng.jianying.com/tutorials/custom-skill-toolkit)、[TapNow 授权范围](https://docs.tapnow.ai/zh/docs/agent/tapnow-agent)、[LibTV 的结果获取](https://github.com/libtv-labs/libtv-skills/blob/c609246c1eca69f6bc129bcbb5d64c36734e4a4a/README.md)、[Runway 的可复用操作](https://help.runwayml.com/hc/en-us/articles/53907039424915-Using-Agent-Skills)将意图、试用参数、执行和取回分离。[OpenAI Agents 的挂载边界](https://github.com/openai/openai-agents-python/blob/6f37546b009ece01ee6b82b4718d64c5eee2c924/src/agents/sandbox/sandboxes/docker.py)、[LangGraph 的重试处理](https://github.com/langchain-ai/langgraph/blob/88bcebd3ffcc98d1ddc0ec80ce65283b8f43e99e/libs/langgraph/langgraph/pregel/_retry.py)与 [Remotion 产物实现](https://github.com/remotion-dev/remotion/blob/4d51623ce1351334950e35cb29d9e6f2698d38e8/packages/renderer/src/render-media.ts)用于检查输入隔离、迟到结果和解码。公开功能介绍与源码对照不计入供应商实测。

## 2026-12-22 · 技能详情到作品

- MultiRAG `ee47cf2e1`、`10cf8c709` 与 Web `905890e6`、`556c973e`、`9aa8e746` 增加了[按固定版本选画板](../creative-studio/P8.md#从技能反查画板)和可见图层的同版缩略图。参考来源、日期、最新文件差异及开放范围见[本轮复核](../creative-studio/P8-EVIDENCE.md)。原 P8 指令、旧文档日期与迁移批次保留原貌。
- 新增或重跑 9 项 HTTP 集成、异步数据库检查和 9 项导入约束，覆盖版本与账号越界、已隐藏源图缺失、已定稿和旧版本不混用。Web 本轮 72 个 Node 用例与 231 项组件检查，重复项目名再加一例独立复测；两套协议构建、样式分层、依赖环和体积预算通过。
- 内置浏览器在六分支隔离样本中用键盘搜索并选择，停用的前臂版本不自动替换，后台为零次运行。另一次选择星仪并点确认，实际渲染和循环播放 3 秒成片。原验收租户已恢复登录，在日常 5173 实际从技能进入同名作品中的「回望」第 3 版，命中星仪和 17°。此轮未对日常样本重复派单。

## 2026-10-04 · 核心协议与资产扩展

2026-10-04。本轮按“Go 跟源码、Python 跟核心行为并可增强”调整，核心及消费者已实现并验证。
按阶段记录，不把后续远程来源或旧实现退役标记完成。
未 push、未部署、未迁移业务库。其他工作线改动保留。
当前合同见 [核心](CORE_CONTRACT.md)、[Python 资产扩展](CONTRACT.md)，
部署和消费方式见 [README](README.md)，后续阶段见 [调整计划](REALIGNMENT.md)。

## 已确认边界

- 双后端独立数据库、对象前缀和索引命名空间，不再共用七表或跨读对方资产。
- 核心每次明确指定已创建、已授权的空间，无隐式 default。Go 在入口加最小校验。
- 固定 `/skill-core`、`/skill-assets` 协议；`/skills` 仅由部署配置指定别名。
- Go 核心保留实体、DAO、服务、handler 和 CLI provider 的来源对应关系；PostgreSQL、
  模型精确身份、原生 Files、Milvus 和必要清理恢复在局部边界适配。
- Python 核心使用私有两表与 Files；七表资产、不可变发布、持久任务、真实 rerank 留作增强。
- 不执行技能，不接 Agent 自动执行。远程来源、自动更新和全空间迁移工具不属于本次实现。
- 普通 Files move/rename 不得绕过核心生命周期；本期明确拒绝受管树操作。

## 本轮提交

| 单元 | 本地提交 | 当前状态 |
|---|---|---|
| CLI 资产固定协议 | `9c186373` | 已提交，消费者不猜测 `/skills` 别名 |
| CLI 核心与共同黑盒合同 | `5360a355` | 已提交，真实 Python/Go HTTP 消费通过 |
| 空查询索引语义回归 | `eadc547e` | 已提交，两端同一黑盒断言通过 |
| Web 资产固定协议 | `fb461b8`（Web 仓） | 已提交 |
| Go 核心与引擎适配 | `e7f3492c` | 已提交，源码主体、隔离存储、大文档和故障恢复验证通过 |
| Python 核心与隔离 | `7fcdc6da` | 已提交，真实核心/资产、故障恢复及worker生命周期通过 |
| Web 核心与体验 | `8ed5d2c`（Web 仓） | 已提交，三种模式真实浏览器与完整CI通过 |
| Python MCP 只读分发 | `ec937885` | 已提交，官方 SDK 真实 HTTP、隔离与完整MCP回归通过 |

## 本轮实际证据

- 选定 Python 核心、故障恢复、资产、搜索、HTTP、MCP、文件批删、DB bootstrap 正式
  `make integration`：**42 passed，0 skip，131.74s**；
  `.test-results/20261004-231508-80408`，日志 `/tmp/skills-realignment-integration.log`。
  评分及公共搜索钩子修正后，受影响核心/恢复/搜索/HTTP/MCP/批删复跑 **14 passed，
  0 skip，133.74s**，`.test-results/20261004-232216-96325`；包括worker实际启动/停止、
  默认threshold0.2的关键词命中及weight0不调用embedding。
- Go 核心独立数据库、真实 SQL/MinIO/Milvus/CLI：最终完整 **7 passed，344.45s**；
  `.test-results/20261004-233519-26170`。覆盖共同合同、失败保留旧索引、文件清理恢复、
  101目录与索引分页、18种缺失/空白空间请求无副作用、5MiB多字节正文/大元数据/全片删除、
  未发布片段不影响旧keyword结果、Put后SQL失败/重启/迟到写入清理。
  删除计划误认新请求、配置SQL失败吞错修正后，新增两项及原删除恢复 **3 passed，53.74s**；
  `.test-results/20261004-234022-27972`。DAO及Search最后SQL错误传播修正专项
  **1 passed，23.34s**，`.test-results/20261004-234221-28784`；255个中文字符标识的
  最后索引字段边界修正 **1 passed，33.77s**，`.test-results/20261004-234435-29139`。
  不同代码时点分开记录。
- `make smoke` 对隔离完整 FastAPI 路由：ping200、healthz200，数据库、Redis、索引、
  存储均 ok；`/tmp/skills-realignment-smoke.log`。该 HTTP fixture 禁用完整应用 lifespan，
  新增 worker 的启动/停止与真实HTTP恢复由上面核心集成独立验证。
- MCP 真实 HTTP + FastMCP 官方 list/manifest/download、中文/二进制、租户拒绝及删除
  后拒绝已纳入上述集成；单独运行证据 `.test-results/20261004-225649-53488`。
  `make mcp-compat` modern/legacy 双方向矩阵全 PASS，日志 `/tmp/skills-mcp-compat.log`。
  Skills与既有MCP入站单测 **19 passed**，其中Skills **5 passed**，补百分号路径与
  `_manifest` 附件冲突明确拒绝。
- 核心空查询保留索引语义：未建索引、DELETE index后返回空，Files目录仍可读。
  Python最新共同合同 **1 passed，80.86s**，`.test-results/20261004-232923-11841`；
  Go最终suite已复验相同脚本。
- Go全部 `internal` build/vet和三个独立main构建通过；engine/server/service/handler/skills
  五个改动包测试通过。全量Go测试仍有既存 `entity.TestModelLevelThinkingAndGoogleFactory`
  MiniMax目录断言失败（model_test.go:236），在无本次Go补丁的 `ec937885` Git归档源码
  独立复现，未修改该无关目录或放宽断言；不能宣称Go全库测试全绿。构建/定向测试日志
  `/tmp/multirag-skills-go-final-checks.log`，独立基线日志保留于本机临时
  `multirag-skills-head-baseline-*/evidence.txt`。
- CLI `go test ./internal/cli/... -count=1`、`go vet ./internal/cli/...` 通过；
  `/tmp/skills-core-cli-final.log`、`/tmp/skills-core-cli-vet.log`。
- 第一轮 `make verify` 为 **5425 passed / 15 failed**：14项普通文件批删测试替身缺新增
  核心识别边界，1项禁止测试间导入。根因已修，原断言和门禁保留。最终 `make verify`
  **exit0、5440 passed（52.62s）**，Ruff、import、async DB门禁及mypy137源文件均通过；
  `/tmp/skills-realignment-verify-final.log`。
- 用户授权的隔离 Playwright Chromium 三种模式全部通过：Python资产增强、Python核心、
  Go核心，页面错误均0；两个核心另验Files未索引目录可浏览。1440明暗主题与390px布局
  两张标注拼图已独立审阅：`/tmp/skills-realign-contact-sheet.jpg`、
  `/tmp/skills-realign-states-contact-sheet.jpg`。安全验收摘要 `/tmp/skills-realign-verification.md`。
  Go通过Vite同源真实反代，未验证跨源CORS。
  消费者预检发现并修正模型列表端点、Go 空默认配置 ID、Files 布尔/批删结果联合合同，
  以及 Python 核心默认关键词评分；不会只以共同脚本通过代替真实 Web 消费。

- Web完整CI **1203 passed**（699 Node、413 DOM、81 desktop、10 tooling）；
  build、产品UI30、体积及i18n通过。lint0 errors、1454存量warning。临时开发服务已停止，
  Vite验收配置已删除，Web工作区干净。中间既有MCP时序测试偶发失败，独立与最终完整
  复跑均通过，未修改该无关测试。
- Python UI fixture已正常退出，端口和私有handoff关闭/删除，已证明归属的索引集合不存在。
  三个早期疑似测试集合无法由留存记录证明归属，未擅自删除；证据
  `.test-results/skills-core-residual-audit-20261004.json` 与 `skills-python-ui-cleanup-20261004.json`。

真实基础设施为隔离 PostgreSQL、MinIO、Milvus；模型 provider 使用本地 HTTP 替身。
该证据不等同于真实付费 provider、生产切换或所有检索引擎认证。
最后Go验收脚本调整后，`make lint`及测试harness单测27项再次通过。

## 尚未实现或未验证的范围

Go 的 Elasticsearch/Infinity 核心适配尚未实现、未注册；显式核心模式拒绝不支持的引擎，
默认资产模式中核心入口明确503。Go核心只保存 rerank 配置，不执行 rerank。
大正文 Milvus 分片、整文逻辑身份与失败可见性已经实测；评分不承诺与其他引擎数值一致。

Python 只读 MCP 默认关闭；原始包如含根 `_manifest` 附件，MCP分发明确拒绝，原始 ZIP
下载仍可用。未升级 FastMCP 依赖，未实现完整 Skills 规范认证、远程来源治理或 Agent 沙箱。

现无技能版本需要历史迁移；本机一个空空间保持原样。未执行跨部署全空间迁移、旧 Go
七表删除或生产数据清理。旧 Go 资产实现仅在核心模式只读并排空既存任务，退役另行处理。

## 前置与历史记录

文件批删正式合同 `bdbe93e0`、`c039e005` 已接收，见[删除合同](../references/file-deletion.md)
及[验收](../ragflow-porting/file-deletion-acceptance.md)。Go 模型前置 `4ba652f3` 已交接，
保持 `model_service.go` 的现有公开签名；新技能绑定在边界适配。

原共享方案的提交为 `c8087791`、`0342420b`、`c2a7d344`、`a940e8a3`、`bc1c9ccd`、
`5419f954`，Web 为 `326f4748`；调整计划为 `eaec4e23`。这些历史测试不能证明本轮收敛完成，
旧共享数据库/跨读方案已被本轮独立部署合同替代。
