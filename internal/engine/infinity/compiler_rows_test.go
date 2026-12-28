package infinity

import (
	"context"
	"encoding/json"
	"fmt"
	"maps"
	"slices"
	"strings"
	"testing"

	"github.com/google/uuid"
	compiler "multirag/internal/ingestion/component/knowledge_compiler"
	kc "multirag/internal/ingestion/component/knowledge_compiler/common"
	"multirag/internal/testsupport"
)

func TestCompilerRowsInfinityScratch(t *testing.T) {
	cfg, path := infinityScratchConfig(t)
	cfg.MappingFileName = "infinity_mapping.json"
	j := testsupport.NewCase(t)
	ctx := t.Context()
	t.Chdir("../../..")
	engine, err := NewEngine(&cfg)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { engine.Close() })
	reader, err := NewEngine(&cfg)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { reader.Close() })
	base := "multirag_" + strings.ReplaceAll(uuid.NewString(), "-", "")[:16]
	const dataset = "compiler"
	name := buildChunkTableName(base, dataset)
	if exists, err := reader.ChunkStoreExists(ctx, base, dataset); err != nil || exists {
		t.Fatal(err, exists)
	}
	j.Event("reserve-infinity-table", map[string]any{"endpoint": cfg.URI, "database": cfg.DBName, "table": name, "config_file": path})
	t.Cleanup(func() {
		cleanup := context.WithoutCancel(ctx)
		if err := engine.DropChunkStore(cleanup, base, dataset); err != nil {
			t.Error(err)
		}
		exists, err := reader.ChunkStoreExists(cleanup, base, dataset)
		j.Event("cleanup-infinity-table", map[string]any{"table": name, "absent": !exists && err == nil})
		if exists || err != nil {
			t.Error("table survived cleanup", err)
		}
	})
	if err := engine.CreateChunkStore(ctx, base, dataset, 8, "naive"); err != nil {
		t.Fatal(err)
	}
	vector := []float32{1, 0, 0, 0, 0, 0, 0, 0}
	products := []kc.Product{
		{ID: "doc-row", TenantID: "tenant", DocID: "doc-a", Variant: kc.VariantStructure, Content: "Entity X", Vector: vector, Meta: map[string]any{"kind": "entity", "name": "X", "compile_kwd": "hypergraph", "compilation_template_ids": []string{"group-a"}, "source_chunk_ids": []string{"source-a"}, "source_doc_ids": []string{"doc-a"}}},
		{ID: "kb-row", TenantID: "tenant", DocID: "kb-graph", Variant: kc.VariantStructure, Content: "Link X Y", Vector: vector, Meta: map[string]any{"kind": "relation", "from": "X", "to": "Y", "compile_kwd": "hypergraph", "compilation_template_ids": []string{"group-a"}, "source_chunk_ids": []string{"source-a", "source-b"}, "source_doc_ids": []string{"doc-a", "doc-b"}}},
	}
	rows, err := compiler.ProductRows(products)
	if err != nil {
		t.Fatal(err)
	}
	for i, row := range rows {
		row["kb_id"] = dataset
		row["available_int"] = i
		row["compilation_template_kind_kwd"] = "knowledge_graph"
	}
	rows[0]["extra"] = map[string]any{"preserved": false}
	rows[1]["extra"] = `{"preserved":false}`
	rows[1]["scope_kwd"] = "dataset"
	rows[1]["doc_ids_kwd"] = []string{"doc-a", "doc-b"}
	rows[1]["kc_merged"] = 1
	// The document execution ledger crosses a JSON boundary. Dataset
	// publishers send native products. Both must be valid in one batch.
	payload, err := json.Marshal(rows[0])
	if err != nil {
		t.Fatal(err)
	}
	rows[0] = nil
	if err := json.Unmarshal(payload, &rows[0]); err != nil {
		t.Fatal(err)
	}
	if _, err := engine.InsertChunks(ctx, rows, base, dataset); err != nil {
		t.Fatal(err)
	}
	read := func(id string) map[string]any {
		t.Helper()
		item, err := reader.GetChunk(ctx, base, id, []string{dataset})
		if err != nil {
			t.Fatal(err)
		}
		if item == nil {
			return nil
		}
		return item.(map[string]any)
	}
	for i, p := range products {
		row := read(p.ID)
		if row["doc_id"] != p.DocID || row["scope_kwd"] != rows[i]["scope_kwd"] || row["compile_kwd"] != "hypergraph" || row["knowledge_graph_kwd"] != p.Meta["kind"] || row["content_with_weight"] != p.Content || fmt.Sprint(row["available_int"]) != fmt.Sprint(i) || row["q_8_vec"] == nil {
			t.Fatalf("lost compiled fields: %#v", row)
		}
		if fmt.Sprint(row["q_8_vec"]) != fmt.Sprint(vector) {
			t.Fatal("lost vector", row["q_8_vec"])
		}
		for _, field := range []string{"compilation_template_ids", "source_chunk_ids", "source_doc_ids", "doc_ids_kwd"} {
			got, ok := row[field].([]string)
			want := field
			if want == "doc_ids_kwd" {
				want = "source_doc_ids"
			}
			if !ok || !slices.Equal(got, p.Meta[want].([]string)) {
				t.Fatal(field, got)
			}
		}
		var saved map[string]any
		if err := json.Unmarshal([]byte(fmt.Sprint(row["extra"])), &saved); err != nil || saved["tenant_id"] != "tenant" || saved["preserved"] != false || saved["kc_kind"] != p.Meta["kind"] || saved["compilation_template_kind_kwd"] != "knowledge_graph" {
			t.Fatal("lost extra", saved, err)
		}
		if i == 0 && fmt.Sprint(row["name_kwd"]) != "x" {
			t.Fatal(row["name_kwd"])
		}
		if i == 1 && (saved["kc_merged"] != float64(1) || fmt.Sprint(row["from_entity_kwd"]) != "X" || fmt.Sprint(row["to_entity_kwd"]) != "Y") {
			t.Fatal("invalid edge", saved, row["from_entity_kwd"], row["to_entity_kwd"])
		}
	}
	for _, patch := range []map[string]any{
		{"q_4_vec": []float32{1, 2, 3, 4}},
		{"q_8_vec": []float32{1}},
		{"source_doc_ids": []any{1}},
		{"kb_id": "other"},
		{"extra": map[string]any{"kc_kind": "conflicting"}},
	} {
		bad := maps.Clone(rows[1])
		maps.Copy(bad, patch)
		if _, err := engine.InsertChunks(ctx, []map[string]any{bad}, base, dataset); err == nil {
			t.Fatal("invalid insert succeeded", patch)
		}
		if read("kb-row") == nil {
			t.Fatal("invalid field deleted previous publication")
		}
	}
	for _, p := range products {
		for i, doc := range []string{"wrong", p.DocID} {
			n, err := engine.DeleteChunks(ctx, map[string]any{"id": p.ID, "doc_id": doc}, base, dataset)
			if err != nil || int(n) != i || (read(p.ID) == nil) != (i == 1) {
				t.Fatal("delete scope", p.ID, doc, n, err)
			}
		}
	}
}

