package service

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"sync/atomic"
	"testing"

	"multirag/internal/agenticrag"
	"multirag/internal/entity"
	"multirag/internal/entity/models"
	"strings"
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
		var body struct{ Messages []models.Message }
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil || len(body.Messages) != 2 {
			t.Error("malformed request")
			return
		}
		response := `{"requires_decomposition":true}`
		switch {
		case strings.HasPrefix(fmt.Sprint(body.Messages[0].Content), "Plan"):
			response = fmt.Sprintf(`{"claims":[{"question":"sub","query":"query%d"}]}`, plans.Load())
		case strings.HasPrefix(fmt.Sprint(body.Messages[0].Content), "Check"):
			response = `{"missing":["sub"]}`
		}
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
		result, err := agenticrag.Research(t.Context(), agenticrag.Request{
			Depth: depth, Question: "question", Query: "query", Complete: planningComplete(m),
			Lookup: func(ctx context.Context, claim agenticrag.Claim) ([]agenticrag.Passage, error) {
				id := fmt.Sprint(lookups.Add(1))
				return []agenticrag.Passage{{ID: id, Document: "doc", Text: "source"}}, nil
			},
		})
		cycles := []int{1, 3, 3, 4}[depth-1]
		expectedLookups, expectedCalls := 1, 0
		if depth > 1 {
			expectedLookups, expectedCalls = cycles+1, cycles*2+1
		}
		if err != nil || result.Rounds != cycles || int(lookups.Load()) != expectedLookups || len(result.Passages) != expectedLookups || int(plans.Load()) != expectedCalls {
			t.Errorf("depth %d: %d lookups, %d planner calls, %d chunks, %v", depth, lookups.Load(), plans.Load(), len(result.Passages), err)
		}
	}
}

func TestResearchHistoryPrivacy(t *testing.T) {
	history := researchHistory([]models.Message{
		{Role: "system", Content: "private prompt"},
		{Role: "user", Content: "original"},
		{Role: "assistant", Content: "<think>private</think>visible"},
		{Role: "user", Content: []map[string]any{{"image_url": "private"}}},
		{Role: "tool", Content: "private"},
		{Role: "user", Content: "latest"},
	})
	if got := strings.Join(history, "|"); got != "user: original|assistant: visible" {
		t.Fatal(got)
	}
}
