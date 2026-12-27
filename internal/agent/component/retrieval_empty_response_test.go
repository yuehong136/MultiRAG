package component

import (
	"context"
	"testing"

	"gorm.io/gorm"
	agenttool "multirag/internal/agent/tool"
)

type noMatches struct{ calls int }

func (m *noMatches) Search(context.Context, *gorm.DB, agenttool.RetrievalRequest) ([]agenttool.RetrievalChunk, error) {
	m.calls++
	return nil, nil
}

func TestRetrievalComponentEmptyResponse(t *testing.T) {
	if _, err := newRetrievalComponent(map[string]any{"empty_response": true}); err == nil {
		t.Fatal("boolean fallback accepted")
	}
	old := agenttool.GetRetrievalService()
	svc := &noMatches{}
	agenttool.SetRetrievalService(svc)
	t.Cleanup(func() { agenttool.SetRetrievalService(old) })
	for _, params := range []map[string]any{nil, {"empty_response": ""}, {"empty_response": "未找到"}} {
		c, err := newRetrievalComponent(params)
		if err != nil {
			t.Fatal(err)
		}
		want, _ := params["empty_response"].(string)
		for _, q := range []string{"", "hello"} {
			output, err := c.Invoke(t.Context(), nil, map[string]any{"query": q})
			if err != nil || output["formalized_content"] != want {
				t.Fatalf("params=%v query=%q output=%v err=%v", params, q, output, err)
			}
		}
		ch, err := c.Stream(t.Context(), nil, map[string]any{"query": "hello", "empty_response": "single"})
		if err != nil || (<-ch)["formalized_content"] != "single" {
			t.Fatalf("per-call override: %v", err)
		}
	}
	if svc.calls != 6 {
		t.Fatalf("search calls %d, want 6", svc.calls)
	}
}
