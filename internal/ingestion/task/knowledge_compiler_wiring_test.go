package task

import (
	"context"
	"errors"
	"fmt"
	"reflect"
	"testing"
	"time"

	"gorm.io/gorm"

	"multirag/internal/dao"
	"multirag/internal/entity"
	kc "multirag/internal/ingestion/component/knowledge_compiler/common"
)

func TestCompilerDependenciesAreScoped(t *testing.T) {
	ctx, cancel := context.WithCancel(t.Context())
	bound := kc.WithScope(ctx, kc.Scope{TenantID: "owner", DatasetID: "kb", EmbeddingModel: "actual"})
	for _, bad := range [][3]string{{"guest", "chat", "actual"}, {"owner", "chat", "other"}, {"owner", "", "actual"}, {"owner", "chat", ""}} {
		if _, err := kc.ResolveDeps(bound, &gorm.DB{}, bad[0], bad[1], bad[2]); err == nil {
			t.Fatal("unauthorized compiler dependency", bad)
		}
	}
	d, err := kc.ResolveDeps(bound, &gorm.DB{}, "owner", "chat", "actual")
	if err != nil || d.TenantID != "owner" || d.DatasetID != "kb" || d.Chat == nil || d.Embed == nil {
		t.Fatal("missing dependencies", err)
	}
	if _, err := d.Chat.Chat(ctx, kc.ChatRequest{BaseURL: "untrusted"}); err == nil {
		t.Fatal("caller-selected endpoint accepted")
	}
	cancel()
	if _, err := d.Chat.Chat(ctx, kc.ChatRequest{}); !errors.Is(err, context.Canceled) {
		t.Fatal("lost cancellation")
	}
	if _, err := d.Embed.Encode(ctx, []string{"source"}); !errors.Is(err, context.Canceled) {
		t.Fatal("embedding ignored cancellation")
	}
}

func TestCompilerTemplateResolutionAndIsolation(t *testing.T) {
	defer setupPipelineExecutorTestDB(t)()
	db := dao.DB
	if err := db.Exec("CREATE TABLE t_ai_compilation_template_groups (id TEXT PRIMARY KEY, tenant_id TEXT, templates BLOB)").Error; err != nil {
		t.Fatal(err)
	}
	for _, v := range [][3]string{
		{"two", "t", `[{"id":"b","name":"same","kind":"tree","config":{}},{"id":"a","kind":"knowledge_graph","config":{"llm_id":"registered"}}]`},
		{"one", "t", `[{"id":"a","name":"same","kind":"knowledge_graph"},{"id":"c","kind":"wiki"}]`},
		{"other", "x", `[{"id":"d","kind":"mind_map"}]`},
		{"nested", "t", `[{"id":"g","kind":"session_graph","config":{"llm_id":"custom","kind":"knowledge_graph","entity":{"fields":[]}}},{"id":"r","kind":"tree","config":{"raptor":{"rechunk":true}}}]`},
		{"other-tree", "t", `[{"id":"rr","kind":"tree","config":{"raptor":{"rechunk":true}}},{"id":"rr2","kind":"tree","config":{"raptor":{"rechunk":true}}}]`},
		{"other-wiki", "t", `[{"id":"wiki","kind":"wiki","config":{}}]`},
		{"legacy", "t", `[{"id":"bad","kind":"artifacts"}]`},
		{"broken", "t", `[{"id":"z","kind":"list","config":[]}]`},
		{"mismatch", "t", `[{"id":"q","kind":"list","config":{"kind":"tree"}}]`},
		{"bad-order", "t", `[{"id":"z","kind":"tree","config":{"raptor":{"tree_order":4.5}}}]`},
		{"empty", "t", "[]"},
	} {
		if err := db.Exec("INSERT INTO t_ai_compilation_template_groups VALUES (?,?,?)", v[0], v[1], []byte(v[2])).Error; err != nil {
			t.Fatal(err)
		}
	}
	got, err := kc.ResolveTemplates(t.Context(), db, "t", kc.Selector{GroupID: "two"})
	if err != nil || len(got) != 2 || got[0].Variant != kc.VariantTree || got[1].ID != "a" || got[1].ParserConfig["llm_id"] != "registered" {
		t.Fatalf("templates %+v: %v", got, err)
	}
	single, err := kc.ResolveTemplates(t.Context(), db, "t", kc.Selector{TemplateID: "g"})
	if err != nil || len(single) != 1 || single[0].Kind != "session_graph" || single[0].Variant != kc.VariantStructure {
		t.Fatal(single, err)
	}
	wiki, err := kc.ResolveTemplates(t.Context(), db, "t", kc.Selector{GroupID: "other-wiki"})
	if err != nil || len(wiki) != 1 || wiki[0].Kind != "wiki" {
		t.Fatal(wiki, err)
	}
	for _, id := range []string{"d", "a", "missing"} {
		if _, err := kc.ResolveTemplates(t.Context(), db, "t", kc.Selector{TemplateID: id}); err == nil {
			t.Fatalf("accepted foreign or ambiguous %v", id)
		}
	}
	nested, err := kc.ResolveTemplates(t.Context(), db, "t", kc.Selector{GroupID: "nested"})
	if err != nil || len(nested) != 2 || nested[0].ParserConfig["llm_id"] != "custom" || nested[0].ParserConfig["kind"] != "knowledge_graph" || nested[0].ParserConfig["entity"] == nil || nested[1].ParserConfig["raptor"].(map[string]any)["rechunk"] != true || nested[1].ParserConfig["kind"] != "tree" {
		t.Fatal("saved group config", nested, err)
	}
	if _, err := kc.ResolveTemplates(t.Context(), db, "t", kc.Selector{GroupID: "other-tree"}); err == nil {
		t.Fatal("two rechunkers accepted")
	}
	for _, id := range []string{"", "other", "missing", "empty", "broken", "mismatch", "one", "legacy", "bad-order"} {
		rows, err := kc.ResolveTemplates(t.Context(), db, "t", kc.Selector{GroupID: id})
		if len(rows) != 0 || err == nil {
			t.Fatal("partial selection accepted", id)
		}
	}
}

