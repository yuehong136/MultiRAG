package nlp

import (
	"context"
	"testing"

	"multirag/internal/engine/types"
	"multirag/internal/entity/models"
)

type fusionCapture struct {
	retrievalTestEngine
	weights []string
}

func (e *fusionCapture) Search(ctx context.Context, req *types.SearchRequest) (*types.SearchResult, error) {
	for _, expr := range req.MatchExprs {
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
