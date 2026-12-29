# 知识库编译与发布

独立 Go 摄取进程负责把同一知识库中多份文档的编译结果合并到检索索引。文档执行成功代表分块和本次编译快照已保存。知识库的最新版本是否可检索，另看 `knowledge_compile_jobs` 中的 `applied`。

## 启用与权限

在独立 Go 数据库上首次启用前，确认配置指向该库，备份后使用 `multirag_server --ingestor --migrate` 启动。此选项会迁移整个独立 Go 库。日常启动省略 `--migrate`。生产 Python 的数据库和迁移由 Alembic 管理，切勿对它运行 Go 迁移。

- [独立数据库迁移](../../dao/database.go)包括模板组表 `t_ai_compilation_template_groups`、文档快照表 `knowledge_compile_docs` 和队列表 `knowledge_compile_jobs`。未安装后两张表时，旧库可以继续普通摄取。尝试保存编译结果会失败。只检测到其中一张表或查询失败时，摄取进程会报错。
- 按[编译组件说明](../component/knowledge_compiler/README.md)选择模板。执行器从当前租户读取模板组，检查模板 ID 与配置，绑定文档和知识库。聊天模型可由模板指定，向量模型沿用知识库设置。模型凭据来自已注册的模型。事件不能指定模型地址、索引或文档内容。
- 文档分块保持原有可见性。编译分块以 `scope_kwd=doc`、`available_int=0` 保存，仅供管理和重建。用户检索读取 `scope_kwd=dataset`、`available_int=1`、`kc_merged=1` 的合并结果。它的 `doc_id` 是知识库 ID，真实来源保存在 `source_doc_ids`、`source_chunk_ids` 和 `compilation_template_ids`。

## 执行顺序

1. [摄取任务](../task/pipeline_executor.go)核对本次组件登记的结果，按租户、知识库和文档写入最近的成功快照。此操作与任务完成共用事务。重复完成同一次尝试不会递增版本。重解析后不再有编译结果或删除文档时撤回相应快照，并请求重建。
2. 事务提交后通知 JetStream。编译流 `MULTIRAG_KNOWLEDGE_COMPILE` 与普通摄取队列分离。只有数据库已经应用对应版本才确认有效消息。若编译流暂时不可用，进程仍按约 3 秒的间隔扫描 SQL 队列，每次最多取 32 个知识库。普通摄取队列仍须正常初始化。
3. 每个租户和知识库仅有一个有效租约，默认 2 分钟。模型阶段每 15 秒续租，不占用数据库事务。工作进程按快照提交顺序读取有效文档，分模板合并相同内容并保留来源。只有跨文档结构化候选达到相似度阈值、需要判定时才解析租户默认聊天模型。合并后重算向量和关联。更新同一 Wiki 页时移除旧章节，历史页读取受租户、知识库和模板约束。
4. 发布前存入待写清单，再加锁确认归属、版本和租约。先补入新增行，再按知识库、文档和行 ID 删除失效行。成功后将清单移到 `published`，推进 `applied` 并释放租约。摄取进程退出时会取消并等待编译工作结束，再关闭共享依赖。

## 增量 Wiki

租户本人或有效的所有者、管理员通过 `POST /api/v1/datasets/{dataset_id}/index?type=wiki` 提交。同一路径的 `GET` 查询当前任务的 ID 和进度。每份已解析的有效文档选取首个有权限的 Wiki 模板。`config.mode` 默认按实体 `entity` 组织，也可选主题 `topic`。同一个知识库的来源须采用同一种模式。首次提交无合格来源或混用模式时不创建任务。

队列保存请求人、任务 ID 和已发布版本的私有抽取缓存 `wiki_state`。编译期间不持有数据库事务。发布前再次核对写权限、任务归属和来源配置。未受影响的页面和章节沿用原来的索引 ID，保留最新手工编辑。文档启停、解析或删除也会触发重算，最后一份来源失效时撤回 Wiki 内容。索引换代后，页面版本、缓存、任务完成时间与清单由同一个 SQL 事务确认。

在同一路径调用 `DELETE` 时，用查询参数 `task_id` 指定提交时返回的 ID，避免误操作后续任务。传入 `wipe=false` 会暂停并保留已发布页面。默认的 `wipe=true` 会清除当前知识库的 Wiki 索引和缓存，保留独立结构化成果。显式请求失败时进度为 `-1`，排除原因后重新提交。详见[数据库、索引及异常恢复测试](wiki_integration_test.go)。

## 失败与排查

SQL 与检索索引分开提交，更新中可能短暂读到两个版本。写入中断时先补偿本次变更。进程崩溃或补偿不完整时，下一次领取任务会比较 `pending` 与 `published`，恢复已确认的索引行，再处理最新快照。失败的当前版本默认等待 5 秒再试。新版本可立即参与调度。请勿手动提高 `applied` 或清空待写清单。

按租户和知识库查看状态即可定位积压，无需打印包含正文与向量的快照。

```sql
SELECT revision, applied, pending_revision, claim_until, retry_at
FROM knowledge_compile_jobs
WHERE tenant_id = :tenant_id AND dataset_id = :dataset_id;
```

- `revision > applied` 表示仍有待发布的版本。`claim_until` 与 `retry_at` 为 Unix 毫秒。若进程在提交索引期间退出，可能暂时看到非零的 `pending_revision`。
- 持续积压时，检查知识库与租户状态、模型绑定、模板、向量维度和索引可写性。每轮最多读取 50,000 条编译结果，文档快照总量上限为 400 MiB，超限会阻止发布。Elasticsearch 使用租户索引，Infinity 沿用 `multirag_<租户 ID>_<知识库名称>`，名称和向量列须符合引擎要求。
- [发布测试](writer_test.go)覆盖部分失败、恢复、来源合并和最后一份文档撤回。[消费测试](consumer_test.go)覆盖重复消息、过期租约、版本替换和取消。[摄取集成测试](../service/real_consumer_dataflow_test.go)使用隔离的 PostgreSQL、JetStream、Elasticsearch、MinIO 和可选 Redis。启用 Redis 才会实测删除文档后向量检索不再返回结果。测试中的 HTTP 模型由本地服务提供。
