# b777e502 后二十项本地集成

2026-12-12 按第一父历史复核 20 项、145 条路径变动。排除 `b777e5029139ba875ba5cb59a309312ed5a0be03`，已派末项和连续本地验收均到 `5046626c1796ae832b391a2cfd09d716d349b040`。冻结上限仍为 `519e7d98a5651564d4e35d6648f006cba4baaf4f`。下一项 `d89e29fba8ed56cf62d783ca3268490800bb9924` 更新 Go 开发文档，未派发。

受验后端 `131ccaedb5a541797b5e05a9ee108bd855d531b7`，Web 与 consumer pin `3f9294773497f963c69aae3bb72e2d19c302a9ea`。验收后追加本账本与进度索引。所有候选保留在本地提交历史中。远程 `ci-required` 待运行。

## 逐项结论

表内均为适用范围的本地验收结果。企业占位单列，未作为可用服务计入。

| # | 上游 | 路径 | 负责线 | 用户任务或工程范围 | 处理和验证 |
|---:|---|---:|---|---|---|
| 1 | `02cc1d643` | 3 | G/M | 沿用已选择的对话模型 | parseChatCommand 省略 WITH 时保留当前 ID 或 provider/instance/name，显式覆盖仅影响本轮。五次 CLI HTTP 断言含超大整数和三段名。 DefaultModelInput、defaults_for_owner、chat_service 已按主体解析稳定 ID 或三段名。生产 ID 为不透明字符串，拒绝跨租户复用。 现有模型设置与首页连发两轮经登录用户的已存实例到达受控适配器。 |
| 2 | `4e0db3053` | 7 | H/C/W/I | 渠道管理与受管数据 | ChatChannelHandler 五个 CRUD 入口经 AuthMiddleware、ChatChannelService 和 DAO，空库建表。独立 Go 表默认启用，Python 受管表默认草稿，已有绑定、凭据和不全的控制面关系受保护。 chat_channel_api 和 ChannelControlService 按租户管理凭据、目标和代次。独立 PostgreSQL 验证授权、停用和复用边界。 渠道页从服务端读平台清单。浏览器核新增、编辑、绑定、启停、删除、失败重试和重新读取。 |
| 3 | `2856cde2d` | 5 | S/F/I | 单个与批量删除聊天助手 | DeleteChat 和 BulkDeleteChats 仅操作有效的自有行。保留正确的 ListChats 过滤顺序，移除 POST /v1/dialog/rm。JWT 与普通 API token 验证重复、混合范围和显式全删。 chat_api 使用请求内事务，部分失败返回 failed_ids。SQL 核对团队对象和历史保留，非法选择零误删。 Studio 保留失败对象名称和选择，可对剩余对象重试，刷新后读回实际结果。 |
| 4 | `9eb7cee47` | 11 | S/F/I | 受限搜索详情链接 | GET /api/v1/searchbots/detail 进入 SearchbotDetail，在公开组内校验唯一、绑定资源的 beta 凭据，拒绝普通 key、错源、错对象、重复和撤销。 bot_api 与授权服务分别处理详情链接和已有 beta 消费者。详情权不扩成提问、检索、文件或其他资源权限。 所有者从私有工作区创建、复制与撤销详情链接，访客只读。带旧凭据的私有 URL 在请求详情前拒绝，后台刷新保留草稿。 |
| 5 | `0e6b28a7f` | 11 | G/M | 角色默认模型与真实目录 | 管理 CLI 支持查看、设置和重置角色默认模型的语法和请求，真实管理员路径明确拒绝不支持的写入。实际可用目录经过用户与管理员身份验证。 provider_api 与 provider_catalog 提供按区域和能力过滤的目录，set_default 按用户存储。实测管理员角色默认模型路径未开放。 设置页验证目录、本人默认模型与管理权限。未向用户提供跨角色默认模型写入。 角色级默认模型读取、设置和重置受企业服务限制，Go 管理端 501，Python 无该路由。 |
| 6 | `c849c76f8` | 6 | F/S | 助手独立的 Top K | ApplyDefaults 和设置更新保留已存上限，JSONB 更新避免 GORM 扫描失败。Go 检索使用当前助手 TopK，独立空库验证两次变更后省略仍为 63。 同步和异步 dialog_service 检索消费助手 top_k。新设范围 1 至 2048，未设默认 1024。既有 3000 在存储和表单保留，检索回退 1024。两端拒绝错误类型和越界输入，授权后重开并从 SQL 核对。 聊天设置在实际嵌套表单中绑定字段。浏览器分别保存、切换和重开两个助手，受控检索入口读到各自上限。 |
| 7 | `a4fcc988e` | 1 | M/W | 渠道与模型多语言文案 | 中文、英文和韩语预览按实际词条处理。核对渠道、昵称校验、模型编辑和返回条数，统一兜底计数。产品不提供法语语言项。 |
| 8 | `06ededb26` | 7 | R/D/J | Go 构建、工作流和数据集标识 | build.sh 的受测入口、工作流顺序/循环/并行取消和恢复状态、SiliconFlow 布尔请求、分块测试 SQL 签名与 UUID 规范化均已核。保留父工作流的取消句柄，子任务完成不会提前关闭它。 保留现役取消终态和模型策略。dataset_api 接受标准和无连字符 UUID，拒绝 Nil，历史业务键仍按权属读取，标签聚合先授权。 现有知识库按返回 ID 导航，浏览器到真实文档页并核 SQL 和索引。内部构建、取消和模型载荷无需新控件。 |
| 9 | `b661e9c19` | 11 | G/M | 管理与个人供应商 | 管理命令按管理员连接选择路由。用户 PUT /providers 仅登记名称，DELETE 按所有者校验。独立验证真实目录、管理拒绝和个人实例。 provider_api 和 model_provider_service 已分离用户供应商注册、实例凭据和模型。重复、非法多余字段与跨用户删除均受保护。 个人设置可注册、检查和管理实例。认证后回读，未引入跨用户供应商编辑。 跨用户的供应商、实例和模型管理写入属于企业占位，不计作可用操作。 |
| 10 | `9f9433e21` | 1 | R | ARM64 的 SIMDe 头文件 | 发布矩阵在 Windows 构建中校验 SIMDe 0.8.2 归档，安装至 MINGW_PREFIX 并使用原生 include 路径。核工作流语法及本机 Darwin arm64 构建，Windows 未原生执行。 |
| 11 | `d8ee1ffaa` | 2 | F | 切换智能体不闪现旧图 | 编辑器、嵌入和分享按身份与路由隔离状态。布局阶段清理旧图和选中项，空图、迟到响应、失败恢复及未编辑不保存经 Chrome 和请求记录复核。 |
| 12 | `11e14a835` | 2 | R | 线程池传递上下文 | common/misc_utils.py 的 thread_pool_exec 每次 copy_context，ctx.run 绑定位置和关键字参数，核验上下文隔离、异常与取消边界。 |
| 13 | `2362210ca` | 29 | L/I | 统一日志、轮转和敏感字段 | common.Init、FileOutput、GinLogger、启动命令和代理执行链共用全局级别。文件和终端各一份，避免 URL、脚本、用户内容、凭据等直接输出。验证真实入口、轮转、并发和拒绝。 生产服务配置文件轮转和安全访问日志。管理 ASGI 装配 AccessLogMiddleware，登录和动态级别检查核未授权、非法值与读回。 |
| 14 | `dec2ce4a6` | 12 | G/M/I | 实例改名和模型管理 | 统一用户与管理 CLI。GET/PUT /providers 无尾斜线，模型名支持路径，POST AddModel，PATCH AlterModel。实例重名冲突回滚，密钥省略不清空，关联默认同步维护。 InstancePatch、patch_instance 和 patch_model 以稳定 ID、所有者锁及事务更新。独立 SQL 校验凭据保留、引用、重名失败和越权零写入。 模型设置页核已存连接、行内改名、重名恢复、草稿和默认项，重开后读回新名称。 管理端余额、检查及实例和模型操作中的企业占位明确拒绝，不回显敏感输入。实际可用目录和个人操作单独计验。 |
| 15 | `e15130534` | 5 | G/M | CLI 默认公钥与连接参数 | 内置默认登录公钥，--key/-k 限启动连接，api_key、key_file 分开。拒绝旧字段。skills --key、search -k 和 bearer 语义保留。 现役 Python 登录使用内置公钥密文与服务端解密，用户、普通管理尝试和合法管理员分别验证。 Web 现有用户和管理员登录页传输密文并处理拒绝，CLI 文件参数不在页面暴露。 |
| 16 | `aba5d172b` | 16 | C/N/W | WhatsApp 扫码与会话隔离 | 生产 supervisor、worker、binding bridge 和 Node 网关联用受控对端。验证二维码失效、断开重连、跨代绑定、私聊策略、去重和发送失败，未连接真实 WhatsApp。 设置页按当前绑定代次请求扫码，关闭或失活时清除，核授权、恢复、窄屏和二维码遮罩。 |
| 17 | `a4f325be2` | 2 | J | 会话上传和旧路径退出 | REST /api/v1/documents/upload 使用 file，SDK /api/v1/files/upload_info 使用 files。补活动主体校验，停用身份拒绝。旧 /v1/document/upload_info 返回 404，独立回读对象和授权边界。 conversation-upload 已使用新入口。浏览器上传并在实际后端读回，未增加旧地址回退。 |
| 18 | `643cb4788` | 4 | G/M | 管理员用量输出与索引统计 | CLI 按 storage、quota 和 index 解码结果，保留大整数与错误。管理企业响应视为失败。Elasticsearch GetIndexStats 使用实际索引验证。 管理用户的三个企业路径未开放。现役网关 overview、usage_summary 有独立授权和计量边界，按自身实际能力验收。 设置中的网关用量和权限沿用现有产品，未宣称可查询跨用户存储、配额和索引。 按邮箱查询存储、配额和索引仍为企业占位。受控成功响应只验证输出协议，真实管理服务返回错误。 |
| 19 | `6cbd069ea` | 6 | D/J/I | 按文档管理分块 | chunk.NewChunkServiceWithModels 接管理操作，查询和 Ask 共用已授权检索。按库、文档、块校验，支持列表、单读、更新、切换和批删，退出旧路径。 chunk_api 在写锁下重读文档。停用后允许编辑但强制保持隐藏，禁止单块或整批重启，新增时继承文档状态。 文档页可管理停用块，显示不可启用原因，检查失败恢复、范围和检索结果读回。 |
| 20 | `5046626c1` | 4 | D/J/I | 批量启停文档 | DocumentStatusAuthMiddleware 与 BatchUpdateDocumentStatus 逐文档加锁核属，处理重复、部分失败、同态修复、索引回滚、并发胜者及母块排除。 沿用 document_status_service，补 Elasticsearch DSL 与 ObjectApiResponse 解包以及停用文档保护。SQL、索引和副作用独立核对。 批量操作后刷新文档和块状态，部分失败可重试。停用后区分查看、编辑与重新进入检索。 |