func TestCompilerRowsProjection(t *testing.T) {
	columns := map[string]columnInfo{
		"id": {Type: "Varchar"}, "doc_id": {Type: "Varchar"}, "kb_id": {Type: "Varchar"}, "scope_kwd": {Type: "Varchar"}, "compile_kwd": {Type: "Varchar"}, "extra": {Type: "Varchar"}, "kc_physical": {Type: "Integer"}, "content": {Type: "Varchar"},
	}
	source := map[string]any{"id": "one", "kb_id": "kb", "doc_id": "doc", "compile_kwd": "mindmap", "scope_kwd": "doc", "text": "root", "content_with_weight": "root", "extra": `{"n":9007199254740993}`, "kc_physical": 7, "children_kwd": []any{"a", "b"}, "q_7_vec": []float32{1}}
	row := transformChunkFields(source, nil)
	if err := projectCompilerRow(row, source, columns); err != nil {
		t.Fatal(err)
	}
	if row["extra"] != `{"children_kwd":["a","b"],"n":9007199254740993}` || row["kc_physical"] != 7 || row["q_7_vec"] == nil || row["scope_kwd"] != "doc" || row["text"] != nil || source["extra"] != `{"n":9007199254740993}` {
		t.Fatal(row, source)
	}
	for _, prior := range []any{"not valid", "null", "[]", `{"children_kwd":["existing"]}`} {
		invalid := transformChunkFields(source, nil)
		invalid["extra"] = prior
		if err := projectCompilerRow(invalid, source, columns); err == nil {
			t.Fatal("accepted conflicting metadata", prior)
		}
	}
	for _, required := range []string{"extra", "scope_kwd", "compile_kwd", "kb_id", "doc_id", "id", "content"} {
		subset := maps.Clone(columns)
		delete(subset, required)
		if err := projectCompilerRow(transformChunkFields(source, nil), source, subset); err == nil {
			t.Fatal("ignored absent column", required)
		}
	}
	ordinary := map[string]any{"id": "x", "kc_unmapped": "keep", "compile_kwd": "", "extra": "unstructured"}
	if err := projectCompilerRow(ordinary, ordinary, columns); err != nil || ordinary["kc_unmapped"] != "keep" || ordinary["extra"] != "unstructured" {
		t.Fatal("modified ordinary rows", ordinary, err)
	}
}
