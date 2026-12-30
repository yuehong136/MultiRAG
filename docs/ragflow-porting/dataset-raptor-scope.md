# Dataset RAPTOR scope

Dataset 的创建与设置接口使用 `parser_config.raptor.scope` 表示生成范围，
接受 `"file"`（单文件）和 `"dataset"`（全数据集）。创建时省略该字段默认
`"file"`；历史配置缺少 scope 时，现有表单和执行消费者也使用 `"file"`。
仅缺少范围字段的配置无需迁移。仍包含旧聚类选项的存量记录须先按[数据库迁移说明](../database-migration.md)离线盘点。

```json
{"parser_config":{"raptor":{"scope":"dataset","clustering_threshold":0.3,"clustering_ratio":0.5,"max_token":512}}}
```

- 创建和修改知识库时直接填写 `parser_config.raptor`。按相邻片段余弦相似度的分位数切分，分位数越高越容易切开。分组比例限制每层生成的组数。两项都接受 0 到 1，默认分别为 0.3 和 0.5。摘要目标长度为 512 到 2048 的整数，默认 512。
- 只修改范围会保留原有摘要、元数据和管道设置。文档局部解析更新只合并显式提交的字段，0 和 false 也会保存。非法值、已停用的聚类字段和旧扩展封装都会使整次请求失败。
- 显式选择内置 `chunk_method` 仍按现有规则退出 Pipeline；scope 更新不会
  扩展 Pipeline 选择能力，也不改变 document PATCH 的严格局部更新合同。

保存配置不会提交解析或索引任务。配置读回只证明持久化；执行 RAPTOR、生成摘要、
写入索引及任务完成必须另做运行验收。

行为回归见 [模型与局部更新](../../tests/unit/test_dataset_raptor_scope.py) 和
[真实 HTTP 与独立 SQL 读回](../../tests/integration/test_dataset_raptor_scope.py)。
后者使用隔离 PostgreSQL，覆盖两种范围、默认值、非法值原子拒绝、扩展配置、
自动元数据、Pipeline 保留及显式退出现有 Pipeline，并检查保存未新增 Task。
