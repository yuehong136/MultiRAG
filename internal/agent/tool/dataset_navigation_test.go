package tool

import (
	"context"
	"slices"
	"testing"

	"gorm.io/gorm"
	"multirag/internal/agenticrag"
	"multirag/internal/service/nav"
)

type testTree struct {
	nav.NavService
	calls int
}

func (s *testTree) Search(ctx context.Context, tenant, kb, query string, vector []float32, scope []string, top int) ([]nav.NavHit, error) {
	s.calls++
	return []nav.NavHit{{Type: nav.TypeNavCluster, Name: "summary", DocIDs: []string{"two", "two", "one"}}}, nil
}

func TestAgenticNavigationRoutesOriginalDocumentsOnly(t *testing.T) {
	ctx, _, _ := sourceReader(t)
	lookup, err := BuildByName(agenticrag.Tree, map[string]any{"kb_ids": []string{"kb-1"}, "top_k": 1})
	if err != nil {
		t.Fatal(err)
	}
	tree := &testTree{}
	prev := nav.GetNavService()
	nav.SetNavService(tree)
	t.Cleanup(func() { nav.SetNavService(prev) })
	calls := 0
	SetRetrievalService(sourceSearch(func(ctx context.Context, db *gorm.DB, r RetrievalRequest) ([]RetrievalChunk, error) {
		calls++
		if !slices.Equal(r.DocScope, []string{"two"}) || r.Method != agenticrag.Hybrid {
			t.Fatal(r)
		}
		return []RetrievalChunk{{ID: "c", DatasetID: r.DatasetIDs[0], DocumentID: "two", Content: "actual passage"}}, nil
	}))
	if _, err := lookup.(*sourceTool).InvokableRun(ctx, `{"query":"guide"}`); err == nil {
		t.Fatal("missing topic")
	}
	if _, err := lookup.(*sourceTool).InvokableRun(ctx, `{"topic":"guide"}`); err != nil || calls != 1 || tree.calls != 1 {
		t.Fatal(calls, tree.calls, err)
	}
}
