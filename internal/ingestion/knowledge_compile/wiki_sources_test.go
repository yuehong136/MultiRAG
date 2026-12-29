package knowledgecompile

import (
	"context"
	"testing"

	"multirag/internal/engine/types"
	"multirag/internal/entity"
)

type wikiWindows struct {
	*testStore
	batches []*types.SearchResult
}

func (s *wikiWindows) Search(ctx context.Context, query *types.SearchRequest) (*types.SearchResult, error) {
	if len(s.batches) == 0 || query.IncludeUnavailable || query.Filter["doc_id"] != "doc" || query.Filter["available_int"] != 1 {
		return nil, errInvalidProduct
	}
	page := s.batches[0]
	s.batches = s.batches[1:]
	return page, ctx.Err()
}

func TestWikiSourceWindowRejectsDrift(t *testing.T) {
	kb := &entity.Knowledgebase{ID: "kb", TenantID: "tenant"}
	page := func(total int64, ids ...string) *types.SearchResult {
		result := &types.SearchResult{Total: total}
		for _, id := range ids {
			result.Chunks = append(result.Chunks, map[string]any{"id": id, "kb_id": []string{"kb"}, "doc_id": "doc", "content_with_weight": "value", "available_int": 1})
		}
		return result
	}
	foreign := page(1, "one")
	foreign.Chunks[0]["tenant_id"] = "other"
	wrongDoc := page(1, "two")
	wrongDoc.Chunks[0]["doc_id"] = "other"
	for _, batch := range [][]*types.SearchResult{{nil}, {page(0)}, {page(2, "a"), page(2, "a")}, {page(2, "a"), page(1)}, {page(2, "a"), page(2)}, {foreign}, {wrongDoc}} {
		w := consumer{writer: writer{store: &wikiWindows{batches: batch}}}
		if chunks, err := w.wikiChunks(t.Context(), kb, "doc"); err == nil || len(chunks) != 0 {
			t.Fatal("accepted inconsistent source window")
		}
	}
}
