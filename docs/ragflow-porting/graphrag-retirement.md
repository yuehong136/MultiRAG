# GraphRAG 退役

用户 2026-12-27 决定：上游不再使用 GraphRAG，本仓也不再使用，知识库图谱改由结构图谱生成。
不保留兼容，本仓给 GraphRAG 加过的断点恢复、分批加载和 NER 等增强也不构成保留理由。

## 按上游提交处理

| 上游提交 | 本仓动作 |
|---|---|
| `742837ce560fdab6bea215a1c878031db59da623` | 切换点。`graph` 改派 `structure_graph`，`mindmap` 改派 `structure_mindmap`，不再新建 `graphrag` 任务。第十七批验收时漏了这一项，2026-12-28 补上。上游此时没有删旧代码，不代表本仓保留。 |
| `48a3280eac52c23d7dad08af558585eb704a7c2e` | 知识库图谱改为按实体、关系分行保存，已跟进。GraphRAG 的整图存储不迁移，也不修它的字段超长问题。 |
| `4f058667ff18195d43367ff058501abb11ad1d13` | 删除点。上游只改了界面，本仓在同一项里删完后端和 Web，范围见下一节。 |
| `670e688726d7a2969306aec079575767605a8821` | 上游删除 Python 源码，Go 没有对应的图谱构建。本仓此时应已删完，“整栈删除不撤回本地”的规则不适用于 GraphRAG。 |

上游 12 月的 #23870 才移除 `use_kg` 字段，超出目前冻结的上限。本仓不等它，在删除点一并移除。

## 切换后的现状

- `/datasets/{id}/index` 的 `graph`、`mindmap` 和旧的 `run_graphrag`、`/kb/run_mindmap` 都建立结构图谱任务。
  文档要先用对应模板编译，只有知识库的所有者和管理员可以启动。
- 清空 `graph` 会同时删除这个知识库的旧 GraphRAG 数据、任务和绑定。单独暂停或清空 `mindmap` 不影响旧数据。
- 切换前已入队的 `graphrag` 任务仍由 worker 执行，可以通过 `POST /tasks/{id}/cancel` 取消。
- `GET /datasets/{id}/graph` 和 Web 的“知识图谱”页只显示旧图谱。新图谱通过
  `/datasets/{id}/artifacts/structure?kind=graph` 读取，在“知识编译”页查看。
- 对话、检索和 Agent 的 `use_kg` 仍只读旧图谱，对新图谱没有作用。

## 删除点要做的事

1. 移除 `use_kg` 的全部入口：Python 的对话、检索、Dify、Agent、SDK 和管理端，Go 的同名参数，以及 Web 的开关和文案。
2. 移除 `kg_retriever`、`core/graphrag` 的构建代码、GraphRAG 设置项和 `graphrag` 任务分支。
3. 先迁出公共函数再删目录。思维导图、RAPTOR、标签、文档分析、提示词生成和任务执行器还在使用
   `core/graphrag` 里的缓存、限流、提取器基类、模型适配和思维导图提示词。
4. Go 的 `internal/service/dataset/index.go` 仍把 `graph` 映射到 `graphrag`，也没有结构图谱的绑定列。
   它尚未部署，上游的切换提交也没有改 Go，所以这次没动，到删除点一起处理。

Milvus 里的旧图谱数据，以及 `graphrag_task_id`、`mindmap_task_id` 等列，不随代码删除。
到时单独列出数量和位置，由用户确认后再清理。
