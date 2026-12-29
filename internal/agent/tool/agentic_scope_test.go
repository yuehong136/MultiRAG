package tool

import (
	"context"
	"errors"
	"testing"

	"gorm.io/gorm"
	"multirag/internal/agent/runtime"
	"multirag/internal/agenticrag"
	"multirag/internal/testsupport/ingestiondb"
)

type sourceSearch func(context.Context, *gorm.DB, RetrievalRequest) ([]RetrievalChunk, error)

func (fn sourceSearch) Search(ctx context.Context, db *gorm.DB, r RetrievalRequest) ([]RetrievalChunk, error) {
	return fn(ctx, db, r)
}

func sourceReader(t *testing.T) (context.Context, *gorm.DB, *runtime.CanvasState) {
	t.Helper()
	db := ingestiondb.Open(t)
	for _, q := range []string{
		"CREATE TABLE t_ai_documents(id text,kb_id text,status text,name text)",
		"INSERT INTO t_ai_documents VALUES ('one','kb-1','1','Guide'),('two','kb-1','1','Notes'),('hidden','kb-1','0','Hidden'),('one','shared','1','Guide')",
		"INSERT INTO t_ai_tenants VALUES ('team','1')",
		"INSERT INTO t_ai_user_tenants VALUES ('team','user-1','normal','1')",
		"INSERT INTO t_ai_knowledgebases VALUES ('shared','team','1','owner','team'),('secret','team','1','owner','me')",
	} {
		if err := db.Exec(q).Error; err != nil {
			t.Fatal(err)
		}
	}
	state := runtime.NewCanvasState("run", "session")
	state.SetSys("user_id", "user-1")
	state.SetSys("tenant_id", "tenant")
	ctx := runtime.WithState(runtime.WithComponentDB(t.Context(), db), state)
	prev := GetRetrievalService()
	t.Cleanup(func() { SetRetrievalService(prev) })
	return ctx, db, state
}

func TestAgenticCanvasScopeChecksBeforeAndAfterReads(t *testing.T) {
	ctx, db, state := sourceReader(t)
	calls := 0
	SetRetrievalService(sourceSearch(func(ctx context.Context, d *gorm.DB, r RetrievalRequest) ([]RetrievalChunk, error) {
		calls++
		if db != d || r.TenantID != "tenant" {
			t.Fatal(r)
		}
		if err := d.Exec("UPDATE t_ai_user_tenants SET status='0' WHERE tenant_id='team'").Error; err != nil {
			t.Fatal(err)
		}
		return []RetrievalChunk{{ID: "c", DatasetID: r.DatasetIDs[0], DocumentID: "one", Content: "restricted"}}, nil
	}))
	build := func(ids ...string) *sourceTool {
		v, err := BuildByName(agenticrag.Hybrid, map[string]any{"dataset_ids": ids})
		if err != nil {
			t.Fatal(err)
		}
		return v.(*sourceTool)
	}
	lookup := build("kb-1", "shared")
	for _, args := range []string{`{"query":"q","user_id":"owner"}`, `{"query":"q","tenant_id":"other"}`, `{"query":"q","dataset_ids":["secret"]}`, `{"query":"q","doc_ids":null}`, `{"query":"q"}{}`} {
		if _, err := lookup.InvokableRun(ctx, args); err == nil {
			t.Fatal("accepted", args)
		}
	}
	for _, args := range []string{`{"query":"q","doc_ids":[]}`, `{"query":"q","dataset_ids":[]}`, `{"query":"q","doc_ids":["hidden"]}`} {
		if _, err := lookup.InvokableRun(ctx, args); err != nil {
			t.Fatal(err)
		}
	}
	for _, key := range []string{"user_id", "tenant_id"} {
		before := state.GetSys(key)
		state.SetSys(key, "")
		if _, err := lookup.InvokableRun(ctx, `{"query":"q"}`); err == nil {
			t.Fatal(key)
		}
		state.SetSys(key, before)
	}
	if _, err := build("kb-1", "secret").InvokableRun(ctx, `{"query":"q"}`); !errors.Is(err, agenticrag.ErrAccess) {
		t.Fatal(err)
	}
	state.SetSys("doc_ids", []string{"one"})
	if _, err := lookup.InvokableRun(ctx, `{"query":"q","doc_ids":["two"]}`); err != nil || calls != 0 {
		t.Fatal(err, calls)
	}
	if _, err := build("shared").InvokableRun(ctx, `{"query":"q"}`); !errors.Is(err, agenticrag.ErrAccess) || calls != 1 || len(state.GetRetrievalChunks()) != 0 {
		t.Fatal(err, calls, state.GetRetrievalChunks())
	}
}
