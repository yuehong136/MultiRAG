package component

import (
	"context"
	"testing"

	"multirag/internal/entity"
)

func TestTaskDocumentAndEmbeddingScope(t *testing.T) {
	db := withFileComponentTestDB(t)
	ms := withMemoryStorage(t)
	for _, query := range []string{
		"CREATE TABLE t_ai_knowledgebases(id text, tenant_id text, permission text, created_by text, status text, embd_id text)",
		"INSERT INTO t_ai_knowledgebases VALUES('kb','tenant','team','owner','1','dataset-model')",
		"CREATE TABLE t_ai_tenants(id text,status text)",
		"INSERT INTO t_ai_tenants VALUES('tenant','1')",
		"CREATE TABLE t_ai_user_tenants(tenant_id text,user_id text,status text,role text)",
		"INSERT INTO t_ai_user_tenants VALUES('tenant','reader','1','normal'), ('tenant','retired','0','normal')",
	} {
		if err := db.Exec(query).Error; err != nil {
			t.Fatal(err)
		}
	}
	name, location, status := "report.txt", "saved", "1"
	doc := &entity.Document{ID: "doc", KbID: "kb", Name: &name, Location: &location, Status: &status, ParserConfig: entity.JSONMap{}}
	if err := db.Create(doc).Error; err != nil {
		t.Fatal(err)
	}
	if err := ms.Put("kb", location, []byte("authorized text")); err != nil {
		t.Fatal(err)
	}
	var calls int
	embed := func(_ context.Context, kb *entity.Knowledgebase, texts []string) ([][]float64, error) {
		calls++
		if kb.TenantID != "tenant" || kb.EmbdID != "dataset-model" || len(texts) != 1 || texts[0] != "authorized text" {
			t.Fatalf("wrong model or text: %s %s %v", kb.TenantID, kb.EmbdID, texts)
		}
		return [][]float64{{1, 2, 3}}, nil
	}
	run := func(user string) context.Context { return WithTaskDocument(t.Context(), user, "kb", "doc", nil, embed) }
	input := map[string]any{"doc_id": "doc"}
	for _, bad := range []map[string]any{{"doc_id": "other"}, {"doc_id": "doc", "bucket": "kb", "path": location}, {"doc_id": "doc", "binary": "spoofed"}} {
		if _, err := readParserBinary(run("reader"), bad); err == nil {
			t.Fatalf("accepted substituted document %v", bad)
		}
	}
	for _, user := range []string{"retired", "stranger", ""} {
		if _, err := readParserBinary(run(user), input); err == nil {
			t.Errorf("unreadable dataset allowed for %q", user)
		}
	}
	ctx := run("reader")
	body, err := readParserBinary(ctx, input)
	if err != nil || string(body) != "authorized text" {
		t.Fatal(string(body), err)
	}
	tok, err := NewTokenizerComponent(map[string]any{"search_method": []any{"embedding"}})
	if err != nil {
		t.Fatal(err)
	}
	args := map[string]any{"tenant_id": "spoof", "model_id": "spoof", "output_format": "chunks", "chunks": []map[string]any{{"text": string(body)}}}
	out, err := tok.Invoke(ctx, args)
	if err != nil || calls != 1 {
		t.Fatal(calls, out, err)
	}
	if out["chunks"].([]map[string]any)[0]["q_3_vec"] == nil {
		t.Fatalf("vector absent: %v", out)
	}
	if err := db.Exec("UPDATE t_ai_user_tenants SET status='0'").Error; err != nil {
		t.Fatal(err)
	}
	if _, err := tok.Invoke(ctx, args); err == nil || calls != 1 {
		t.Fatal("revoked membership allowed inference")
	}
}
