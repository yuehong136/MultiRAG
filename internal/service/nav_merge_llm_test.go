package service

import (
	"encoding/json"
	"net/http"
	"strings"
	"sync/atomic"
	"testing"

	"multirag/internal/entity"
)

func TestNavigationSummaryBindsTenantAndRejectsIncompleteReply(t *testing.T) {
	var calls atomic.Int32
	models := navigationProvider(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var request struct {
			Model    string
			Messages []struct{ Content string }
		}
		if err := json.NewDecoder(r.Body).Decode(&request); err != nil || request.Model != "gpt-4o-mini" || len(request.Messages) != 2 || request.Messages[1].Content != `["one","two"]` || r.Header.Get("Authorization") != "Bearer local-only" || r.URL.Path != "/v1/chat/completions" {
			t.Error("navigation chat binding", request, err, r.URL.Path)
		}
		answer := `{"name":"Topic","description":"two papers"}`
		if calls.Add(1) > 1 {
			answer = `{"name":"no description"}`
		}
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]any{"id": "local", "choices": []any{map[string]any{"index": 0, "message": map[string]string{"role": "assistant", "content": answer}, "finish_reason": "stop"}}})
	}))
	id := strings.Repeat("b", 32)
	tenant := entity.Tenant{ID: "team", TenantLLMID: &id}
	texts := []string{"one", "two"}
	name, description, err := models.Summarize(t.Context(), &tenant, texts)
	if err != nil || name != "Topic" || description != "two papers" {
		t.Fatal(name, description, err)
	}
	if _, _, err := models.Summarize(t.Context(), &tenant, texts); err == nil {
		t.Fatal("incomplete response")
	}
	tenant.ID = "other"
	if _, _, err := models.Summarize(t.Context(), &tenant, texts); err == nil || calls.Load() != 2 {
		t.Fatal("foreign registration", err, calls.Load())
	}
}
