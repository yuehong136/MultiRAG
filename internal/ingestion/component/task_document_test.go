package component

import (
	"context"
	"testing"

	"gorm.io/gorm"

	"multirag/internal/agent/runtime"
	"multirag/internal/entity"
	"multirag/internal/ingestion/component/globals"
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
	if err := ms.Put(t.Context(), "kb", location, []byte("authorized text")); err != nil {
		t.Fatal(err)
	}
	var calls int
	stub := newStubEmbedder(3)
	embed := func(_ context.Context, resolved *gorm.DB, kb *entity.Knowledgebase) (Embedder, error) {
		if resolved != db {
			t.Fatal("embedding resolver lost the component database")
		}
		calls++
		if kb.TenantID != "tenant" || kb.EmbdID != "dataset-model" {
			t.Fatalf("wrong model: %s %s", kb.TenantID, kb.EmbdID)
		}
		return stub, nil
	}
	run := func(user string) context.Context { return WithTaskDocument(t.Context(), user, "kb", "doc", nil) }
	input := map[string]any{"doc_id": "doc"}
	for _, bad := range []map[string]any{{"doc_id": "other"}, {"doc_id": "doc", "bucket": "kb", "path": location}, {"doc_id": "doc", "binary": "spoofed"}} {
		if _, err := readParserBinary(run("reader"), db, bad); err == nil {
			t.Fatalf("accepted substituted document %v", bad)
		}
	}
	for _, user := range []string{"retired", "stranger", ""} {
		if _, err := readParserBinary(run(user), db, input); err == nil {
			t.Errorf("unreadable dataset allowed for %q", user)
		}
	}
	ctx := run("reader")
	body, err := readParserBinary(ctx, db, input)
	if err != nil || string(body) != "authorized text" {
		t.Fatal(string(body), err)
	}
	tok, err := NewTokenizerComponentWithResolver(map[string]any{"search_method": []any{"embedding"}}, embed)
	if err != nil {
		t.Fatal(err)
	}
	args := map[string]any{"tenant_id": "spoof", "model_id": "spoof", "output_format": "chunks", "chunks": []map[string]any{{"text": string(body)}}}
	out, err := tok.Invoke(ctx, db, args)
	if err != nil || calls != 1 || len(stub.callInputs) != 1 || len(stub.callInputs[0]) != 1 || stub.callInputs[0][0] != "authorized text" {
		t.Fatal(calls, out, err)
	}
	if out["chunks"].([]map[string]any)[0]["q_3_vec"] == nil {
		t.Fatalf("vector absent: %v", out)
	}
	state := runtime.NewCanvasState("", "run")
	withState := runtime.WithState(ctx, state)
	globals.SeedIngestionGlobals(withState, map[string]any{"name": "stored.md", "tenant_id": "spoof", "model_id": "spoof"})
	if _, ok := state.GetGlobal("model_id"); ok {
		t.Fatal("model ID must not enter shared globals")
	}
	callsBefore := len(stub.callInputs)
	override, err := NewTokenizerComponentWithResolver(map[string]any{
		"search_method": []string{"embedding"},
		"setups":        map[string]any{"embedding_model": " selected "},
	}, func(_ context.Context, resolved *gorm.DB, kb *entity.Knowledgebase) (Embedder, error) {
		if resolved != db {
			t.Fatal("embedding resolver lost the component database")
		}
		if kb.TenantID != "tenant" || kb.ID != "kb" || kb.EmbdID != "dataset-model" || kb.TenantEmbdID != nil {
			t.Fatalf("wrong scoped model: %+v", kb)
		}
		return stub, nil
	})
	if err != nil {
		t.Fatal(err)
	}
	if _, err := override.Invoke(withState, db, args); err != nil {
		t.Fatal(err)
	}
	if len(stub.callInputs) != callsBefore+2 || stub.callInputs[callsBefore][0] != "stored.md" || args["name"] != nil {
		t.Fatalf("unexpected title or mutation: %v %v", stub.callInputs, args)
	}
	if err := db.Exec("UPDATE t_ai_user_tenants SET status='0'").Error; err != nil {
		t.Fatal(err)
	}
	if _, err := tok.Invoke(ctx, db, args); err == nil || calls != 1 {
		t.Fatal("revoked membership allowed inference")
	}
}