func TestCompilerTemplateSemanticRechunkUsesSavedKind(t *testing.T) {
	defer setupPipelineExecutorTestDB(t)()
	db := dao.DB
	if err := db.Exec("CREATE TABLE t_ai_compilation_template_groups (id TEXT PRIMARY KEY, tenant_id TEXT, templates BLOB)").Error; err != nil {
		t.Fatal(err)
	}
	run := func(kind, config string, valid bool) {
		t.Helper()
		payload := fmt.Sprintf(`[{"id":"safe","kind":"knowledge_graph","config":{"rechunk":true}},{"id":"target","kind":"%s","config":%s}]`, kind, config)
		if err := db.Exec("INSERT OR REPLACE INTO t_ai_compilation_template_groups VALUES (?,?,?)", "group", "tenant", []byte(payload)).Error; err != nil {
			t.Fatal(err)
		}
		rows, err := kc.ResolveTemplates(t.Context(), db, "tenant", kc.Selector{GroupID: "group"})
		if valid {
			if err != nil || len(rows) != 2 || rows[1].ID != "target" {
				t.Fatalf("valid template %s %s: %v, %+v", kind, config, err, rows)
			}
		} else if err == nil || len(rows) != 0 {
			t.Fatalf("partial or invalid selection %s %s: %v, %+v", kind, config, err, rows)
		}
	}
	for _, kind := range []string{"knowledge_graph", "mind_map", "page_index", "timeline", "hypergraph", "list", "set"} {
		run(kind, `{"rechunk":true,"rechunk_rules":""}`, true)
	}
	for _, kind := range []string{"session_graph", "session_essence", "empty", "tree", "wiki"} {
		run(kind, `{"rechunk":true}`, false)
		run(kind, `{"rechunk":false}`, kind != "wiki")
	}
	for _, kind := range []string{"datasetnav", "dataset_nav"} {
		run(kind, `{}`, false)
	}
	run("session_graph", `{"kind":"knowledge_graph","rechunk":true}`, false)
	run("tree", `{"raptor":{"rechunk":true}}`, true)
	for _, bad := range []string{`{"rechunk":null}`, `{"rechunk":1}`, `{"rechunk":"false"}`, `{"rechunk_rules":null}`, `{"rechunk_rules":[]}`} {
		run("list", bad, false)
	}
}

func TestCompilerClaimsKeepDocumentIdentityAndMetadata(t *testing.T) {
	task := makeTaskCtx()
	task.Doc.ParserConfig = entity.JSONMap{"enable_metadata": true, "built_in_metadata": []any{map[string]any{"key": "file_name"}}}
	svc := &stubDocService{metaData: map[string]any{"field": "manual", "file_name": "wrong", "tags": []string{"saved"}}}
	var indexed []map[string]any
	s := mustNewPipelineExecutor(t, task, "flow-1", 0, 0).WithDocService(svc).WithChunkCounter(&stubChunkCounter{}).
		WithInsertChunksFunc(func(ctx context.Context, chunks []map[string]any, base, kb string) ([]string, error) {
			indexed = append(indexed, chunks...)
			return nil, nil
		})
	s.compiled = &compilerRows{}
	row := map[string]any{"id": "source-a", "doc_id": task.Doc.ID, "scope_kwd": "doc", "text": "same", "compile_kwd": "tree", "q_2_vec": []float64{1, 0}, "compilation_template_ids": []string{"t1"}, "parent_kwd": "root", "source_doc_ids": []string{task.Doc.ID}}
	output := map[string]any{"chunks": []map[string]any{row}}
	if err := s.processOutput(t.Context(), time.Now(), output); err == nil || len(indexed) > 0 {
		t.Fatal("unattested row reached storage")
	}
	if err := s.compiled.record(row); err != nil {
		t.Fatal(err)
	}
	row["text"] = "changed"
	if err := s.processOutput(t.Context(), time.Now(), output); err == nil || len(indexed) > 0 {
		t.Fatal("modified payload accepted")
	}
	row["text"] = "same"
	row["parent_kwd"] = "untrusted"
	row["compilation_template_ids"] = []string{"other"}
	src := map[string]any{"text": "same", "id": "source-a", "q_2_vec": []float64{0, 1}, "metadata": map[string]any{"field": "generated", "typed": true, "tags": []string{"new"}}}
	output["chunks"] = []map[string]any{src, row}
	if err := s.processOutput(t.Context(), time.Now(), output); err != nil {
		t.Fatal(err)
	}
	if len(indexed) != 2 || indexed[0]["id"] == "source-a" || indexed[0]["available_int"] != 1 || indexed[1]["id"] != "source-a" || indexed[1]["available_int"] != 0 || indexed[1]["parent_kwd"] != "root" || !reflect.DeepEqual(indexed[1]["compilation_template_ids"], []any{"t1"}) {
		t.Fatal("source and product scopes crossed", indexed)
	}
	meta := svc.metaData
	if meta["field"] != "manual" || meta["typed"] != true || meta["file_name"] != *task.Doc.Name || !reflect.DeepEqual(meta["tags"], []string{"new", "saved"}) {
		t.Fatal("metadata mismatch", meta)
	}
}
