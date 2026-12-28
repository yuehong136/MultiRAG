# 摄取管线中的知识编译

## 两种入口

在 Web 管线中，把 `Compiler` 接在分块器之后。在节点中选择一个或多个编译组，保存的 `compilation_template_group_ids` 由任务执行器按当前租户解析。若没有可用模板，编译失败。已保存的普通管线不需要添加这个节点。

[独立 DSL 示例](../../pipeline/template/ingestion_pipeline_knowledge_compiler.json) 使用 `KnowledgeCompiler`，从 File、Parser、TokenChunker 接收数据，指定 `variant` 运行结构编译。这个示例不占用内置解析方式列表。生产任务只接受授权组返回的模板 ID。

## 数据与权限

- 任务执行器把租户、知识库、文档和模型绑定到 `common.Scope`。图内输入不能改写这些身份，也不能提供历史候选。模板的 `llm_id` 优先于节点设置，再使用任务设置。向量模型沿用知识库绑定。
- 组件保留原始分块，另外追加编译结果。编译时跳过禁用分块和目录。每个模板独立解析模型与历史页，产物保留模板和来源。所有模板成功后，组件调用 `Scope.Record`，由执行器核对本次生成的结果。模型出错、取消或登记失败时不会返回成功结果。
- `ProductRows` 将编译结果转换为与文档分块匹配的字段。发布方负责绑定作用范围和来源文档。Infinity 按实际表列写入，缺少专用列的附加信息合并进 `extra`。不支持的向量维度或冲突的附加值会阻止写入。调度和发布见[知识库编译](../../knowledge_compile/README.md)。

| `variant` | `compile_kwd` | 结果 |
|---|---|---|
| `structure` | `structure` | 实体、关系与图。列表和时间线额外检查链结构 |
| `wiki` | `artifact_page` | 主题页面、来源和页间链接 |
| `raptor` | `raptor` | 聚类摘要树。不同来源的相同摘要保留各自的标识 |
| `mindmap` | `mindmap` | 从模型返回的 Markdown 构造父子节点 |
| `datasetnav` | `dataset_nav` | 本次输入生成的导航簇、文档叶和概览。跨任务更新由发布方管理 |

## 回归边界

`common.Param.Defaults` 默认最多使用四个工作线程，每次变体运行限制为五万条产物、200 MiB 向量和 400 MiB 的估算输出量。直接调用变体并选择分批输出时，调用方负责暂存和提交各批次。

`golden/` 固定了受控模型的结构性断言。Go 的 AHC 和 GMM 在高维时用 PCA 降维，Python 使用 UMAP。固定语料核对树覆盖率、来源和父节点可达性，无法保证真实模型输出或两端的聚类编号一致。
