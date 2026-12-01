# 历史移植判例

只在当前改动命中类似接口或差异时查阅。这些是历史决策记录；提交状态、代码和验证结果
需当次复核。历史上的跳过、保留兼容和逐项确认只描述当时的决定。当前边界见 [Skill 入口](../SKILL.md)，Go 派工与验收按 [逐提交规则](go.md#逐提交派工与验收) 核对。

| 判例 | 教训 |
|---|---|
| 501845911（metadata 旧信封退役） | 上游删除 `enabled/fields` 旧信封后，曾仅因已有代码、测试与旧注释继续兼容，导致 enabled-only 和 `{}` 沿旧默认清空 metadata。复核 Web/Hub 已发送新信封后，删除旧 `fields`、响应别名、`/auto_metadata` 路由及默认分支；保留当前合同使用的独立 `enabled` 开关与存量模板读取。教训是逐合同核实活动调用，路由、载荷、默认行为分别判断；历史兼容测试不是保留依据。退役回归验证 404/422/OpenAPI 移除及拒绝零写入，新合同另验省略保留、显式 `[]` 清空、启停与 SQL 读回。 |
| 343bda111（会话 upload_and_parse 退役） | 客户端方法定义和专用测试不是活动产品调用，要沿页面/hooks/SDK实际请求核实。退役能力无需制造替代接口；运行时附件描述/提取与同步会话入库不是同一功能。删除专属 producer 后将其旧运行用例转换为真实 404 无写入断言，完整读回既有 SQL 关系、对象 bytes、索引 payload/vector/母关系与具体队列；其他 source 状态继承和共享解析回归继续保留。 |
| d7801396（dataset management HTTP tests） | 测试移植以逐文件 diff 为准，PR 描述的缺 ID 用例未必实际新增。先核当前严格 body 与鉴权错误信封，用合法 metadata body 才能验证未找到/跨库权限；缺 body 的 422 不能替代服务错误回归。真实保存独立读回完整 parser_config，防通用更新 helper 删除未提交的 RAPTOR；有效倒序日期必须非零，另核正序/相等/单边与时区。模型插入钩子会覆盖夹具时间，应插入后显式 SQL 设边界时间，不禁用生产钩子。 |
| 7827f0fc（mind map fix） | 「真修复逐字搬 / 顺带重构映射我方抽象」二分法的确立 |
| d32967ed（excel LazyImage） | 无抽象分歧的领域 → 行为+改名全忠实照搬 |
| dd839f30（matplotlib/tool-calling） | 文件映射要核实（chat.py 非 chat_model/base.py）；重 service 顶层 import 触发循环导入 → 惰性 import |
| #13741（files RESTful） | **动手前先 grep 目标接口是否已存在**；路由撞车时收编为唯一入口 + 墓碑退役 |
| #13717（b308cd3a，Go token） | 多主题 PR 看 `--stat` 完整足迹；鉴权链最易漏但最关键 |
| #13765（Go admin tokens） | 上游 PR 描述与实际代码不符时以代码为准；我方已修对的 bug（LIST 带 user 过滤）保留不回退 |
| #13776（contextengine） | 先确认上游契约到 HEAD 是否稳定；与我方既有 SQL 命令冲突要消歧；用户要求后可反转「跳过死代码」决定全量对齐 |
| #13831/e20cf397（model pool） | 上游大块 diff 可能是在补我方已有能力；先核实行为覆盖，再按入口比较实现质量与可借鉴机制，不能因功能已有而跳过改进价值判断 |
| #13887（provider 五表） | 上游「两套并存」可能是多提交迁移的中间态而非我方跟岔——`git ls-tree <commit>` 验证；合并点（#14398）到了再删 |
| #13903（Go upload） | 上游 Go bug（路径解析）→ 对齐我方 Python 语义修掉；照搬保留与顺手修要向用户逐项确认 |
| #13928 + #13706 回补 | 缺基盘的功能先补基盘再开写侧；绝不做假 stub；旧注释变假要顺手修正 |
| #13948/#13952/#13955 | 跳过判例四型：WIP 不编译 / 对我方回退 / 上游已废弃路线 / 半成品 bug |
| #13983（log level CLI） | 「只做本 commit 做的事」判据：它删的我删、它留的我留；Go 侧值级适配（我方 config 更丰富）非漂移债 |
| #13956（version RESTful） | 当时 Python 加新留旧（deprecated），Go 直接对齐；旧入口当前是否保留按 Python 适配中的逐接口删除判据核对，不作为默认保留规则 |
| #14393（Task REST） | SQL Task 不代表全部运行。普通文档联查有效文档/知识库/已加入成员；图任务由知识库登记反查；Agent/DataFlow 在首帧/入队前登记可信运行归属。完成与取消的原子胜负必须先于成功助手持久化和终帧，不能把 finish 当无返回清理；验收最后事件、写入及帧发送/组件等待两类关闭窗口，响应须拥有并关闭整条迭代链，GeneratorExit 与取消不吞掉，关闭不 yield。登记早于首次迭代时，未启动生成器的 aclose 不执行 finally；须登记一次性响应收尾回调，并实际验收 response.start 失败/取消，不能用提前启动 Canvas 避开窗口。失败轮次只记一次，并检查 SQL DSL history/sys.history 与实际恢复 get_history，不能只删 conversation.message 中的助手。旧取消入口只因查明的 web 调用保留共用服务，迁移验收后删除；UUID、message_id、DSL 或请求 user_id 不构成授权。 |
| #13974（Go Delete + 表命令改名） | ① 上游大拆文件（index.go→common/dataset/metadata）：先 `git show pre/post` 逐函数 diff 隔离**真实改动**，再按上游结构**重排我方文件**只套真实改动——保住本地质量改进（路径 helper/注释/typing），git 还能识别 rename；② 上游 rename 半途遗留的死函数副本（旧函数改名后又新建同体函数）→ 验 origin/main HEAD 已消亡即不搬；③ 上游新增却无任何规则引用的 lark 终结符（DATASET_TABLE）不搬（标准 lexer 下反而抢 token）；④ 上游 transformer 把 doc_id 误收进 chunk_ids → 用我方既有 remove_tags 的 FROM 截断惯用法修正（#13903 谱系：bug 不照搬，修法贴我方惯用法） |
| 鉴权统一（_load_user 对齐） | fastapi_login 兜底要重写 `__call__` 整体（不是 get_current_user）；改 `__init__.py` 须重启服务生效 |
| #13972（ES9 dense_vector fields） | **上游过渡期洞**：commit 主目的是终态（HEAD 存活）但携带副作用回归（get_fields 丢 `_score`，Dealer/KG 打分静默归零）、上游 6 周后在 #14970 改调用方绕过而非回修 → 结构照搬 + 最小垫片保我方契约 + **记日落点**（跟到 #14970 删垫片收敛），垫片配钉板测试变异验证防未来"忠实对齐"误删；评估时先查该 commit 到 HEAD 的同文件演进链，"后续修复链"可能改的是调用方 |
| #14337（Doc batch status） | 启停包含 SQL 与真实索引状态；不要 SQL 先提交后按同状态跳过重试。逐文档事务保留部分结果，恢复按重新锁定后的当前 SQL 赢家。普通 source 写入前锁最新文档状态，保留母块隐藏/特殊产品语义；阻塞索引线程须结束后才释放 SQL 锁和 Session。Go 写入桩返回 nil 不能算成功，缺基盘明确不可用并独立读回 SQL。相同文档行锁不能保护不同文档共享的 Thrift 连接；本项独占连接涵盖 count/write/recovery 后关闭。启用、重试及恢复均须保护母块，各 connector 都核；旧 worker 母块自身缺 mom_id，须从同文档完整子块引用辨认，不能只验新 self mom_id，也不能隐藏全部空 mom_id 或 available=0 行；关系读取不完整时不得宽松启用。ES/OS conflicts=proceed 的完整响应及 noops 需实核，不能丢响应返回 True。新路由的 JWT 登出与个人 Principal 校验须跟现行鉴权一致，API key 按自己的失效规则。Web 新合同真实请求/读回验收且无旧 consumer 后删除旧 route/model；旧 handler 的存储失败断言应转到活动 batch handler，保留安全错误、完整 partial data、SQL 不写与恢复顺序。 |
