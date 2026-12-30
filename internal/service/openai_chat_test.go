package service

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"multirag/internal/agenticrag"
	"multirag/internal/entity/models"
)

func TestCompletionTraceWire(t *testing.T) {
	events := make(chan string, 2)
	peer := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		user, pass, ok := r.BasicAuth()
		if r.URL.Path != "/api/public/ingestion" || !ok || user != "public" || pass != "secret" {
			t.Error("incorrect trace endpoint or auth")
		}
		var in struct {
			Batch []struct {
				ID, Type, Timestamp string
				Body                map[string]interface{}
			}
		}
		if err := json.NewDecoder(r.Body).Decode(&in); err != nil || len(in.Batch) != 1 || in.Batch[0].ID == "" || in.Batch[0].Body["id"] == nil {
			t.Error("invalid ingestion event")
			return
		}
		events <- in.Batch[0].Type
		w.WriteHeader(http.StatusMultiStatus)
	}))
	defer peer.Close()
	c := NewLangfuseClient(peer.URL+"/", "public", "secret")
	if err := c.PostTrace(t.Context(), LangfuseTrace{ID: "trace", Name: "chat"}); err != nil {
		t.Fatal(err)
	}
	if err := c.PostGeneration(t.Context(), LangfuseGeneration{ID: "generation", TraceID: "trace"}); err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithTimeout(t.Context(), 3*time.Second)
	defer cancel()
	if err := c.Shutdown(ctx); err != nil {
		t.Fatal(err)
	}
	for _, want := range []string{"trace-create", "generation-create"} {
		select {
		case got := <-events:
			if got != want {
				t.Fatal(got, want)
			}
		case <-ctx.Done():
			t.Fatal("missing trace event")
		}
	}
}

func TestDeepResearchCombinesKnowledgeAndWeb(t *testing.T) {
	var web, reasoning atomic.Int32
	peer := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/search" {
			var q map[string]interface{}
			json.NewDecoder(r.Body).Decode(&q)
			if q["query"] != "question" || q["api_key"] != "search-test" {
				t.Errorf("unexpected query")
			}
			web.Add(1)
			fmt.Fprint(w, `{"results":[{"url":"https://example.invalid/doc","title":"Web","content":"web passage"}]}`)
			return
		}
		reasoning.Add(1)
		var body struct{ Messages []models.Message }
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil || len(body.Messages) != 2 {
			t.Error("malformed request")
			return
		}
		content := `{"question_type":"factual"}`
		if strings.HasPrefix(fmt.Sprint(body.Messages[0].Content), "Check") {
			if !strings.Contains(fmt.Sprint(body.Messages), "source text") {
				t.Error("missing local knowledge")
			}
			content = `{"supported":[0],"evidence":[1]}`
		}
		json.NewEncoder(w).Encode(map[string]any{"choices": []any{map[string]any{"message": map[string]any{"content": content}}}})
	}))
	defer peer.Close()
	name, key := "research", "test"
	m := models.NewChatModel(models.NewOpenAIModel(map[string]string{"default": peer.URL}, models.URLSuffix{Chat: "chat"}), &name, &models.APIConfig{APIKey: &key, Context: t.Context()})
	var events []string
	result, err := agenticrag.Research(t.Context(), agenticrag.Request{
		Question: "question", Query: "manual", Depth: 3, History: []string{"private"},
		Web: researchWeb(peer.URL+"/search", "search-test"), Complete: planningComplete(m),
		Progress: func(s string) error { events = append(events, s); return nil },
		Lookup: func(ctx context.Context, claim agenticrag.Claim) ([]agenticrag.Passage, error) {
			if claim.Query != "manual" {
				t.Error(claim)
			}
			return []agenticrag.Passage{{Tenant: "t", Dataset: "kb", Document: "doc", ID: "local-source", Text: "source text", Data: map[string]interface{}{"chunk_id": "local-source", "content_with_weight": "source text"}}}, nil
		},
	})
	if err != nil || result.Status != agenticrag.Sufficient || len(result.Passages) != 2 {
		t.Fatal(result, err)
	}
	chunks, err := NewSourcedChunks([]map[string]any{result.Passages[0].Data, result.Passages[1].Data})
	if err != nil || len(chunks) != 2 || chunks[1].ID != "local-source" || chunks[0].URL != "https://example.invalid/doc" || chunks[0].ID == "" || web.Load() != 1 || reasoning.Load() != 2 || !strings.Contains(events[0], "Agentic RAG") || !strings.Contains(events[len(events)-1], "Composing") {
		t.Fatal(chunks, events, err, reasoning.Load(), web.Load())
	}
}
