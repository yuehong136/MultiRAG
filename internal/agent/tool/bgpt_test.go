package tool

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"multirag/internal/tokenizer"
	"net/http"
	"strings"
	"testing"
)

func TestBGPTRegistryAndTransport(t *testing.T) {
	instance, err := BuildByName("BGPT", map[string]any{"top_n": 1, "days_back": 42, "api_key": "fixture-secret"})
	if err != nil {
		t.Fatal(err)
	}
	b := instance.(*BGPTTool)
	calls := 0
	b.helper.WithClient(&http.Client{Transport: toolRoundTripFunc(func(req *http.Request) (*http.Response, error) {
		calls++
		var body map[string]any
		if req.Method != "POST" || req.URL.String() != bgptEndpoint || json.NewDecoder(req.Body).Decode(&body) != nil || body["query"] != "test" || body["num_results"] != float64(1) || body["days_back"] != float64(42) || body["api_key"] != "fixture-secret" {
			t.Fatal("unexpected BGPT request")
		}
		response := `{"results":[{"title":"a","authors":["b"],"year":2026,"results_and_conclusions":"c"},{"title":"extra"}]}`
		if calls > 1 {
			response = `{"error":"fixture-secret"}`
		}
		return &http.Response{StatusCode: 200, Body: io.NopCloser(strings.NewReader(response))}, nil
	})})
	out, err := b.InvokableRun(t.Context(), `{"query":" test "}`)
	if err != nil || !strings.Contains(out, `"year":"2026"`) || !strings.Contains(out, `"results":"c"`) || strings.Contains(out, "extra") {
		t.Fatal(out, err)
	}
	out, err = b.InvokableRun(t.Context(), `{"query":"test"}`)
	if err == nil || strings.Contains(out+err.Error(), "fixture-secret") {
		t.Fatal("provider failure not redacted")
	}
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	if _, err = b.InvokableRun(ctx, `{"query":"test"}`); !errors.Is(err, context.Canceled) || calls != 2 {
		t.Fatal(calls, err)
	}
	if _, err = BuildByName("BGPT", map[string]any{"top_n": 0}); err == nil {
		t.Fatal("invalid top_n accepted")
	}
}

func TestBGPT_ComponentReferencesAndOutputs(t *testing.T) {
	t.Parallel()

	bgpt := NewBGPTTool()
	spec := bgpt.ComponentSpec()
	if query, ok := spec.InputForm["query"].(map[string]any); !ok || query["type"] != "line" {
		t.Fatalf("query input form = %#v", spec.InputForm["query"])
	}
	envelope := map[string]any{"results": []any{map[string]any{
		"title":                               "Paper A",
		"url":                                 "https://paper.example",
		"authors":                             []any{"Lee", "Kim"},
		"methods_and_experimental_techniques": "RCT",
		"sample_size_and_population_characteristics": "120 adults",
		"results_and_conclusions":                    "Improved outcomes",
		"quality_score":                              float64(0.9),
	}}}
	chunks, docAggs := bgpt.BuildReferences(context.Background(), envelope)
	if len(chunks) != 1 || len(docAggs) != 1 || chunks[0]["document_name"] != "Paper A" {
		t.Fatalf("references = %#v / %#v", chunks, docAggs)
	}
	content := chunks[0]["content"].(string)
	for _, want := range []string{"Methods: RCT", "Sample size / population: 120 adults", "Results: Improved outcomes"} {
		if !strings.Contains(content, want) {
			t.Fatalf("content missing %q: %q", want, content)
		}
	}
	outputs := bgpt.BuildComponentOutputs(envelope)
	results := outputs["json"].([]any)
	if results[0].(map[string]any)["quality_score"] != float64(0.9) {
		t.Fatalf("raw json was narrowed: %#v", results)
	}
	if !strings.Contains(outputs["formalized_content"].(string), "Title: Paper A") {
		t.Fatalf("formalized_content = %q", outputs["formalized_content"])
	}
	if _, exists := envelope["chunks"]; exists {
		t.Fatalf("output conversion mutated envelope: %#v", envelope)
	}
}

func TestRenderBGPTReferencesStopsBeforeOverBudgetBlock(t *testing.T) {
	t.Parallel()

	chunks := []map[string]any{
		{"id": "1", "document_name": "First", "url": "https://first.example", "content": "first reference content"},
		{"id": "2", "document_name": "Second", "url": "https://second.example", "content": "second reference content"},
	}
	firstBlock := renderBGPTReferences(chunks[:1], 0)
	firstTokens := tokenizer.NumTokensFromString(firstBlock)
	maxTokens := (firstTokens*100 + 96) / 97
	if got := renderBGPTReferences(chunks, maxTokens); got != firstBlock {
		t.Fatalf("rendered = %q, want only first block %q", got, firstBlock)
	}
	if got := renderBGPTReferences(chunks, 1); got != "" {
		t.Fatalf("over-budget first block was appended: %q", got)
	}
	if got := renderBGPTReferences(chunks, 0); !strings.Contains(got, "Title: First") || !strings.Contains(got, "Title: Second") {
		t.Fatalf("unlimited rendering dropped blocks: %q", got)
	}
}
