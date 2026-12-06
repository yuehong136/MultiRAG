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

	"multirag/internal/entity/models"
	"multirag/internal/service/nlp"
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
			if q["query"] != "manual" || q["api_key"] != "search-test" {
				t.Errorf("unexpected query")
			}
			web.Add(1)
			fmt.Fprint(w, `{"results":[{"url":"https://example.invalid/doc","title":"Web","content":"web passage"}]}`)
			return
		}
		reasoning.Add(1)
		var body struct{ Messages []models.Message }
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil || !strings.Contains(fmt.Sprint(body.Messages), "source text") {
			t.Error("research model did not receive local knowledge")
		}
		json.NewEncoder(w).Encode(map[string]any{"choices": []any{map[string]any{"message": map[string]any{"content": `{"is_sufficient":true}`}}}})
	}))
	defer peer.Close()
	name, key := "research", "test"
	m := models.NewChatModel(models.NewOpenAIModel(map[string]string{"default": peer.URL}, models.URLSuffix{Chat: "chat"}), &name, &models.APIConfig{APIKey: &key, Context: t.Context()})
	dr := NewDeepResearcher(m, map[string]interface{}{"tavily_api_key": "search-test"}, func(ctx context.Context, q string) (*nlp.RetrievalResult, error) {
		if q != "manual" {
			t.Fatal(q)
		}
		return &nlp.RetrievalResult{Total: 1, Chunks: []map[string]interface{}{{"chunk_id": "local-source", "content_with_weight": "source text"}}}, nil
	}, true)
	dr.tavilyURL = peer.URL + "/search"
	info := map[string]interface{}{}
	var events []string
	if err := dr.Research(t.Context(), info, "question", "manual", func(s string) { events = append(events, s) }); err != nil {
		t.Fatal(err)
	}
	chunks, err := NewSourcedChunks(chunksFromKBInfos(info))
	if err != nil || len(chunks) != 2 || chunks[0].ID != "local-source" || chunks[1].URL != "https://example.invalid/doc" || chunks[1].ID == "" || web.Load() != 1 || reasoning.Load() != 1 || events[0] != "<START_DEEP_RESEARCH>" || events[len(events)-1] != "<END_DEEP_RESEARCH>" {
		t.Fatal(chunks, events, err)
	}
}
