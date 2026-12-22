# 技能资产库合同 v1

本文件约束 `multirag-assets-v1` 资产扩展协议；显式入口为 `/api/v1/skill-assets`。
Python 的版本、活动发布、任务与索引增强继续使用此协议。
RAGFlow 兼容核心另见 [CORE_CONTRACT](CORE_CONTRACT.md)，不得把两种协议混合解释。
当前验证及部署限制见 [PROGRESS](PROGRESS.md)。

## P8 技能使用

`/api/v1/skill-use` 是登录会话使用现有技能的只读入口。发布、索引和权限沿用各自协议，别名不参与解析。租户开关 `skill_use.discovery`、`activation`、`suggest` 分别控制发现、激活和推荐。核心目录要求明确的授权空间，资产按活动发布，Studio 按现有个人、团队和内置范围。MCP 的读取权限不授予使用或执行权限。

| 请求 | 行为 |
| --- | --- |
| GET /options | 可用来源、空间与宿主能力 |
| POST /discover | 按 `provider`、`space_id`、`host` 和查询筛选名称与描述，普通页最多 24 条，按目标建议最多 3 条 |
| POST /preview | 以 `address`、`host`、`files` 和可选 `expected` 核对版本与实际内容。只允许 `references/` 下最多三个不同的 UTF-8 文本、Markdown、JSON 或 CSV 文件。返回可核对的版本与使用上下文 |

`pin` 含 `provider`、`space_id`、`skill_id`、`version_id`、`version`、`digest`。资产使用活动版本与包摘要，核心使用当前目录内容并核实空间修订，Studio 映射可用的 `cairvo-skill/1` 运镜或片名。激活传 `{pin, files, implicit}`，最多四个不同技能。合并上下文按服务端 UTF-8 JSON 最多 16384 字节。自动建议尊重显式触发策略，激活时重验。引用、资源或权限失效会阻止使用，禁止回退到另一个版本。

`POST /v1/llm/enhanced_chat_sse` 的可选 `methods` 只允许当前 Web 用户、当前租户的纯文字轮次，禁与文件、图像、MCP 或搜索工具组合。模板处理后才把不可信资料作为最后一条用户消息的数据注入。流响应头 `X-Cairvo-Methods` 是排序键、紧凑 UTF-8 JSON `{"receipts":[...]}` 的 SHA-256，各项只包含固定引用、实际路径及推荐标记。非流结果返回 `method_receipts`。这份回执只证明接收了选定资源。返回内容和作品须另行评估。项目端接入详见 [P8](../creative-studio/P8.md)。

### 从剪辑提炼、核对及导出