## 组合与边界

- Go 编译与 vet、四个入口、实际启动、CLI、日志、工作流及模型的定向 race 回归通过。真实路由配合隔离数据库验证。发布流程验证六项矩阵、脚本、actionlint 和 Darwin arm64 的原生 DOCX 解析。Windows 两架构有交叉链接和导入表证据，原生执行留 CI。
- Python 改动文件 Ruff 检查、格式、类型、导入和异步数据库检查，业务单测及定向集成通过。使用 `REQUIRE_SERVICES=1` 与独立的 PostgreSQL、Redis、MinIO、Milvus、Elasticsearch 和 Infinity。实测写入、故障补偿、并发、停用边界和附件授权。OpenSearch 未实测。未执行全量后端门禁。
- Web 构建、体积与循环依赖、文件阈值、lint 和 `test:ci` 通过。#4 首轮旧夹具把凭据带入私有路由，修订后与拒绝场景一同复跑。Memory 一次异步失败经单独和组合复跑通过。浏览器在中英文、明暗和窄屏下验证主路径和失败恢复。#2 与 #16 的交付边界见 CHN-P19。
- #6 的空库 Go 迁移中，`t_ai_dialogs.prompt_config` 默认值与回填 SQL 因引号各报一次 42601。有效表单显式写入 JSONB，创建、修改和重开均通过。未处理该既有迁移警告。部分 Python 测试在解释器退出时另有第三方 LiteLLM 析构异常，退出码为 0，进程组和目录清理单独读回。旧 Top K 超出 2048 时可原样保留，检索取 1024。
- #5、#9、#14 和 #18 中的企业接口仍不提供实际跨用户写入或统计。受控适配器、模拟消息对端与本机回环不证明真实供应商、外部消息投递或生产部署。G 早期宽过滤误选无关的 Agent 目录标签集成测试，其专用固定端口未使用，该测试不计入本批证据。

逐项报告、原始失败、命令退出码、各端读回和清理记录见本机批次 `20261212-batch-after-b777e502` 的 `acceptance.json`、`evidence/I/` 和 `delivery-complete.json`。
