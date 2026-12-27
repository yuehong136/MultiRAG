package nlp

import (
	"context"
	"slices"
	"testing"

	"multirag/internal/engine/types"
	"multirag/internal/entity/models"
)

type fusionCapture struct {
	retrievalTestEngine
	weights []string
	minimum []string
}

func (e *fusionCapture) Search(ctx context.Context, req *types.SearchRequest) (*types.SearchResult, error) {
	for _, expr := range req.MatchExprs {
		if text, ok := expr.(*types.MatchTextExpr); ok {
			e.minimum = append(e.minimum, text.MinimumShouldMatch())
		}
		if fusion, ok := expr.(*types.FusionExpr); ok && fusion.TopN == 7 && fusion.Method == "weighted_sum" {
			e.weights = append(e.weights, fusion.FusionParams["weights"].(string))
		}
	}
	return e.retrievalTestEngine.Search(ctx, req)
}

func TestRetrievalFusionDefaultAndEmptyRetry(t *testing.T) {
	if err := InitQueryBuilder(""); err != nil {
		t.Fatal(err)
	}
	engine := &fusionCapture{}
	engine.result = candidateResult()
	engine.result.Total = 0
	svc := NewRetrievalService(engine)
	req := &RetrievalSearchRequest{Question: "question", KbIDs: []string{"kb"}, TenantIDs: []string{"tenant"}, Top: 7}
	if _, err := svc.Search(t.Context(), req); err != nil || len(engine.weights) != 0 {
		t.Fatal("text only", err, engine.weights)
	}
	req.EmbeddingModel = models.NewEmbeddingModel(&retrievalEmbeddingDriver{vectors: [][]float64{{1, 0}}}, nil, nil)
	if _, err := svc.Search(t.Context(), req); err != nil || len(engine.weights) != 2 {
		t.Fatal("hybrid", err, engine.weights)
	}
	for _, weights := range engine.weights {
		if weights != "0.001,1" {
			t.Fatal("unexpected candidate weights", weights)
		}
	}
}

func TestRetrievalMinimumShouldMatchByRequestedWeight(t *testing.T) {
	if err := InitQueryBuilder(""); err != nil {
		t.Fatal(err)
	}
	for _, question := range []string{"annual risk report", "年度风险报告"} {
		for _, weight := range []float64{-1, 0, 0.79, 0.8, 0.81, 1} {
			for _, scoped := range []bool{false, true} {
				eng := &fusionCapture{}
				eng.result = candidateResult()
				eng.result.Total = 0
				top := 7
				req := &RetrievalRequest{Question: question, TenantIDs: []string{"tenant"}, KbIDs: []string{"kb"}, Top: &top, Page: 1, PageSize: 3,
					EmbeddingModel: models.NewEmbeddingModel(&retrievalEmbeddingDriver{vectors: [][]float64{{1, 0}}}, nil, nil)}
				if weight >= 0 {
					req.VectorSimilarityWeight = &weight
				}
				want := []string{"30%", "10%"}
				if weight >= 0.8 {
					want = []string{"0%", "0%"}
				}
				if scoped {
					req.DocIDs = []string{"selected"}
					want = want[:1]
				}
				if _, err := NewRetrievalService(eng).Retrieval(t.Context(), req); err != nil {
					t.Fatal(err)
				}
				if !slices.Equal(eng.minimum, want) || len(eng.requests) != 2 || len(eng.weights) != len(want) {
					t.Fatalf("question %s weight %v scope %v: got minimum %v, weights %v and %d calls, want %v", question, weight, scoped, eng.minimum, eng.weights, len(eng.requests), want)
				}
				if scoped {
					retry := eng.requests[1]
					if len(retry.MatchExprs) != 0 || !slices.Equal(retry.Filter["doc_id"].([]string), []string{"selected"}) {
						t.Fatal("document retry broadened scope", retry)
					}
				}
			}
		}
	}
}
