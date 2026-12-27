package service

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"sync/atomic"
	"testing"

	"multirag/internal/entity"
	"multirag/internal/entity/models"
	"multirag/internal/service/nlp"
)

func TestResearchDepth(t *testing.T) {
	for _, tc := range []struct {
		setting, requested any
		expected           int
	}{
		{true, 0, 0}, {nil, 1, 1}, {true, 2, 2}, {false, 3, 3}, {true, 4, 4},
		{true, nil, 3}, {true, false, 3}, {false, true, 3}, {false, nil, 0},
		{float64(2), nil, 2}, {2, nil, 2},
	} {
		if got := researchDepth(tc.setting, tc.requested); got != tc.expected {
			t.Errorf("depth(%v, %v) = %d, want %d", tc.setting, tc.requested, got, tc.expected)
		}
	}
	settings := (&ChatPipelineService{}).buildGenConf(&entity.Chat{}, map[string]any{"audio_output": "none", "quote": false, "reasoning": 4, "thinking": false})
	if len(settings) != 1 || settings["thinking"] != false {
		t.Errorf("generation options: %v", settings)
	}
}

func TestDeepResearchDepthLimits(t *testing.T) {
	var plans, lookups atomic.Int32
	peer := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		plans.Add(1)
		const response = `{"is_sufficient":false,"questions":[{"question":"sub","query":"query"}]}`
		if err := json.NewEncoder(w).Encode(map[string]any{"choices": []any{map[string]any{"message": map[string]any{"content": response}}}}); err != nil {
			t.Error(err)
		}
	}))
	defer peer.Close()
	name, key := "research", "test"
	m := models.NewChatModel(models.NewOpenAIModel(map[string]string{"default": peer.URL}, models.URLSuffix{Chat: "chat"}), &name, &models.APIConfig{APIKey: &key, Context: t.Context()})
	for depth := 1; depth <= 4; depth++ {
		plans.Store(0)
		lookups.Store(0)
		dr := NewDeepResearcher(m, nil, func(context.Context, string) (*nlp.RetrievalResult, error) {
			id := fmt.Sprint(lookups.Add(1))
			return &nlp.RetrievalResult{Total: 1, Chunks: []map[string]any{{"chunk_id": id, "content_with_weight": "context"}}}, nil
		}, false)
		dr.maxDepth = depth
		result := map[string]any{}
		if err := dr.Research(t.Context(), result, "question", "query", nil); err != nil {
			t.Fatal(err)
		}
		if int(lookups.Load()) != depth || len(chunksFromKBInfos(result)) != depth || int(plans.Load()) != 2*(depth-1) {
			t.Errorf("depth %d: %d lookups, %d planner calls, %d chunks", depth, lookups.Load(), plans.Load(), len(chunksFromKBInfos(result)))
		}
	}
}