提炼和跨项目使用均沿用既有 Studio 技能版本。仅本人仍可用的当前本地版本可导出，下载前重新核对包摘要。预览不派单。HTTP 参数、文件和计数口径见 [Studio P8](../creative-studio/P8.md#从作品提炼与复用技能)。

### 从知识编译结果提炼个人技能

租户开关 `skill_use.knowledge` 控制作者入口。选用还受发现与激活开关约束。绑定到当前身份、数据集、节点、生成批次及来源摘要，使用现有 `CompilationRow` 的私有 `method` 域。不新建表，不把试用稿、段落或指令写进全文索引。用于调用的 `provider=knowledge` 只允许显式选用，禁止附件、自动触发、团队共享与脚本执行。当前发布版和一份试用稿各自保留，撤回或替换后旧引用不能继续派发。历史任务保留原有回执，入口不提供旧版规则全文档案。

`/api/v1/datasets/{dataset_id}/compiled-methods/{node_id}` 只供登录会话，返回禁止缓存。节点采用编译器的 16 或 32 位十六进制标识。所有改动带最新 `head`，冲突需重新读取。

| 路径 | 内容 |
| --- | --- |
| GET 节点 | 批次、来源、试用稿和已发布技能。源文变化时列出必须重新引用的规则。原输入不可访问时拒绝读取 |
| POST /sources/{document_id} | 按文档、页和可选关键词查找可引用原文。每页 8 条，摘录最多 1800 字符，校验摘要覆盖完整段落。整篇不超过 32 条时对规范化文字做子串查找，更长文档沿用原生检索 |
| POST /rehearse | `source` 与 `draft`。1 至 6 条规则各自绑定原生段落。区分原文与人的解读。试用适用、排除两类任务，实测样例的字符数、行数和词语限制。检查为确定性规则，没有模型费用 |
| POST /publish | 仅接受当前通过试用的 `trial` 摘要和明确的 `confirmed=true`。发放单调版号、独立版本标识和固定摘要。只对本人可用 |
| POST /withdraw | 指定当前 `version_id` 撤回。保留另存的试用稿，不复用旧版号 |

使用时只传已核准的技能说明。原文、文档名、试用示例与 `private_exclude` 的禁用词不进入说明，其他外发字段重复使用同一禁用词也会拒绝。此项检查不识别改写、隐喻或人为抄入的其他内容。作者应逐项审阅实际外发预览。

编译器保存每次构建标识与输入文档标记。旧产物缺少标记时以清单摘要绑定，仍要求有效原文、明确引用和试用。所有涉及的文档、成员资格、批次、原文和活动发布在使用时重新核对。源文改变后旧版暂停，需重新引用、试用和发布。普通树和节点读取也核对已记录的输入。旧清单无完整输入记录时无法复原早期所有来源。停用文档时已打开的视图可能在下次刷新前短暂留存，服务端不会仅凭前端缓存批准请求。

### 本人登录可见的空间

`capabilities.session_spaces` 仅在 Python 的资产管理会话中为真。创建空间时可指定 `session_only=true`，由现有受管根目录 `skill_session_space` 绑定创建者。列表和详情会返回该标记。默认不选中，不提供就地转换。选择后只允许本人 Web 会话按原权限访问。使用 API Key、MCP 分发（包括转发会话）和旧 Go 资产读取时，空间、文件、版本、搜索以及个人任务均不可见。客户端只能主动降低权限，不能自行声明 Web 身份。

安装、启用、删除、批量任务和重试均保留可见范围。删除后仍在回执中保留限制。根目录缺失或归属异常时拒绝正常读取。已登记且匹配根目录的清理任务在目录已消失时可继续核查残留。后台重读任务目标的租户、空间、发布状态与版本身份。已启用的版本不能单独删除。拒绝清理时不修改无权操作的资源。过期上传仅对同一任务绑定的暂存或安装失败版本安排清理。

### 外部包的预览与固定安装

仅在 Python 资产空间的登录会话可用。租户同时开启 `skill_use.discovery` 和 `skill_use.imports` 后，`reviewed_imports` 为真。路径前缀为 `/api/v1/skill-assets/spaces/{space_id}`。核心协议、匿名请求和 API Key 不复用此入口。所有响应禁用缓存。普通本地上传与历史发布不自动获得检查记录。

| 请求 | 行为 |
| --- | --- |
| POST /imports/preview | multipart 中的 `source` 是一个 JSON 字符串。多目录先返回 `choices`，指定一个 `root` 以后才生成该目录的检查结果 |
| POST /imports/install | 重新提交来源、内容与选择，同时带上 `expected=review.receipt` 和 `Idempotency-Key`。GitHub 带预览返回的完整 `revision`，ClawHub 带固定的 `release`。返回 202，沿用安装任务 |
| GET /versions/{version_id}/inspection | 返回已安装版本、内容摘要、当时的静态记录和按当前权限核对的关联项。早期版本检查记录可为空 |

- `kind=github` 指向公开的 `owner/repo`、GitHub 目录、文件或 skills.sh 详情链接。`skills.sh` 仅提供仓库和末级目录名。只从 GitHub 公开快照取文件，固定公网地址，禁用重定向、环境代理和隐式凭证。归档路径核对 ZIP 注释的完整 40 位提交。可指定提交和子目录，切换相邻目录保留固定提交。无任意下载 URL、远端写操作或自动跟新。
- 明确指定 GitHub 子目录和 40 位提交时，可先查 [Trees](https://docs.github.com/en/rest/git/trees) 校验提交、条目类型和路径。目录树至多 2 MiB，不接受截断。目标至多 6 个文件时仅取选定的 [Blobs](https://docs.github.com/en/rest/git/blobs)，逐个校验长度、Git 对象标识，最终仍按 SHA-256 清单签收。文件更多时走受限归档路径。网络故障、限流或内容不一致时拒绝本次下载。匿名请求适用 [GitHub 额度](https://docs.github.com/en/rest/using-the-rest-api/rate-limits-for-the-rest-api)，检查和确认各自重新读取。可改用下载好的 ZIP。
- `kind=clawhub` 接受 `@owner/slug` 或 `https://clawhub.ai/owner/skills/slug`。只接受单根 `.`。预览可留空 `release` 以解析当时的版号，也可指定完整上游版号。本地 `version` 独立。请求限制在固定 HTTPS 主机，按已核验的公网地址连接，不跟随重定向，不转发环境凭据。每次检查共用 25 秒截止时间。仅报告查询的连接或读取超时、无 `Retry-After` 的 502、503、504 在还剩至少 2 秒时可等待 250 毫秒后重试一次。限流、判定、包下载和安装均不自动重试。
- [读取和检查](../../api/skills/clawhub.py)在每步指定 `ownerHandle`，核对发布者、技能名、版号和发布时间。分别读取技能级限制、版本扫描和固定版本的 `/verify`。`/verify` 使用 ClawScan 的结果，不能代替 SkillSpector。已知限制、结论矛盾、可疑、扫描不全或核验不通过时，预览返回 `rejected` 和空的 `review`，在下载前停止。安装复查被拦截返回 422。来源或文件不一致返回 409。上游不可用时不得改用上次报告。
- 检查通过后对照版本与核验清单，逐项匹配 ZIP 的路径、字节数与 SHA-256。另核对 `_meta.json`，仅当清单明确标记时允许额外的自动生成 `skill-card.md`。两者均不进入作者文件。回执分别记录平台摘要与下载包摘要，不将两者等同或宣称验证了作者签名。检查结果包含上游扫描时间、许可标记和风险提示，包内许可独立显示。存档使用安装时的记录，权限与关联另查。复验见[单元](../../tests/unit/test_skill_clawhub.py)与[集成](../../tests/integration/test_skill_imports.py)。
- `kind=zip|markdown|directory` 通过重复 `file` 字段上传。目录传同序 `paths`，根目录写为 `.`。最多 100 个技能根和 1000 个文件，单文件 5 MiB，压缩包与展开内容各最多 50 MiB。仅接受存储或 Deflate 的普通文件。路径正规化，拒绝链接、特殊文件、根外路径与别名冲突。内嵌技能单独列出，不并入外层包。
- 本地 `version` 使用 SemVer，独立保留上游声明。预览列出目录、摘要、文件、作者与许可声明、只读正文节选、工具和依赖、定位到文件的风险提示，优先与已启用的版本对照，没有活动版本才取最近创建且安装成功的版本。后者返回 `difference.previous.active=false`，只参与差异计算。未启用的安装项不能满足关联依赖。最多各 96 个依赖或检查项。同空间关联最多三层、16 条边，显式展示缺失、循环、无检查记录和版号不符。不下载、启用或运行关联项。
- 安装在已有空间锁内、幂等重放判断后重算签收内容。选定包、对照版本、启用状态或关联结果变化返回 409，必须重新核对。静态检查阻断项不可安装。其余版本只保存快照，写入原有 `manifest.inspection`，无新增表。用户另行启用后才可进入已有发现和指导流程。脚本、二进制与未知指令不会获得工具权限。静态检查不能证明运行安全，模型是否正确使用需要独立验证。

### 受限的部件试渲染

[操作接口和回执](../creative-studio/P8.md#部件试渲染)只适用于已登录的作品所有者，使用 Python 资产的活动版本。安装、索引、启用、文字指导与本次运行分别判断。操作方把允许的运行方式与**完整包摘要**绑定，仅通过静态审查不会进入执行名单。离线服务、无法核对的镜像、缺少能力或未启用的版本都没有脚本回退路径。MCP、普通对话、核心目录、未知宿主配置不获得此执行权。

- 租户必须具备 Studio、制作和创作技能权限，同时开启 `skill_use.imports`、`activation`、`render`，配置 `render_socket` 的绝对路径和 `render_image` 的完整镜像 ID。默认关闭。套用配置前参阅[隔离工作进程与部署边界](../../agent/sandbox/studio/README.md)。
- 只读选择、预览、手动批准、解码校验、保存分开记录。一次成功不能使该包永久获得验证。检查依据包括 `studio-render/1` 的执行环境、工具版本和依赖锁摘要，安装版本，Studio 画板版本，输入摘要和实际文件摘要。
- 每次任务只处理当前本人画板的有限几何参数与获准的两个文件，无远程下载、模型调用、素材原件、访问令牌或任意依赖安装。重新下载临时输出和保存时都检查活动版本。用户明确保存后的作品素材按项目访问边界管理。撤销技能不删除已保存作品。

## 范围与所有权

资产管理提供空间 CRUD、不可变版本包、目录和文件读取、下载、安装、显式活动版本、模型配置、索引和检索、重建、卸载及空间删除。安装本身不执行代码，也不向 Agent 注入正文。P8 使用与来源能力以本页上方各段及租户开关为准。

Python 继续是当前生产入口。Python 与 Go 使用独立数据库和文件、对象、索引命名空间，
不再直接跨端读写资产或共用任务。下述七表与物理索引格式是 Python 扩展实现，
由 Python 模型与 Alembic 管理；Go 新核心不依赖这些表。
已有 `backend_owner` 字段和约束保留，Python 只访问 Python owner 数据，不迁移或删除旧数据。
旧 Go 资产协议仅用于过渡：核心模式下只读，worker 排空已存在任务，响应能力给出
`writable:false`。客户端必须遵循该字段，不能仅用 owner 相同判断可写。

首期空间仅属于鉴权得到的 tenant；不提供跨 tenant 分享、公共库或 KB 权限继承。
Python 复用 `async_current_tenant_id`；Go 必须保持 JWT/API-key 对 tenant 的等价映射，
不得信任请求体 tenant_id 或任意 X-tenant-id。不存在及越权资源统一 404。

## 身份、版本和包

资源 ID 为服务端生成的 32 位小写十六进制字符串；模型 ID 是数据库 BIGINT 的十进制
字符串，避免 JavaScript 精度丢失。名称不承担索引身份，重命名不改变 ID 或对象地址。
空间名 trim 后为 1–128 字符，name_key 为 Unicode NFC + casefold 后值。
技能名为 1–64 位 `[a-z0-9]+(?:-[a-z0-9]+)*`；名称和 SKILL.md frontmatter name 必须相同。
版本为完整 SemVer（包括合法 prerelease/build）；版本字符串精确唯一。
同版本同内容摘要且activate相同的重试返回已有结果，不同摘要返回409/`VERSION_CONFLICT`。
相同版本但activate不同返回409/`VERSION_ALREADY_INSTALLED`；改用显式活动版本端点。
已发布版本不可原位编辑；内容变化创建新版本。不存在破坏性 force 或跳过服务端校验。

根目录必须有 UTF-8 `SKILL.md`，包含 YAML mapping frontmatter 的 name、description；
不执行 YAML 标签或模板，description 最长 4096 字符，tags 为最多 32 个字符串。
文件路径为 NFC POSIX 相对路径（最多512个Unicode字符，每段最多255字符），禁止绝对路径、反斜线、空段、`.`、
`..`、NUL、控制字符、重复规范路径、软链及特殊文件。ZIP 不自动剥离任意顶层目录，
拒绝加密包。最多 1000 个文件、单文件 5 MiB、总展开字节 50 MiB；压缩上传也受
50 MiB 限制。边读边检查上限，不能仅信任 ZIP header、Content-Length 或客户端 manifest。
二进制资源可以保存和下载，但只提取有效 UTF-8 文本参与索引；响应告知被跳过的二进制数量。

规范 manifest 的 files 按 path 的 UTF-8 字节排序，每项为 path/sha256/size；
content_digest = SHA256(每项 `path + NUL + sha256 + NUL + decimal(size) + LF` 的连接)。
摘要和大小均由服务端验证。来源只记录 `source_kind=local`，不保存访问凭证。
索引从持久 manifest 读取真实内容；不接受客户端拼接的任意索引正文。

## HTTP 约定

根路径 `/api/v1/skill-assets`。`/api/v1/skills` 只按显式部署配置绑定协议，消费者不探测猜测。成功 JSON 为 `{code:0,message:"success",data:...}`。
同步成功 HTTP 200；异步受理 HTTP 202。错误 HTTP 400/401/404/409/413/422/503，
body 为 `{code:<相同HTTP整数>,message:<安全说明>,data:{error_code:<稳定字符串>}}`。
日志与对外错误不得包含 API key、DSN、源凭据或包正文。所有列表 page 从 1 开始、
page_size 默认 20、最大 100；排序有稳定 ID 次序兜底。时间字段 create_time/update_time
均为 UTC Unix 毫秒。`Idempotency-Key` 为 1–128 ASCII 可见字符；长操作要求提供并保证
幂等重放。同步创建/更新不维护幂等账本；更新使用 revision，创建重名返回冲突并由客户端
读回确认。同 tenant+kind+key 的长操作不同规范请求摘要返回 409/`IDEMPOTENCY_CONFLICT`。
终态失败不会因重复同键请求偷偷重新执行；使用 retry 端点。

同内容去重使用新幂等键时，将键与规范请求摘要绑定至原operation的
`payload.idempotency_aliases`，不增设第八张表。主键与别名均在事务级advisory lock
`hashtextextended('skills-request:'+tenant+':'+kind+':'+key,0)`下查验；同键其他请求仍409。
写别名与worker更新payload必须合并，不能覆盖彼此字段。需要重新锁定operation时先释放
space锁，统一operation→space顺序，避免上传去重与worker死锁。

| 方法与路径 | 输入 | data |
|---|---|---|
| GET /capabilities | — | backend、writable、schema_version=1、sources=[local]、search_modes、search_available、storage_available |
| GET /models | — | models: `{id,name,provider,type,max_tokens,available,reason}`，仅当前 tenant 已启用 embedding/rerank；不含凭证；reason为安全能力码或null |
| GET /spaces | page/page_size/keywords | spaces,total,page,page_size |
| POST /spaces | name,description(默认空) | space |
| GET /spaces/{space_id} | — | space |
| PATCH /spaces/{space_id} | name?,description?,revision | space；过期 revision 冲突 |
| DELETE /spaces/{space_id} | — | accepted operation |
| POST /spaces/delete | ids（1–100个） | accepted operation，逐空间结果 |
| GET /spaces/{space_id}/skills | page/page_size/keywords/sort=name或create_time/desc | skills,total,page,page_size；SQL资产事实 |
| GET /spaces/{space_id}/skills/{skill_id} | — | skill,versions（完整版本元数据，不含字节） |
| POST /spaces/{space_id}/versions | multipart，见下文 | accepted operation |
| PUT /spaces/{space_id}/skills/{skill_id}/active-version | version_id或null,revision | accepted operation；null显式撤销活动版本 |
| DELETE /spaces/{space_id}/skills/{skill_id} | — | accepted operation，卸载全部版本 |
| POST /spaces/{space_id}/skills/delete | ids（1–100个） | accepted operation，逐技能结果 |
| DELETE /spaces/{space_id}/versions/{version_id} | — | accepted operation；活动版本返回409/ACTIVE_VERSION，须先切换或撤销 |
| GET /spaces/{space_id}/versions/{version_id}/files | — | files: `{path,size,sha256,media_type}` |
| GET /spaces/{space_id}/versions/{version_id}/file | path | 原始字节，安全Content-Type、nosniff、鉴权后下载 |
| GET /spaces/{space_id}/versions/{version_id}/download | — | ZIP；精确manifest路径与内容，Content-Disposition |
| GET /spaces/{space_id}/config | — | config |
| PATCH /spaces/{space_id}/config | 配置字段及revision | config,requires_reindex；不隐式破坏旧索引 |
| POST /spaces/{space_id}/reindex | — | accepted operation |
| POST /spaces/{space_id}/search | query,mode=keyword/vector/hybrid,page,page_size | skills,total,total_relation,mode,generation_id |
| GET /operations/{operation_id} | — | operation |
| POST /operations/{operation_id}/retry | — | accepted operation，失败项重试，已完成步骤不重复计数 |

`space`：id,name,description,backend_owner,state,revision,root_folder_id,
active_generation_id（可null）,create_time,update_time,session_only?。
`skill`：id,space_id,name,description,tags,active_version_id（可null）,state,revision,
create_time,update_time。`version`：id,skill_id,version,content_digest,state,index_state,
file_count,total_size,create_time,update_time。
`accepted operation`：operation_id,state,resource_id（可null）。
`operation`：id,kind,state,phase,attempts,resource_id,progress,result,error,create_time,update_time,installation?。
state 为 pending/running/succeeded/partial/failed；result含逐项
`{id,state,error_code?,retryable}`。非终态 GET 不具副作用；客户端可轮询，终态停止。

成功安装的任务可附 `installation={space_id,skill_id,version_id,name,version,active,index_state}`。服务端每次读取都核对当前可见的受管根目录、任务目标、技能、成功安装版本及结果中的身份。失效后省略，原始任务结果仍保留。前端仅在这些标识一致时给出固定版本链接，过期链接要求明确重选，禁止悄悄切到其他版本。窗口间只广播失效信号，实际内容与权限须重新请求。

search.skills每项为 `{skill_id,version_id,name,description,tags,version,score}`。
progress固定为`{completed:int,total:int}`；error为null或`{error_code,message,retryable}`。
result为`{items:[{id,state,error_code?,retryable}],skill_id?,version_id?,index_state?,skipped_binary_count?}`。
resource_id：install/delete_version为version ID，activate/delete_skill为skill ID，
reindex/delete_space为space ID，批量删除为null。kind枚举install/activate/reindex/
delete_version/delete_skill/delete_space/delete_skills/delete_spaces。
phase枚举staging/sealed/indexing/cleaning/done；没有字节输入的任务从sealed开始。
所有长操作端点（包含已成功的幂等重放）固定HTTP202和accepted形状；revision为JSON整数。
Web专用严格envelope校验应对成功状态200/202分别校验；非2xx解析上述错误envelope，
以data.error_code构造可消费错误，不能套用只允许HTTP200的旧rest200校验。

上传 multipart：字段 `manifest` 为 JSON `{name,version,activate:false,files:[{path,sha256,size}]}`；
目录模式使用重复 `file` part，顺序与 manifest.files 一致（不依赖 filename）；
ZIP 模式使用一个 `archive` part，files 可省略，由服务端生成并校验；两种模式互斥。
activate=true 是明确请求发布此版本，配置embedding时只有文件与索引准备成功才切换；
未配置embedding是显式例外：文件installed即可设为active并发布/下载，操作结果明确
index_state=unindexed，不能报告可检索；非空搜索返回503/INDEX_NOT_READY。
后续 config + reindex 将索引活动版本。无活动版本的技能不出现在检索结果中。

config：revision,embedding_model_id（可null）,rerank_model_id（可null）,top_k(1–100),
vector_weight(0–1),similarity_threshold(0–1),fields。
fields 为 name/tags/description/content，每项 `{enabled:boolean,weight:number}`；
权重0–10，至少一项enabled且正权重；默认3/2/1/0.5，content默认禁用，其余启用。
未提供字段不变，null仅用于明确清空模型引用。引用同tenant启用且类型匹配的
`t_ai_tenant_models.id`。同名模型通过各自的注册 ID 选择具体 provider 实例。
模型、维度、字段配置变化增加config revision，新generation完成前继续使用其快照旧配置。
所有配置字段均进入generation快照；变更后requires_reindex=true。模型 ID 在 API、
generation 快照和 SQL 中均为 32 位十六进制字符串。
rerank在配置后必须实际执行；故障返回明确错误，不能悄悄伪装为已rerank结果。

搜索总数为候选数，`total_relation=eq`或`gte`说明截断；不将top100当资产总量。
空query只允许keyword，返回SQL活动版本列表；非空搜索按模式真正执行。资产删除状态
在SQL读回中过滤，即使索引物理删除失败也不能泄漏已删除版本。索引不可用返回503，
不能回退成全部资产或伪装为空结果。

## Python 资产私有 schema

所有新表包含 create_time/update_time BIGINT 毫秒、create_date/update_date TIMESTAMP，
沿用本地 BaseModel；租约、删除时间为 TIMESTAMPTZ。IDs为VARCHAR(32)，revision为BIGINT。
以下描述 Python 私有持久结构；新增公开字段须同步消费者测试，不要求 Go 核心复制内部模型。

| 表（usr_ai下） | 字段（除共同时间字段） |
|---|---|
| t_ai_skill_spaces | id PK,tenant_id,created_by,name VARCHAR(128),name_key VARCHAR(384),description TEXT,root_folder_id,state VARCHAR(24),backend_owner VARCHAR(8),revision,active_generation_id nullable,deleted_at nullable |
| t_ai_skills | id PK,tenant_id,space_id,folder_id,name VARCHAR(64),description TEXT,tags JSONB,active_version_id nullable,state VARCHAR(24),revision,deleted_at nullable |
| t_ai_skill_versions | id PK,tenant_id,skill_id,folder_id,version VARCHAR(128),content_digest CHAR(64),manifest JSONB,source_kind VARCHAR(24),state VARCHAR(24),index_state VARCHAR(24),file_count INT,total_size BIGINT,deleted_at nullable |
| t_ai_skill_version_files | id PK,tenant_id,version_id,file_id,relative_path VARCHAR(512),content_digest CHAR(64),size BIGINT,media_type VARCHAR(128) |
| t_ai_skill_search_configs | id PK,tenant_id,space_id,embedding_model_id BIGINT nullable,rerank_model_id BIGINT nullable,top_k INT,vector_weight DOUBLE,similarity_threshold DOUBLE,fields JSONB,revision |
| t_ai_skill_index_generations | id PK,tenant_id,space_id,config_revision BIGINT,source_revision BIGINT,config JSONB,dimension INT,index_name VARCHAR(128),state VARCHAR(24),error JSONB nullable |
| t_ai_skill_operations | id PK,tenant_id,space_id nullable,resource_id nullable,backend_owner VARCHAR(8),kind VARCHAR(32),state VARCHAR(24),phase VARCHAR(32),idempotency_key VARCHAR(128),request_hash CHAR(64),payload JSONB,progress JSONB,result JSONB,error JSONB nullable,attempts INT,lease_owner VARCHAR(128) nullable,lease_expires_at TIMESTAMPTZ nullable,next_attempt_at TIMESTAMPTZ nullable,revision BIGINT |

唯一约束：space(tenant_id,name_key) WHERE deleted_at IS NULL；skill(space_id,name)
WHERE deleted_at IS NULL；version(skill_id,version)；version_file(version_id,relative_path)
及file_id；config(space_id)；operation(tenant_id,kind,idempotency_key)。
tenant+resource复合引用约束保证同租户归属；active_version必须属于该skill，generation必须
属于该space。数值范围与状态CHECK均入库，不能只靠HTTP校验。版本删除保留tombstone；
同skill/version不可改变digest或复用成不同内容。

状态枚举：space与skill为active/deleting/delete_failed/deleted；version为staging/
installed/install_failed/deleting/delete_failed/deleted；index_state为unindexed/indexing/
ready/failed；generation为building/active/retired/failed/cleanup_failed/deleted。
未标nullable的列均NOT NULL，JSON默认{}（tags与result.items为[]），计数默认0，revision
默认1；文本description默认空，state无默认值、创建时显式指定。deleted_at仅在deleted
终态赋值，删除中继续占名。循环复合FK命名并DEFERRABLE INITIALLY DEFERRED；
File绑定不使用会销毁版本历史的级联删除。任何包/活动版本/配置/卸载变更递增space.revision。

File source_type统一为skill_space/skill/skill_version/skill_file；对象使用实际File
parent_id与location映射。空间目录/技能目录/版本目录及文件绑定只由领域服务写入。
通用Files API不可上传到、移动出入、重命名或删除这些受管资源。

## 操作、删除和恢复

metadata与operation先在同一短SQL事务登记，再执行外部副作用。租约基于数据库时钟，
`FOR UPDATE SKIP LOCKED`认领到期pending/expired running，递增fencing revision；
完成写回要求lease_owner与revision仍匹配。长动作续租。进程内task只负责调度，
任务真值是SQL，重启可恢复。payload必须足以定位暂存对象，不能引用内存或本机临时文件。
上传写暂存前先登记operation，逐文件记录持久进度；失败保留可精确清理的manifest。
上传的staging不可认领；只有全部字节、manifest验证通过后才能sealed。崩溃半包标记失败
并精确清理，不能假装成完整安装。写回还须lease_expires_at>数据库now；失租停止写入。
每个attempt使用新generation/不可变对象地址；旧worker不能覆盖新attempt输出。
任务只处理当前后端拥有的资源；不能以批量接口绕过 owner 或 tenant 隔离。

索引构建使用全新generation和独立集合，以immutable skill/version ID作pk。
完成逐项计数、维度、hash和检索读回后，以space revision CAS切换active_generation。
源数据在构建期间变化则不发布过期generation，重新调度；不先drop当前索引。
旧集合清理失败需要持久记录并重试，不能让清理空桩表示完成。
activate用当前活动版本快照加候选version构建generation；最终CAS事务同时更新
skill.active_version_id、space.active_generation_id及revision，不能先改active再建索引。

删除先在SQL标记deleting/tombstone并阻止新写，所有列表、下载和检索立即隐藏；
依次清除全部相关generation索引、对象、File及关联、版本绑定，读回确认后到deleted。
失败保持隐藏、记录failed/partial，可重试；父目录只有后代清理成功才删除。
迟到的索引任务在写入及发布前校验revision/tombstone，不能复活资产。

现有文件批删合同：delete_files_async(uid,file_ids)返回(success,{success_count,errors})；
count为完整删除的唯一File行（含目录），不存在ID报错，失败后代保留祖先，合法兄弟继续。
跨存储非原子，errors不意味着零副作用。Skills内部清理适配此领域合同，不调用HTTP回环，
不在外层包事务，不解析errors字符串猜资源结果；结合操作记录按已授权绑定独立读回。
Go核心的独立删除保证见CORE_CONTRACT，不复用假成功engine Delete。正式交接证据记录在PROGRESS。

## 验收

### Python 资产 Milvus 物理格式

集合为`skill_<generation_id>`，与知识库索引独立。每个启用字段按UTF-8完整字符分块，
每块最多`min(8192, floor(max_tokens*0.8))`字节；不丢弃空白或截断文件尾部。
行主键为`SHA256(version_id + NUL + field + NUL + decimal(从0开始块序号))`前32位hex；
字段为id、version_id、skill_id、field、text、content_digest、vector、sparse。
前三个ID为VARCHAR(32)，field为VARCHAR(16)，text为VARCHAR(32768)，摘要为VARCHAR(64)；
vector为实际维度FLOAT_VECTOR/COSINE/AUTOINDEX，sparse由text的standard analyzer和BM25
函数生成，SPARSE_INVERTED_INDEX的k1=1.2、b=0.75。每块摘要为版本包摘要。
空集合通过所选模型对`skills`编码获取真实维度，不伪造向量。

每个字段按版本取最高块分；keyword归一为`max(0,BM25)/(1+max(0,BM25))`，vector为
`clamp(COSINE,0,1)`，按字段权重加权并除以全部启用正权重总和。hybrid按vector_weight
混合两种分数；先应用similarity_threshold，后对候选实际rerank。rerank使用每版本最高分
代表块，保留provider原始有限分数，不将单候选强制归零。结果分数降序、skill/version ID兜底。
每字段原始候选上限`min(16384,max(limit*4,100))`；原始或唯一候选达到截断条件时返回gte。
top_k为固定候选预算（1–100）；分页只切片同一候选池，不能随page扩大再rerank造成页间漂移。
候选窗口截断时标gte，不能据此请求无限下一页；资产列表分页与总量来自SQL，不受top_k限制。

当前首个适配后端为Milvus；其他引擎返回明确不可用。rerank先适配已严格验证的
OpenAI-API-Compatible/VLLM `/rerank`协议，要求完整唯一的results[index,relevance_score]；
其他provider的available=false，不将旧helper吞错返回零的行为视为支持。

对象存储首期支持具备严格get_bytes读回的MinIO适配器；包装层与底层均须满足此能力。
无此能力时storage_available=false，上传、读取和删除明确503，不用吞错的get判断对象不存在。
两端共读的加密格式支持既有RAGF AES-128-CBC/AES-256-CBC；须配置相同密钥与算法。
Go暂不支持SM4，显式不可用；不得向Python加密空间写入另一种明文字节格式。

### 验收矩阵

两端运行相同黑盒合同：JWT/API-key、租户隔离、CRUD、并发重名、不可变版本、ZIP与
目录摘要、嵌套文件读回/下载、活动版本、模型配置清空及换维、超过100项分页、三种检索
及rerank、部分失败、重试、重启恢复、删除与重建竞争。SQL/对象/索引独立读回。
同库交叉读取测试保证schema/字节一致；非owner写入及任务认领拒绝。
Milvus为必需验收后端；ES/Infinity分别适配验收，未支持后端明确报错。
Python make verify/integration/smoke；Go build/vet及独立main；Web适用测试/build及实际
浏览器明暗主题、窄屏、上传检索删除闭环。外部真实模型验收与fake模型故障注入分别记录。
