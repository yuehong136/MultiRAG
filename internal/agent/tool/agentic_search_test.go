package tool

import (
	"context"
	"math"
	"slices"
	"strings"
	"testing"

	"gorm.io/gorm"
	"multirag/internal/agenticrag"
)

func TestAgenticSearchModesPreserveSourceAndLimits(t *testing.T) {
	ctx, _, state := sourceReader(t)
	state.SetSys("doc_ids", []string{"one", "hidden"})
	for method, weight := range map[string]float64{agenticrag.Hybrid: 0.7, agenticrag.Dense: 0, agenticrag.Sparse: 1} {
		called := 0
		SetRetrievalService(sourceSearch(func(ctx context.Context, db *gorm.DB, r RetrievalRequest) ([]RetrievalChunk, error) {
			called++
			if r.Query != "cost tolls 价格" || r.Method != method || *r.KeywordsSimilarityWeight != weight || r.TopN != 2 || !slices.Equal(r.DocScope, []string{"one"}) {
				t.Fatal(r)
			}
			n := nlpRequestFromRetrieval(r, []string{"tenant"}, 2)
			if math.Abs(*n.VectorSimilarityWeight-(1-weight)) > 1e-9 || !slices.Equal(n.DocIDs, r.DocScope) {
				t.Fatal(n)
			}
			return []RetrievalChunk{{ID: method, DatasetID: "kb-1", DocumentID: "one", Content: "context\nTolls are 3.14.\nextra", ImageID: "png", Positions: []int{4}}}, nil
		}))
		lookup, err := BuildByName(method, map[string]any{"dataset_ids": []any{"kb-1"}, "top_k": 2})
		if err != nil {
			t.Fatal(err)
		}
		result, err := lookup.(*sourceTool).InvokableRun(ctx, `{"query":"cost","keywords":"tolls，价格","doc_ids":["one","two"]}`)
		if err != nil || called != 1 || strings.Contains(result, "extra") || !strings.Contains(result, "3.14.") {
			t.Fatal(result, err, called)
		}
		raw := state.GetRetrievalChunks()
		if len(raw) == 0 || !strings.Contains(raw[0]["content"].(string), "extra") || raw[0]["img_id"] != "png" {
			t.Fatal(raw)
		}
	}
	if ids := nlpRequestFromRetrieval(RetrievalRequest{DocScope: []string{}}, nil, 8).DocIDs; ids == nil {
		t.Fatal("empty scope widened")
	}
	for _, v := range []any{-1, 0, 9, 1.5, "one", nil} {
		if _, err := BuildByName(agenticrag.Hybrid, map[string]any{"top_k": v}); err == nil {
			t.Fatal(v)
		}
	}
}
